"""Specctra SES parser and deterministic merger into KiCad .kicad_pcb files."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import Field

from pcb_designer.exporter.kicad_pcb import (
    DEFAULT_ORIGIN_X_MM,
    DEFAULT_ORIGIN_Y_MM,
)
from pcb_designer.exporter.sexpr import (
    Sym,
    det_uuid,
    fmt_num,
    parse_sexpr,
    serialize_sexpr,
    verify_parentheses_balanced,
)
from pcb_designer.ir.schema import StrictModel
from pcb_designer.state.project_manager import _atomic_write_text

from .freerouting import RouterError

_UNIT_TO_MM: dict[str, float] = {
    "mm": 1.0,
    "um": 0.001,
    "mil": 0.0254,
    "in": 25.4,
}


class RoutedSegment(StrictModel):
    """Copper track segment parsed from a Specctra SES wire path."""

    net_name: str = Field(..., min_length=1)
    layer: str = Field(..., min_length=1)
    width_mm: float = Field(..., gt=0)
    start_x_mm: float
    start_y_mm: float
    end_x_mm: float
    end_y_mm: float


class RoutedVia(StrictModel):
    """Through-hole via parsed from a Specctra SES session."""

    net_name: str = Field(..., min_length=1)
    x_mm: float
    y_mm: float
    size_mm: float = Field(default=0.6, gt=0)
    drill_mm: float = Field(default=0.3, gt=0)
    layers: tuple[str, str] = ("F.Cu", "B.Cu")


class SesImportSummary(StrictModel):
    """Summary returned after merging SES routes into a .kicad_pcb file."""

    input_pcb_path: str
    ses_path: str
    output_path: str
    segment_count: int
    via_count: int
    routed_nets: list[str] = Field(default_factory=list)


def _find_child(node: list[Any], keyword: str) -> list[Any] | None:
    for item in node[1:]:
        if isinstance(item, list) and item and item[0] == keyword:
            return item
    return None


def _extract_resolution_scale(session_node: list[Any], routes_node: list[Any]) -> float:
    res_node = _find_child(routes_node, "resolution")
    if res_node is None:
        placement_node = _find_child(session_node, "placement")
        if placement_node is not None:
            res_node = _find_child(placement_node, "resolution")
    if res_node is None or len(res_node) < 3:
        return 0.001 / 10.0  # default (resolution um 10)

    unit = str(res_node[1]).lower()
    if unit not in _UNIT_TO_MM:
        raise RouterError(
            code="SES_PARSE_ERROR",
            msg=f"Unsupported SES resolution unit '{unit}'",
            loc="ses",
        )
    try:
        divisor = float(res_node[2])
    except (TypeError, ValueError) as exc:
        raise RouterError(
            code="SES_PARSE_ERROR",
            msg=f"Invalid SES resolution divisor '{res_node[2]}'",
            loc="ses",
        ) from exc
    if divisor <= 0:
        raise RouterError(
            code="SES_PARSE_ERROR",
            msg=f"SES resolution divisor must be > 0 (got {divisor})",
            loc="ses",
        )
    return _UNIT_TO_MM[unit] / divisor


def _extract_via_padstacks(routes_node: list[Any], scale: float) -> dict[str, tuple[float, float]]:
    result: dict[str, tuple[float, float]] = {}
    lib_out = _find_child(routes_node, "library_out")
    if lib_out is None:
        return result

    for entry in lib_out[1:]:
        if not isinstance(entry, list) or len(entry) < 2 or entry[0] != "padstack":
            continue
        ps_name = str(entry[1])
        for item in entry[2:]:
            if not isinstance(item, list) or len(item) < 2 or item[0] != "shape":
                continue
            shape = item[1]
            if isinstance(shape, list) and len(shape) >= 3 and shape[0] == "circle":
                try:
                    size_mm = round(float(shape[2]) * scale, 4)
                except (TypeError, ValueError):
                    continue
                if size_mm > 0:
                    drill_mm = min(0.3, round(size_mm * 0.5, 4)) if size_mm < 0.6 else 0.3
                    result[ps_name] = (size_mm, drill_mm)
                    break
    return result


def _strip_top_level_blocks(pcb_text: str, keywords: set[str]) -> str:
    """Remove top-level (depth-1) S-expression blocks matching keywords."""
    n = len(pcb_text)
    i = 0
    depth = 0
    in_quotes = False
    escaped = False
    remove_ranges: list[tuple[int, int]] = []
    block_start: int | None = None
    block_is_target = False

    while i < n:
        ch = pcb_text[i]
        if in_quotes:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quotes = False
            i += 1
            continue

        if ch == '"':
            in_quotes = True
            i += 1
            continue

        if ch == "(":
            depth += 1
            if depth == 2:
                block_start = i
                # Peek first keyword atom inside this depth-1 block
                j = i + 1
                while j < n and pcb_text[j].isspace():
                    j += 1
                k = j
                while k < n and not pcb_text[k].isspace() and pcb_text[k] not in ("(", ")"):
                    k += 1
                block_is_target = pcb_text[j:k] in keywords
            i += 1
            continue

        if ch == ")":
            if depth == 2 and block_is_target and block_start is not None:
                start = block_start
                while start > 0 and pcb_text[start - 1] in (" ", "\t"):
                    start -= 1
                end = i + 1
                if end < n and pcb_text[end] == "\n":
                    end += 1
                remove_ranges.append((start, end))
                block_start = None
                block_is_target = False
            depth -= 1
            i += 1
            continue

        i += 1

    if not remove_ranges:
        return pcb_text

    chunks: list[str] = []
    cursor = 0
    for start, end in remove_ranges:
        chunks.append(pcb_text[cursor:start])
        cursor = end
    chunks.append(pcb_text[cursor:])
    return "".join(chunks)


def _format_segment_line(seg: RoutedSegment, project_name: str, idx: int) -> str:
    node = [
        Sym("segment"),
        [Sym("start"), fmt_num(seg.start_x_mm), fmt_num(seg.start_y_mm)],
        [Sym("end"), fmt_num(seg.end_x_mm), fmt_num(seg.end_y_mm)],
        [Sym("width"), fmt_num(seg.width_mm)],
        [Sym("layer"), seg.layer],
        [Sym("net"), seg.net_name],
        [Sym("uuid"), det_uuid(project_name, f"seg:{idx}")],
    ]
    rendered = serialize_sexpr(node).strip()
    return "  " + rendered.replace("\n", "\n  ")


def _format_via_line(via: RoutedVia, project_name: str, idx: int) -> str:
    node = [
        Sym("via"),
        [Sym("at"), fmt_num(via.x_mm), fmt_num(via.y_mm)],
        [Sym("size"), fmt_num(via.size_mm)],
        [Sym("drill"), fmt_num(via.drill_mm)],
        [Sym("layers"), via.layers[0], via.layers[1]],
        [Sym("net"), via.net_name],
        [Sym("uuid"), det_uuid(project_name, f"via:{idx}")],
    ]
    rendered = serialize_sexpr(node).strip()
    return "  " + rendered.replace("\n", "\n  ")


def _extract_net_name_from_node(net_node: list[Any]) -> str | None:
    if len(net_node) == 2:
        name = str(net_node[1])
        return name if name else None
    if len(net_node) >= 3:
        name = str(net_node[2])
        return name if name else None
    return None


def _extract_pcb_net_names(pcb_ast: list[Any]) -> set[str]:
    """Collect net names from KiCad 10 string nets and legacy numeric net tables."""
    names: set[str] = set()
    for item in pcb_ast[1:]:
        if not isinstance(item, list) or not item:
            continue
        kind = item[0]
        if kind == "net":
            name = _extract_net_name_from_node(item)
            if name is not None:
                names.add(name)
        elif kind == "footprint":
            for child in item[1:]:
                if isinstance(child, list) and child and child[0] == "pad":
                    net_node = _find_child(child, "net")
                    if net_node is not None:
                        name = _extract_net_name_from_node(net_node)
                        if name is not None:
                            names.add(name)
        elif kind in ("segment", "via"):
            net_node = _find_child(item, "net")
            if net_node is not None and len(net_node) >= 2:
                raw_name = net_node[1] if len(net_node) == 2 else net_node[2]
                name = str(raw_name)
                if name and not name.isdigit():
                    names.add(name)
    return names


class SpecctraSesImporter:
    """Parse Specctra .ses routes/vias and merge them deterministically into KiCad 10 .kicad_pcb."""

    def __init__(
        self,
        origin_x_mm: float = DEFAULT_ORIGIN_X_MM,
        origin_y_mm: float = DEFAULT_ORIGIN_Y_MM,
        dsn_includes_origin: bool = True,
    ) -> None:
        self.origin_x_mm = float(origin_x_mm)
        self.origin_y_mm = float(origin_y_mm)
        self.dsn_includes_origin = dsn_includes_origin

    def parse_ses_text(self, ses_text: str) -> tuple[list[RoutedSegment], list[RoutedVia]]:
        """Parse wires and vias from Specctra SES text into KiCad mm coordinates."""
        try:
            ast = parse_sexpr(ses_text)
        except ValueError as exc:
            raise RouterError(
                code="SES_PARSE_ERROR",
                msg=f"Failed to parse Specctra SES: {exc}",
                loc="ses",
            ) from exc

        if not ast or ast[0] != "session":
            raise RouterError(
                code="SES_PARSE_ERROR",
                msg="Specctra SES root expression must be (session ...)",
                loc="ses",
            )

        routes_node = _find_child(ast, "routes")
        if routes_node is None:
            raise RouterError(
                code="SES_PARSE_ERROR",
                msg="Specctra SES is missing (routes ...) section",
                loc="ses",
            )

        scale = _extract_resolution_scale(ast, routes_node)
        via_padstacks = _extract_via_padstacks(routes_node, scale)
        shift_x = 0.0 if self.dsn_includes_origin else self.origin_x_mm
        shift_y = 0.0 if self.dsn_includes_origin else self.origin_y_mm

        network_out = _find_child(routes_node, "network_out")
        if network_out is None:
            return [], []

        segments: list[RoutedSegment] = []
        vias: list[RoutedVia] = []

        for net_entry in network_out[1:]:
            if not isinstance(net_entry, list) or len(net_entry) < 2 or net_entry[0] != "net":
                continue
            net_name = str(net_entry[1])

            for item in net_entry[2:]:
                if not isinstance(item, list) or not item:
                    continue
                kind = item[0]
                if kind == "wire":
                    path_node = _find_child(item, "path")
                    if path_node is None or len(path_node) < 7:
                        continue
                    layer = str(path_node[1])
                    try:
                        width_mm = round(float(path_node[2]) * scale, 4)
                        coords = [float(val) for val in path_node[3:]]
                    except (TypeError, ValueError) as exc:
                        raise RouterError(
                            code="SES_PARSE_ERROR",
                            msg=f"Invalid wire coordinates on net '{net_name}': {exc}",
                            loc="ses",
                        ) from exc
                    if len(coords) < 4 or len(coords) % 2 != 0:
                        raise RouterError(
                            code="SES_PARSE_ERROR",
                            msg=f"Wire path on net '{net_name}' must have even number of coordinates",
                            loc="ses",
                        )
                    for idx in range(0, len(coords) - 2, 2):
                        x1 = round(coords[idx] * scale + shift_x, 4)
                        y1 = round(-coords[idx + 1] * scale + shift_y, 4)
                        x2 = round(coords[idx + 2] * scale + shift_x, 4)
                        y2 = round(-coords[idx + 3] * scale + shift_y, 4)
                        if abs(x2 - x1) < 1e-6 and abs(y2 - y1) < 1e-6:
                            continue
                        segments.append(
                            RoutedSegment(
                                net_name=net_name,
                                layer=layer,
                                width_mm=width_mm,
                                start_x_mm=x1,
                                start_y_mm=y1,
                                end_x_mm=x2,
                                end_y_mm=y2,
                            )
                        )
                elif kind == "via" and len(item) >= 4:
                    ps_name = str(item[1])
                    try:
                        x_mm = round(float(item[2]) * scale + shift_x, 4)
                        y_mm = round(-float(item[3]) * scale + shift_y, 4)
                    except (TypeError, ValueError) as exc:
                        raise RouterError(
                            code="SES_PARSE_ERROR",
                            msg=f"Invalid via coordinates on net '{net_name}': {exc}",
                            loc="ses",
                        ) from exc
                    size_mm, drill_mm = via_padstacks.get(ps_name, (0.6, 0.3))
                    vias.append(
                        RoutedVia(
                            net_name=net_name,
                            x_mm=x_mm,
                            y_mm=y_mm,
                            size_mm=size_mm,
                            drill_mm=drill_mm,
                            layers=("F.Cu", "B.Cu"),
                        )
                    )

        return segments, vias

    def merge_into_pcb(
        self,
        pcb_path: Path | str,
        ses_path: Path | str,
        output_path: Path | str,
        project_name: str = "board",
        valid_nets: set[str] | None = None,
    ) -> SesImportSummary:
        """Merge parsed SES segments and vias deterministically into output_path."""
        pcb_file = Path(pcb_path)
        if not pcb_file.is_file():
            raise RouterError(
                code="PCB_FILE_NOT_FOUND",
                msg=f"Input PCB file '{pcb_file}' does not exist",
                loc="pcb_path",
            )
        ses_file = Path(ses_path)
        if not ses_file.is_file():
            raise RouterError(
                code="SES_OUTPUT_MISSING",
                msg=f"Specctra SES file '{ses_file}' does not exist",
                loc="ses_path",
            )

        pcb_text = pcb_file.read_text(encoding="utf-8")
        try:
            pcb_ast = parse_sexpr(pcb_text)
        except ValueError as exc:
            raise RouterError(
                code="PCB_PARSE_ERROR",
                msg=f"Failed to parse input .kicad_pcb: {exc}",
                loc="pcb_path",
            ) from exc

        known_nets = _extract_pcb_net_names(pcb_ast) | set(valid_nets or ())

        ses_text = ses_file.read_text(encoding="utf-8")
        segments, vias = self.parse_ses_text(ses_text)

        routed_nets_set: set[str] = set()
        for seg in segments:
            if seg.net_name not in known_nets:
                raise RouterError(
                    code="UNKNOWN_SES_NET",
                    msg=f"SES segment references unknown net '{seg.net_name}' not in PCB net table",
                    loc="ses",
                )
            routed_nets_set.add(seg.net_name)

        for via in vias:
            if via.net_name not in known_nets:
                raise RouterError(
                    code="UNKNOWN_SES_NET",
                    msg=f"SES via references unknown net '{via.net_name}' not in PCB net table",
                    loc="ses",
                )
            routed_nets_set.add(via.net_name)

        embedded_fonts_node = _find_child(pcb_ast, "embedded_fonts")
        strip_keywords = {"segment", "via"}
        if embedded_fonts_node is not None:
            strip_keywords.add("embedded_fonts")
        stripped_pcb = _strip_top_level_blocks(pcb_text, strip_keywords)
        close_idx = stripped_pcb.rfind(")")
        if close_idx == -1:
            raise RouterError(
                code="PCB_PARSE_ERROR",
                msg="Input .kicad_pcb is missing closing ')'",
                loc="pcb_path",
            )

        insert_lines: list[str] = []
        for idx, seg in enumerate(segments):
            insert_lines.append(_format_segment_line(seg, project_name, idx))
        for idx, via in enumerate(vias):
            insert_lines.append(_format_via_line(via, project_name, idx))

        prefix = stripped_pcb[:close_idx].rstrip()
        trailing_fonts = ""
        if embedded_fonts_node is not None and len(embedded_fonts_node) >= 2:
            font_flag = "yes" if str(embedded_fonts_node[1]) == "yes" else "no"
            trailing_fonts = f"  (embedded_fonts {font_flag})\n"

        if insert_lines:
            merged_text = prefix + "\n\n" + "\n".join(insert_lines) + "\n" + trailing_fonts + ")\n"
        else:
            merged_text = prefix + "\n" + trailing_fonts + ")\n"

        if not verify_parentheses_balanced(merged_text):
            raise RouterError(
                code="PCB_PARSE_ERROR",
                msg="Merged .kicad_pcb has unbalanced parentheses",
                loc="output_path",
            )

        out_file = Path(output_path)
        _atomic_write_text(out_file, merged_text)
        return SesImportSummary(
            input_pcb_path=str(pcb_file),
            ses_path=str(ses_file),
            output_path=str(out_file),
            segment_count=len(segments),
            via_count=len(vias),
            routed_nets=sorted(routed_nets_set),
        )

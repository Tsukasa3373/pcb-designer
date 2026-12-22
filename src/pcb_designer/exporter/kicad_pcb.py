"""One-way deterministic KiCad .kicad_pcb exporter."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pcb_designer.catalog.loader import PartCatalog
from pcb_designer.ir.schema import Component, ProjectIR
from pcb_designer.solver.placement_solver import PlacedComponent, PlacementResult
from pcb_designer.state.project_manager import _atomic_write_text

from .sexpr import Sym, det_uuid, fmt_num, serialize_sexpr, verify_parentheses_balanced

DEFAULT_ORIGIN_X_MM: float = 100.0
DEFAULT_ORIGIN_Y_MM: float = 80.0
KICAD10_FORMAT_VERSION: int = 20260206


def _build_layers_node(layer_count: int) -> list[Any]:
    layers: list[Any] = [Sym("layers"), [0, "F.Cu", Sym("signal")]]
    if layer_count > 2:
        for inner_idx in range(1, layer_count - 1):
            layers.append([2 + 2 * inner_idx, f"In{inner_idx}.Cu", Sym("signal")])
    if layer_count >= 2:
        layers.append([2, "B.Cu", Sym("signal")])

    layers.extend(
        [
            [9, "F.Adhes", Sym("user"), "F.Adhesive"],
            [11, "B.Adhes", Sym("user"), "B.Adhesive"],
            [13, "F.Paste", Sym("user")],
            [15, "B.Paste", Sym("user")],
            [5, "F.SilkS", Sym("user"), "F.Silkscreen"],
            [7, "B.SilkS", Sym("user"), "B.Silkscreen"],
            [1, "F.Mask", Sym("user")],
            [3, "B.Mask", Sym("user")],
            [17, "Dwgs.User", Sym("user"), "User.Drawings"],
            [19, "Cmts.User", Sym("user"), "User.Comments"],
            [21, "Eco1.User", Sym("user"), "User.Eco1"],
            [23, "Eco2.User", Sym("user"), "User.Eco2"],
            [25, "Edge.Cuts", Sym("user")],
            [27, "Margin", Sym("user")],
            [31, "F.CrtYd", Sym("user"), "F.Courtyard"],
            [29, "B.CrtYd", Sym("user"), "B.Courtyard"],
            [35, "F.Fab", Sym("user")],
            [33, "B.Fab", Sym("user")],
        ]
    )
    return layers


def _at_node(x: float, y: float, rotation_deg: float = 0.0) -> list[Any]:
    if abs(rotation_deg) < 1e-6:
        return [Sym("at"), fmt_num(x), fmt_num(y)]
    return [Sym("at"), fmt_num(x), fmt_num(y), fmt_num(rotation_deg)]


class KiCadPcbExporter:
    """Compile a ProjectIR and PlacementResult into a self-contained KiCad 10 .kicad_pcb file."""

    def __init__(
        self,
        catalog: PartCatalog | None = None,
        origin_x_mm: float = DEFAULT_ORIGIN_X_MM,
        origin_y_mm: float = DEFAULT_ORIGIN_Y_MM,
    ) -> None:
        self.catalog = catalog if catalog is not None else PartCatalog()
        self.origin_x_mm = float(origin_x_mm)
        self.origin_y_mm = float(origin_y_mm)

    def build_pcb_text(self, ir: ProjectIR, placement: PlacementResult) -> str:
        """Build deterministic KiCad 10 S-expression text without side effects."""
        board_w = ir.board.width_mm
        board_h = ir.board.height_mm
        ox = self.origin_x_mm
        oy = self.origin_y_mm

        root: list[Any] = [
            Sym("kicad_pcb"),
            [Sym("version"), KICAD10_FORMAT_VERSION],
            [Sym("generator"), "pcbnew"],
            [Sym("generator_version"), "10.0"],
            [
                Sym("general"),
                [Sym("thickness"), fmt_num(1.6)],
                [Sym("legacy_teardrops"), False],
            ],
            [Sym("paper"), "A4"],
            _build_layers_node(ir.board.layers),
            [
                Sym("setup"),
                [Sym("pad_to_mask_clearance"), fmt_num(0)],
                [Sym("allow_soldermask_bridges_in_footprints"), False],
                [Sym("tenting"), [Sym("front"), True], [Sym("back"), True]],
                [Sym("covering"), [Sym("front"), False], [Sym("back"), False]],
                [Sym("plugging"), [Sym("front"), False], [Sym("back"), False]],
                [Sym("capping"), False],
                [Sym("filling"), False],
            ],
        ]

        # KiCad 10 references nets directly by string name on pads/segments/vias
        pin_to_net: dict[tuple[str, str], str] = {}
        for net in ir.nets:
            for conn in net.connections:
                pin_to_net[(conn.ref, conn.pin)] = net.name

        # Board outline (Edge.Cuts closed rectangle shifted by board origin offset)
        corners = [
            ((ox, oy), (ox + board_w, oy)),
            ((ox + board_w, oy), (ox + board_w, oy + board_h)),
            ((ox + board_w, oy + board_h), (ox, oy + board_h)),
            ((ox, oy + board_h), (ox, oy)),
        ]
        for edge_idx, ((x1, y1), (x2, y2)) in enumerate(corners):
            root.append(
                [
                    Sym("gr_line"),
                    [Sym("start"), fmt_num(x1), fmt_num(y1)],
                    [Sym("end"), fmt_num(x2), fmt_num(y2)],
                    [
                        Sym("stroke"),
                        [Sym("width"), fmt_num(0.1)],
                        [Sym("type"), Sym("solid")],
                    ],
                    [Sym("layer"), "Edge.Cuts"],
                    [Sym("uuid"), det_uuid(ir.project_name, f"edge:{edge_idx}")],
                ]
            )

        # Self-contained footprints
        for comp in ir.components:
            if comp.ref not in placement.placements:
                raise KeyError(
                    f"Missing placement entry for component '{comp.ref}'"
                )
            placed = placement.placements[comp.ref]
            root.append(
                self._build_footprint_node(ir.project_name, comp, placed, pin_to_net)
            )

        root.append([Sym("embedded_fonts"), False])

        text = serialize_sexpr(root)
        if not verify_parentheses_balanced(text):
            raise ValueError("Generated .kicad_pcb S-expression has unbalanced parentheses")
        return text

    def _build_footprint_node(
        self,
        project_name: str,
        comp: Component,
        placed: PlacedComponent,
        pin_to_net: dict[tuple[str, str], str],
    ) -> list[Any]:
        part = self.catalog.resolve_component_part(comp)
        side = "F" if placed.layer == "F.Cu" else "B"
        silk_layer = f"{side}.SilkS"
        crtyd_layer = f"{side}.CrtYd"
        fab_layer = f"{side}.Fab"

        half_w = part.courtyard_mm.width / 2.0
        half_h = part.courtyard_mm.height / 2.0
        ref_offset_y = -(half_h + 0.6)
        attr_kind = "through_hole" if any(p.pad_type == "thru_hole" for p in part.pads) else "smd"

        fp_node: list[Any] = [
            Sym("footprint"),
            comp.footprint,
            [Sym("layer"), placed.layer],
            [Sym("uuid"), det_uuid(project_name, f"fp:{comp.ref}")],
            _at_node(
                placed.x_mm + self.origin_x_mm,
                placed.y_mm + self.origin_y_mm,
                placed.rotation_deg,
            ),
            [
                Sym("property"),
                "Reference",
                comp.ref,
                _at_node(0.0, ref_offset_y, placed.rotation_deg),
                [Sym("layer"), silk_layer],
                [Sym("uuid"), det_uuid(project_name, f"fp:{comp.ref}:ref")],
                [
                    Sym("effects"),
                    [
                        Sym("font"),
                        [Sym("size"), fmt_num(1), fmt_num(1)],
                        [Sym("thickness"), fmt_num(0.15)],
                    ],
                ],
            ],
            [
                Sym("property"),
                "Value",
                comp.value,
                _at_node(0.0, 0.0, placed.rotation_deg),
                [Sym("layer"), fab_layer],
                [Sym("uuid"), det_uuid(project_name, f"fp:{comp.ref}:val")],
                [
                    Sym("effects"),
                    [
                        Sym("font"),
                        [Sym("size"), fmt_num(1), fmt_num(1)],
                        [Sym("thickness"), fmt_num(0.15)],
                    ],
                ],
            ],
            [Sym("attr"), Sym(attr_kind)],
        ]

        # Courtyard box (4 closed fp_line segments on F.CrtYd / B.CrtYd)
        crtyd_edges = [
            ((-half_w, -half_h), (half_w, -half_h)),
            ((half_w, -half_h), (half_w, half_h)),
            ((half_w, half_h), (-half_w, half_h)),
            ((-half_w, half_h), (-half_w, -half_h)),
        ]
        for edge_idx, ((x1, y1), (x2, y2)) in enumerate(crtyd_edges):
            fp_node.append(
                [
                    Sym("fp_line"),
                    [Sym("start"), fmt_num(x1), fmt_num(y1)],
                    [Sym("end"), fmt_num(x2), fmt_num(y2)],
                    [
                        Sym("stroke"),
                        [Sym("width"), fmt_num(0.05)],
                        [Sym("type"), Sym("solid")],
                    ],
                    [Sym("layer"), crtyd_layer],
                    [Sym("uuid"), det_uuid(project_name, f"fp:{comp.ref}:crtyd:{edge_idx}")],
                ]
            )

        # Pads
        for pad in part.pads:
            pad_node: list[Any] = [
                Sym("pad"),
                pad.number,
                Sym(pad.pad_type),
                Sym(pad.shape),
                _at_node(pad.x_mm, pad.y_mm, placed.rotation_deg),
                [Sym("size"), fmt_num(pad.width_mm), fmt_num(pad.height_mm)],
            ]
            if pad.pad_type == "thru_hole":
                assert pad.drill_mm is not None
                pad_node.append([Sym("drill"), fmt_num(pad.drill_mm)])
                pad_node.append([Sym("layers"), "*.Cu", "*.Mask"])
                pad_node.append([Sym("remove_unused_layers"), False])
            else:
                pad_node.append(
                    [Sym("layers"), f"{side}.Cu", f"{side}.Mask", f"{side}.Paste"]
                )
            if pad.shape == "roundrect":
                pad_node.append([Sym("roundrect_rratio"), fmt_num(0.25)])

            net_name = pin_to_net.get((comp.ref, pad.number))
            if net_name is not None:
                pad_node.append([Sym("net"), net_name])

            pad_node.append(
                [Sym("uuid"), det_uuid(project_name, f"fp:{comp.ref}:pad:{pad.number}")]
            )
            fp_node.append(pad_node)

        fp_node.append([Sym("embedded_fonts"), False])
        return fp_node

    def export(
        self,
        ir: ProjectIR,
        placement: PlacementResult,
        output_path: Path | str,
    ) -> Path:
        """Write a deterministic KiCad 10 .kicad_pcb file atomically and return its path."""
        target = Path(output_path)
        text = self.build_pcb_text(ir, placement)
        _atomic_write_text(target, text)
        return target

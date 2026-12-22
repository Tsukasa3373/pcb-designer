"""One-way deterministic KiCad .kicad_pcb exporter."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pcb_designer.catalog.loader import PartCatalog
from pcb_designer.ir.schema import Component, ProjectIR
from pcb_designer.solver.placement_solver import PlacedComponent, PlacementResult
from pcb_designer.state.project_manager import _atomic_write_text

from .sexpr import Sym, det_uuid, fmt_num, serialize_sexpr, verify_parentheses_balanced


def _build_layers_node(layer_count: int) -> list[Any]:
    layers: list[Any] = [Sym("layers"), [0, "F.Cu", Sym("signal")]]
    if layer_count > 2:
        for inner_idx in range(1, layer_count - 1):
            layers.append([inner_idx, f"In{inner_idx}.Cu", Sym("signal")])
    if layer_count >= 2:
        layers.append([31, "B.Cu", Sym("signal")])

    layers.extend(
        [
            [32, "B.Adhes", Sym("user"), "B.Adhesive"],
            [33, "F.Adhes", Sym("user"), "F.Adhesive"],
            [34, "B.Paste", Sym("user")],
            [35, "F.Paste", Sym("user")],
            [36, "B.SilkS", Sym("user"), "B.Silkscreen"],
            [37, "F.SilkS", Sym("user"), "F.Silkscreen"],
            [38, "B.Mask", Sym("user")],
            [39, "F.Mask", Sym("user")],
            [40, "Dwgs.User", Sym("user"), "User.Drawings"],
            [41, "Cmts.User", Sym("user"), "User.Comments"],
            [42, "Eco1.User", Sym("user"), "User.Eco1"],
            [43, "Eco2.User", Sym("user"), "User.Eco2"],
            [44, "Edge.Cuts", Sym("user")],
            [45, "Margin", Sym("user")],
            [46, "B.CrtYd", Sym("user"), "B.Courtyard"],
            [47, "F.CrtYd", Sym("user"), "F.Courtyard"],
            [48, "B.Fab", Sym("user")],
            [49, "F.Fab", Sym("user")],
        ]
    )
    return layers


def _at_node(x: float, y: float, rotation_deg: float = 0.0) -> list[Any]:
    if abs(rotation_deg) < 1e-6:
        return [Sym("at"), fmt_num(x), fmt_num(y)]
    return [Sym("at"), fmt_num(x), fmt_num(y), fmt_num(rotation_deg)]


class KiCadPcbExporter:
    """Compile a ProjectIR and PlacementResult into a self-contained .kicad_pcb file."""

    def __init__(self, catalog: PartCatalog | None = None) -> None:
        self.catalog = catalog if catalog is not None else PartCatalog()

    def build_pcb_text(self, ir: ProjectIR, placement: PlacementResult) -> str:
        """Build deterministic KiCad S-expression text without side effects."""
        board_w = ir.board.width_mm
        board_h = ir.board.height_mm

        root: list[Any] = [
            Sym("kicad_pcb"),
            [Sym("version"), 20221018],
            [Sym("generator"), Sym("pcb_designer")],
            [Sym("general"), [Sym("thickness"), fmt_num(1.6)]],
            [Sym("paper"), "A4"],
            _build_layers_node(ir.board.layers),
            [Sym("setup"), [Sym("pad_to_mask_clearance"), fmt_num(0)]],
        ]

        # Net table: net 0 is always the unconnected net ""
        root.append([Sym("net"), 0, ""])
        net_id_by_name: dict[str, int] = {}
        pin_to_net: dict[tuple[str, str], tuple[int, str]] = {}
        for idx, net in enumerate(ir.nets, start=1):
            net_id_by_name[net.name] = idx
            root.append([Sym("net"), idx, net.name])
            for conn in net.connections:
                pin_to_net[(conn.ref, conn.pin)] = (idx, net.name)

        # Board outline (Edge.Cuts closed rectangle)
        corners = [
            ((0.0, 0.0), (board_w, 0.0)),
            ((board_w, 0.0), (board_w, board_h)),
            ((board_w, board_h), (0.0, board_h)),
            ((0.0, board_h), (0.0, 0.0)),
        ]
        for edge_idx, ((x1, y1), (x2, y2)) in enumerate(corners):
            root.append(
                [
                    Sym("gr_line"),
                    [Sym("start"), fmt_num(x1), fmt_num(y1)],
                    [Sym("end"), fmt_num(x2), fmt_num(y2)],
                    [Sym("layer"), "Edge.Cuts"],
                    [Sym("width"), fmt_num(0.1)],
                    [Sym("tstamp"), det_uuid(ir.project_name, f"edge:{edge_idx}")],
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

        text = serialize_sexpr(root)
        if not verify_parentheses_balanced(text):
            raise ValueError("Generated .kicad_pcb S-expression has unbalanced parentheses")
        return text

    def _build_footprint_node(
        self,
        project_name: str,
        comp: Component,
        placed: PlacedComponent,
        pin_to_net: dict[tuple[str, str], tuple[int, str]],
    ) -> list[Any]:
        part = self.catalog.resolve_component_part(comp)
        side = "F" if placed.layer == "F.Cu" else "B"
        silk_layer = f"{side}.SilkS"
        crtyd_layer = f"{side}.CrtYd"
        fab_layer = f"{side}.Fab"

        half_w = part.courtyard_mm.width / 2.0
        half_h = part.courtyard_mm.height / 2.0
        ref_offset_y = -(half_h + 0.6)

        fp_node: list[Any] = [
            Sym("footprint"),
            comp.footprint,
            [Sym("layer"), placed.layer],
            [Sym("tstamp"), det_uuid(project_name, f"fp:{comp.ref}")],
            _at_node(placed.x_mm, placed.y_mm, placed.rotation_deg),
            [
                Sym("fp_text"),
                Sym("reference"),
                comp.ref,
                _at_node(0.0, ref_offset_y, placed.rotation_deg),
                [Sym("layer"), silk_layer],
                [Sym("tstamp"), det_uuid(project_name, f"fp:{comp.ref}:ref")],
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
                Sym("fp_text"),
                Sym("value"),
                comp.value,
                _at_node(0.0, 0.0, placed.rotation_deg),
                [Sym("layer"), fab_layer],
                [Sym("tstamp"), det_uuid(project_name, f"fp:{comp.ref}:val")],
                [
                    Sym("effects"),
                    [
                        Sym("font"),
                        [Sym("size"), fmt_num(1), fmt_num(1)],
                        [Sym("thickness"), fmt_num(0.15)],
                    ],
                ],
            ],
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
                    [Sym("tstamp"), det_uuid(project_name, f"fp:{comp.ref}:crtyd:{edge_idx}")],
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
            else:
                pad_node.append(
                    [Sym("layers"), f"{side}.Cu", f"{side}.Paste", f"{side}.Mask"]
                )
            if pad.shape == "roundrect":
                pad_node.append([Sym("roundrect_rratio"), fmt_num(0.25)])

            net_info = pin_to_net.get((comp.ref, pad.number))
            if net_info is not None:
                net_id, net_name = net_info
                pad_node.append([Sym("net"), net_id, net_name])

            pad_node.append(
                [Sym("tstamp"), det_uuid(project_name, f"fp:{comp.ref}:pad:{pad.number}")]
            )
            fp_node.append(pad_node)

        return fp_node

    def export(
        self,
        ir: ProjectIR,
        placement: PlacementResult,
        output_path: Path | str,
    ) -> Path:
        """Write a deterministic .kicad_pcb file atomically and return its path."""
        target = Path(output_path)
        text = self.build_pcb_text(ir, placement)
        _atomic_write_text(target, text)
        return target

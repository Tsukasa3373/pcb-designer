"""Pure-Python deterministic Specctra DSN exporter (no pcbnew dependency)."""

from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from pcb_designer.catalog.loader import PadSpec, PartCatalog
from pcb_designer.exporter.kicad_pcb import (
    DEFAULT_ORIGIN_X_MM,
    DEFAULT_ORIGIN_Y_MM,
)
from pcb_designer.exporter.sexpr import (
    Sym,
    fmt_num,
    serialize_sexpr,
    verify_parentheses_balanced,
)
from pcb_designer.ir.constraints import TraceWidthConstraint
from pcb_designer.ir.schema import ProjectIR
from pcb_designer.solver.placement_solver import PlacementResult
from pcb_designer.state.project_manager import _atomic_write_text

DEFAULT_VIA_PADSTACK = "Via_600_300_um"
DEFAULT_TRACE_WIDTH_UM = 250
DEFAULT_CLEARANCE_UM = 200

_SAFE_PIN_REF_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _mm_to_um(value_mm: float) -> Sym:
    return fmt_num(round(value_mm * 1000.0, 1))


def _copper_layers(layer_count: int) -> list[str]:
    layers = ["F.Cu"]
    if layer_count > 2:
        for idx in range(1, layer_count - 1):
            layers.append(f"In{idx}.Cu")
    if layer_count >= 2:
        layers.append("B.Cu")
    return layers


def _dim_token(value_mm: float) -> str:
    return str(fmt_num(round(value_mm * 1000.0, 1))).replace(".", "p")


def _padstack_id(pad: PadSpec, side_layer: str) -> str:
    layer_tag = "ALL" if pad.pad_type == "thru_hole" else side_layer.replace(".", "")
    return (
        f"Pad_{pad.pad_type}_{pad.shape}_"
        f"{_dim_token(pad.width_mm)}x{_dim_token(pad.height_mm)}_{layer_tag}"
    )


def _pad_shape_node(pad: PadSpec, layer_name: str) -> list[Any]:
    w_um = round(pad.width_mm * 1000.0, 1)
    h_um = round(pad.height_mm * 1000.0, 1)
    if pad.shape == "circle" and abs(w_um - h_um) < 1e-3:
        return [Sym("shape"), [Sym("circle"), Sym(layer_name), fmt_num(w_um)]]
    half_w = w_um / 2.0
    half_h = h_um / 2.0
    return [
        Sym("shape"),
        [
            Sym("rect"),
            Sym(layer_name),
            fmt_num(-half_w),
            fmt_num(-half_h),
            fmt_num(half_w),
            fmt_num(half_h),
        ],
    ]


class SpecctraDsnExporter:
    """Compile ProjectIR + PlacementResult into a self-contained Specctra .dsn file."""

    def __init__(
        self,
        catalog: PartCatalog | None = None,
        origin_x_mm: float = DEFAULT_ORIGIN_X_MM,
        origin_y_mm: float = DEFAULT_ORIGIN_Y_MM,
    ) -> None:
        self.catalog = catalog if catalog is not None else PartCatalog()
        self.origin_x_mm = float(origin_x_mm)
        self.origin_y_mm = float(origin_y_mm)

    def build_dsn_text(self, ir: ProjectIR, placement: PlacementResult) -> str:
        """Build deterministic Specctra DSN text with KiCad (+Y down) -> Specctra (+Y up)."""
        copper_layers = _copper_layers(ir.board.layers)
        ox = self.origin_x_mm
        oy = self.origin_y_mm
        x0_um = _mm_to_um(ox)
        x1_um = _mm_to_um(ox + ir.board.width_mm)
        y0_um = _mm_to_um(-oy)
        y1_um = _mm_to_um(-(oy + ir.board.height_mm))

        parser_node: list[Any] = [
            Sym("parser"),
            [Sym("host_cad"), "pcb_designer"],
            [Sym("host_version"), "0.5.0"],
        ]

        structure_node: list[Any] = [Sym("structure")]
        for layer_name in copper_layers:
            structure_node.append([Sym("layer"), Sym(layer_name), [Sym("type"), Sym("signal")]])
        structure_node.append(
            [
                Sym("boundary"),
                [
                    Sym("path"),
                    Sym("pcb"),
                    0,
                    x0_um,
                    y0_um,
                    x1_um,
                    y0_um,
                    x1_um,
                    y1_um,
                    x0_um,
                    y1_um,
                    x0_um,
                    y0_um,
                ],
            ]
        )
        structure_node.append([Sym("via"), DEFAULT_VIA_PADSTACK])
        structure_node.append(
            [
                Sym("rule"),
                [Sym("width"), DEFAULT_TRACE_WIDTH_UM],
                [Sym("clearance"), DEFAULT_CLEARANCE_UM],
            ]
        )

        # Group placements by image key while preserving deterministic order
        components_by_image: dict[str, list[tuple[str, Any, Any]]] = defaultdict(list)
        image_side_layer: dict[str, str] = {}
        image_part: dict[str, Any] = {}
        for comp in ir.components:
            if comp.ref not in placement.placements:
                raise KeyError(f"Missing placement entry for component '{comp.ref}'")
            placed = placement.placements[comp.ref]
            part = self.catalog.resolve_component_part(comp)
            image_key = comp.footprint if placed.layer == "F.Cu" else f"{comp.footprint}:B"
            components_by_image[image_key].append((comp.ref, comp, placed))
            image_side_layer[image_key] = placed.layer
            image_part[image_key] = part

        placement_node: list[Any] = [Sym("placement")]
        for image_key, entries in components_by_image.items():
            comp_group: list[Any] = [Sym("component"), image_key]
            for ref, _, placed in entries:
                side_kw = Sym("front") if placed.layer == "F.Cu" else Sym("back")
                dsn_rot = fmt_num((-placed.rotation_deg) % 360.0)
                comp_group.append(
                    [
                        Sym("place"),
                        ref,
                        _mm_to_um(placed.x_mm + ox),
                        _mm_to_um(-(placed.y_mm + oy)),
                        side_kw,
                        dsn_rot,
                    ]
                )
            placement_node.append(comp_group)

        # Library: images + padstacks + default via padstack
        library_node: list[Any] = [Sym("library")]
        padstacks_def: dict[str, list[Any]] = {}

        for image_key, part in image_part.items():
            side_layer = image_side_layer[image_key]
            image_node: list[Any] = [Sym("image"), image_key]
            for pad in part.pads:
                ps_id = _padstack_id(pad, side_layer)
                image_node.append(
                    [
                        Sym("pin"),
                        ps_id,
                        pad.number,
                        _mm_to_um(pad.x_mm),
                        _mm_to_um(-pad.y_mm),
                    ]
                )
                if ps_id not in padstacks_def:
                    ps_node: list[Any] = [Sym("padstack"), ps_id]
                    if pad.pad_type == "thru_hole":
                        for layer_name in copper_layers:
                            ps_node.append(_pad_shape_node(pad, layer_name))
                    else:
                        ps_node.append(_pad_shape_node(pad, side_layer))
                    ps_node.append([Sym("attach"), Sym("off")])
                    padstacks_def[ps_id] = ps_node
            library_node.append(image_node)

        for ps_node in padstacks_def.values():
            library_node.append(ps_node)

        via_ps: list[Any] = [Sym("padstack"), DEFAULT_VIA_PADSTACK]
        for layer_name in copper_layers:
            via_ps.append([Sym("shape"), [Sym("circle"), Sym(layer_name), 600]])
        via_ps.append([Sym("attach"), Sym("off")])
        library_node.append(via_ps)

        # Network & TraceWidthConstraint net classes
        network_node: list[Any] = [Sym("network")]
        for net in ir.nets:
            pins_node: list[Any] = [Sym("pins")]
            for conn in net.connections:
                pin_ref = f"{conn.ref}-{conn.pin}"
                if _SAFE_PIN_REF_RE.match(pin_ref):
                    pins_node.append(Sym(pin_ref))
                else:
                    pins_node.append(pin_ref)
            network_node.append([Sym("net"), net.name, pins_node])

        constrained_by_net: dict[str, TraceWidthConstraint] = {}
        for constraint in ir.constraints:
            if isinstance(constraint, TraceWidthConstraint):
                constrained_by_net[constraint.net] = constraint

        unconstrained_nets = [
            net.name for net in ir.nets if net.name not in constrained_by_net
        ]
        if unconstrained_nets:
            default_cls: list[Any] = [Sym("class"), "Default", *unconstrained_nets]
            default_cls.append([Sym("circuit"), [Sym("use_via"), DEFAULT_VIA_PADSTACK]])
            default_cls.append(
                [
                    Sym("rule"),
                    [Sym("width"), DEFAULT_TRACE_WIDTH_UM],
                    [Sym("clearance"), DEFAULT_CLEARANCE_UM],
                ]
            )
            network_node.append(default_cls)

        for net in ir.nets:
            con = constrained_by_net.get(net.name)
            if con is None:
                continue
            width_um = round(con.width_mm * 1000.0)
            clearance_um = (
                round(con.clearance_mm * 1000.0)
                if con.clearance_mm is not None
                else DEFAULT_CLEARANCE_UM
            )
            cls_node: list[Any] = [
                Sym("class"),
                f"NetClass_{net.name}",
                net.name,
                [Sym("circuit"), [Sym("use_via"), DEFAULT_VIA_PADSTACK]],
                [
                    Sym("rule"),
                    [Sym("width"), width_um],
                    [Sym("clearance"), clearance_um],
                ],
            ]
            network_node.append(cls_node)

        root: list[Any] = [
            Sym("pcb"),
            f"{ir.project_name}.dsn",
            parser_node,
            [Sym("resolution"), Sym("um"), 10],
            [Sym("unit"), Sym("um")],
            structure_node,
            placement_node,
            library_node,
            network_node,
            [Sym("wiring")],
        ]

        text = serialize_sexpr(root)
        if not verify_parentheses_balanced(text):
            raise ValueError("Generated Specctra DSN has unbalanced parentheses")
        return text

    def export(
        self,
        ir: ProjectIR,
        placement: PlacementResult,
        output_path: Path | str,
    ) -> Path:
        """Atomically write a deterministic Specctra .dsn file and return its path."""
        target = Path(output_path)
        text = self.build_dsn_text(ir, placement)
        _atomic_write_text(target, text)
        return target

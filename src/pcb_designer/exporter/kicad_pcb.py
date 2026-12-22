"""One-way deterministic KiCad .kicad_pcb exporter."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from pcb_designer.catalog.loader import CatalogPart, PadSpec, PartCatalog
from pcb_designer.ir.schema import Component, ProjectIR
from pcb_designer.solver.placement_solver import PlacedComponent, PlacementResult
from pcb_designer.state.project_manager import _atomic_write_text

from .sexpr import Sym, det_uuid, fmt_num, serialize_sexpr, verify_parentheses_balanced

DEFAULT_ORIGIN_X_MM: float = 100.0
DEFAULT_ORIGIN_Y_MM: float = 80.0
KICAD10_FORMAT_VERSION: int = 20260206

SILK_STROKE_WIDTH_MM: float = 0.12
SILK_PAD_CLEARANCE_MM: float = 0.12
SILK_MIN_SEGMENT_MM: float = 0.15
PIN1_DOT_RADIUS_MM: float = 0.14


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


def _subtract_intervals(
    start: float,
    end: float,
    blocked: list[tuple[float, float]],
) -> list[tuple[float, float]]:
    """Subtract blocked 1D intervals from [start, end] keeping segments >= SILK_MIN_SEGMENT_MM."""
    if end <= start:
        return []
    merged: list[tuple[float, float]] = []
    for lo, hi in sorted(blocked):
        lo_c = max(start, lo)
        hi_c = min(end, hi)
        if hi_c <= lo_c:
            continue
        if merged and lo_c <= merged[-1][1] + 1e-6:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi_c))
        else:
            merged.append((lo_c, hi_c))

    result: list[tuple[float, float]] = []
    cursor = start
    for lo, hi in merged:
        if lo - cursor >= SILK_MIN_SEGMENT_MM:
            result.append((cursor, lo))
        cursor = max(cursor, hi)
    if end - cursor >= SILK_MIN_SEGMENT_MM:
        result.append((cursor, end))
    return result


def _clip_h_segment(
    y: float,
    x0: float,
    x1: float,
    avoid_boxes: list[tuple[float, float, float, float]],
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    lo_x, hi_x = (x0, x1) if x0 <= x1 else (x1, x0)
    blocked = [
        (bx0, bx1)
        for bx0, by0, bx1, by1 in avoid_boxes
        if by0 < y < by1
    ]
    return [
        ((a, y), (b, y))
        for a, b in _subtract_intervals(lo_x, hi_x, blocked)
    ]


def _clip_v_segment(
    x: float,
    y0: float,
    y1: float,
    avoid_boxes: list[tuple[float, float, float, float]],
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    lo_y, hi_y = (y0, y1) if y0 <= y1 else (y1, y0)
    blocked = [
        (by0, by1)
        for bx0, by0, bx1, by1 in avoid_boxes
        if bx0 < x < bx1
    ]
    return [
        ((x, a), (x, b))
        for a, b in _subtract_intervals(lo_y, hi_y, blocked)
    ]


def _point_to_box_distance(
    px: float,
    py: float,
    box: tuple[float, float, float, float],
) -> float:
    bx0, by0, bx1, by1 = box
    dx = max(bx0 - px, 0.0, px - bx1)
    dy = max(by0 - py, 0.0, py - by1)
    return math.hypot(dx, dy)


def _point_to_segment_distance(
    px: float,
    py: float,
    p1: tuple[float, float],
    p2: tuple[float, float],
) -> float:
    x1, y1 = p1
    x2, y2 = p2
    dx = x2 - x1
    dy = y2 - y1
    denom = dx * dx + dy * dy
    if denom < 1e-12:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / denom))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _segment_intersects_segment(
    a1: tuple[float, float],
    a2: tuple[float, float],
    b1: tuple[float, float],
    b2: tuple[float, float],
) -> bool:
    def _orient(p: tuple[float, float], q: tuple[float, float], r: tuple[float, float]) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    def _on_seg(p: tuple[float, float], q: tuple[float, float], r: tuple[float, float]) -> bool:
        return (
            min(p[0], r[0]) - 1e-9 <= q[0] <= max(p[0], r[0]) + 1e-9
            and min(p[1], r[1]) - 1e-9 <= q[1] <= max(p[1], r[1]) + 1e-9
        )

    o1 = _orient(a1, a2, b1)
    o2 = _orient(a1, a2, b2)
    o3 = _orient(b1, b2, a1)
    o4 = _orient(b1, b2, a2)
    if (o1 > 0) != (o2 > 0) and (o3 > 0) != (o4 > 0):
        return True
    if abs(o1) < 1e-9 and _on_seg(a1, b1, a2):
        return True
    if abs(o2) < 1e-9 and _on_seg(a1, b2, a2):
        return True
    if abs(o3) < 1e-9 and _on_seg(b1, a1, b2):
        return True
    if abs(o4) < 1e-9 and _on_seg(b1, a2, b2):
        return True
    return False


def _segment_to_box_distance(
    p1: tuple[float, float],
    p2: tuple[float, float],
    box: tuple[float, float, float, float],
) -> float:
    bx0, by0, bx1, by1 = box
    if bx0 <= p1[0] <= bx1 and by0 <= p1[1] <= by1:
        return 0.0
    if bx0 <= p2[0] <= bx1 and by0 <= p2[1] <= by1:
        return 0.0
    corners = [(bx0, by0), (bx1, by0), (bx1, by1), (bx0, by1)]
    edges = [(corners[i], corners[(i + 1) % 4]) for i in range(4)]
    for e1, e2 in edges:
        if _segment_intersects_segment(p1, p2, e1, e2):
            return 0.0
    dists = [_point_to_box_distance(p1[0], p1[1], box), _point_to_box_distance(p2[0], p2[1], box)]
    for cx, cy in corners:
        dists.append(_point_to_segment_distance(cx, cy, p1, p2))
    return min(dists)


def _find_pin1_dot_center(
    pin1_pad: PadSpec,
    pin1_box: tuple[float, float, float, float],
    pad_boxes: list[tuple[float, float, float, float]],
    x_min: float,
    x_max: float,
    y_min: float,
    y_max: float,
) -> tuple[float, float] | None:
    stroke_half = SILK_STROKE_WIDTH_MM / 2.0
    r_out = PIN1_DOT_RADIUS_MM + stroke_half
    inner_margin = stroke_half + r_out + 0.04
    cx_lo = x_min + inner_margin
    cx_hi = x_max - inner_margin
    cy_lo = y_min + inner_margin
    cy_hi = y_max - inner_margin
    if cx_lo > cx_hi or cy_lo > cy_hi:
        return None

    min_pad_dist = r_out + SILK_PAD_CLEARANCE_MM
    inward_x = 1.0 if pin1_pad.x_mm <= 0.0 else -1.0
    inward_y = 1.0 if pin1_pad.y_mm <= 0.0 else -1.0
    offset_x = pin1_pad.width_mm / 2.0 + min_pad_dist + 0.08
    offset_y = pin1_pad.height_mm / 2.0 + min_pad_dist + 0.08

    candidates: list[tuple[float, float]] = [
        (pin1_pad.x_mm + inward_x * offset_x, pin1_pad.y_mm),
        (pin1_pad.x_mm, pin1_pad.y_mm + inward_y * offset_y),
        (pin1_pad.x_mm + inward_x * offset_x, pin1_pad.y_mm + inward_y * offset_y),
        (pin1_pad.x_mm + inward_x * offset_x, pin1_pad.y_mm - inward_y * offset_y),
        (pin1_pad.x_mm - inward_x * offset_x, pin1_pad.y_mm + inward_y * offset_y),
        (cx_lo if inward_x > 0 else cx_hi, cy_lo if inward_y > 0 else cy_hi),
    ]

    # Deterministic interior fallback grid sorted by proximity to pin 1
    steps = 7
    grid_points: list[tuple[float, float]] = []
    for ix in range(steps):
        fx = ix / (steps - 1)
        gx = cx_lo + fx * (cx_hi - cx_lo)
        for iy in range(steps):
            fy = iy / (steps - 1)
            gy = cy_lo + fy * (cy_hi - cy_lo)
            grid_points.append((gx, gy))
    grid_points.sort(
        key=lambda pt: (round(math.hypot(pt[0] - pin1_pad.x_mm, pt[1] - pin1_pad.y_mm), 4), pt[1], pt[0])
    )
    candidates.extend(grid_points)

    other_boxes = [box for box in pad_boxes if box != pin1_box]
    for cx, cy in candidates:
        cx_r = round(cx, 3)
        cy_r = round(cy, 3)
        if not (cx_lo - 1e-6 <= cx_r <= cx_hi + 1e-6 and cy_lo - 1e-6 <= cy_r <= cy_hi + 1e-6):
            continue
        if not all(_point_to_box_distance(cx_r, cy_r, box) >= min_pad_dist - 1e-6 for box in pad_boxes):
            continue
        # Ensure the dot is unambiguously closer to pin 1 than to any neighboring pad
        d_pin1 = _point_to_box_distance(cx_r, cy_r, pin1_box)
        if other_boxes and min(_point_to_box_distance(cx_r, cy_r, box) for box in other_boxes) < d_pin1 + 0.25 - 1e-6:
            continue
        return (cx_r, cy_r)
    return None


def _build_silkscreen_nodes(
    project_name: str,
    comp: Component,
    part: CatalogPart,
    silk_layer: str,
) -> list[list[Any]]:
    """Build deterministic pad-safe silkscreen outline and polarity/pin-1 markers."""
    half_w = part.courtyard_mm.width / 2.0
    half_h = part.courtyard_mm.height / 2.0
    inset = SILK_STROKE_WIDTH_MM / 2.0
    x_min, x_max = -(half_w - inset), half_w - inset
    y_min, y_max = -(half_h - inset), half_h - inset

    pad_boxes = [
        (
            pad.x_mm - pad.width_mm / 2.0,
            pad.y_mm - pad.height_mm / 2.0,
            pad.x_mm + pad.width_mm / 2.0,
            pad.y_mm + pad.height_mm / 2.0,
        )
        for pad in part.pads
    ]
    pad_expand = SILK_PAD_CLEARANCE_MM + SILK_STROKE_WIDTH_MM / 2.0
    avoid_boxes = [
        (bx0 - pad_expand, by0 - pad_expand, bx1 + pad_expand, by1 + pad_expand)
        for bx0, by0, bx1, by1 in pad_boxes
    ]

    segments: list[tuple[tuple[float, float], tuple[float, float]]] = []
    dot_center: tuple[float, float] | None = None

    cathode_pin = next(
        (pin for pin in comp.pins if pin.name.strip().lower() in ("cathode", "k")),
        None,
    )
    is_polarized_2pin = len(part.pads) == 2 and (
        part.category.lower() in ("led", "diode") or cathode_pin is not None
    )
    is_smd_2pin = len(part.pads) == 2 and all(pad.pad_type == "smd" for pad in part.pads)

    if is_polarized_2pin:
        p0, p1 = part.pads[0], part.pads[1]
        cathode_num = cathode_pin.number if cathode_pin is not None else "2"
        cathode_pad = next((p for p in part.pads if p.number == cathode_num), p1)
        if abs(p0.x_mm - p1.x_mm) >= abs(p0.y_mm - p1.y_mm):
            segments.extend(_clip_h_segment(y_min, x_min, x_max, avoid_boxes))
            segments.extend(_clip_h_segment(y_max, x_min, x_max, avoid_boxes))
            bar_x = x_max if cathode_pad.x_mm >= 0.0 else x_min
            segments.extend(_clip_v_segment(bar_x, y_min, y_max, avoid_boxes))
        else:
            segments.extend(_clip_v_segment(x_min, y_min, y_max, avoid_boxes))
            segments.extend(_clip_v_segment(x_max, y_min, y_max, avoid_boxes))
            bar_y = y_max if cathode_pad.y_mm >= 0.0 else y_min
            segments.extend(_clip_h_segment(bar_y, x_min, x_max, avoid_boxes))
    elif is_smd_2pin:
        p0, p1 = part.pads[0], part.pads[1]
        if abs(p0.x_mm - p1.x_mm) >= abs(p0.y_mm - p1.y_mm):
            segments.extend(_clip_h_segment(y_min, x_min, x_max, avoid_boxes))
            segments.extend(_clip_h_segment(y_max, x_min, x_max, avoid_boxes))
        else:
            segments.extend(_clip_v_segment(x_min, y_min, y_max, avoid_boxes))
            segments.extend(_clip_v_segment(x_max, y_min, y_max, avoid_boxes))
    else:
        pin1_idx = next(
            (i for i, p in enumerate(part.pads) if p.number == "1"),
            0,
        )
        pin1_pad = part.pads[pin1_idx]
        pin1_box = pad_boxes[pin1_idx]
        dot_center = _find_pin1_dot_center(
            pin1_pad, pin1_box, pad_boxes, x_min, x_max, y_min, y_max
        )
        if dot_center is not None:
            segments.extend(_clip_h_segment(y_min, x_min, x_max, avoid_boxes))
            segments.extend(_clip_v_segment(x_max, y_min, y_max, avoid_boxes))
            segments.extend(_clip_h_segment(y_max, x_min, x_max, avoid_boxes))
            segments.extend(_clip_v_segment(x_min, y_min, y_max, avoid_boxes))
        else:
            # Corner chamfer near pin 1 when interior dot cannot clear all pads
            chamfer = min(0.35, (x_max - x_min) * 0.2, (y_max - y_min) * 0.2)
            sx = -1.0 if pin1_pad.x_mm <= 0.0 else 1.0
            sy = -1.0 if pin1_pad.y_mm <= 0.0 else 1.0
            diag_p1 = (sx * (abs(x_min if sx < 0 else x_max) - chamfer), y_min if sy < 0 else y_max)
            diag_p2 = (x_min if sx < 0 else x_max, sy * (abs(y_min if sy < 0 else y_max) - chamfer))
            use_chamfer = chamfer >= SILK_MIN_SEGMENT_MM and all(
                _segment_to_box_distance(diag_p1, diag_p2, box) >= pad_expand - 1e-6
                for box in pad_boxes
            )
            if use_chamfer:
                top_x0 = diag_p1[0] if (sy < 0 and sx < 0) else x_min
                top_x1 = diag_p1[0] if (sy < 0 and sx > 0) else x_max
                bot_x0 = diag_p1[0] if (sy > 0 and sx < 0) else x_min
                bot_x1 = diag_p1[0] if (sy > 0 and sx > 0) else x_max
                left_y0 = diag_p2[1] if (sx < 0 and sy < 0) else y_min
                left_y1 = diag_p2[1] if (sx < 0 and sy > 0) else y_max
                right_y0 = diag_p2[1] if (sx > 0 and sy < 0) else y_min
                right_y1 = diag_p2[1] if (sx > 0 and sy > 0) else y_max
                segments.extend(_clip_h_segment(y_min, top_x0, top_x1, avoid_boxes))
                segments.extend(_clip_v_segment(x_max, right_y0, right_y1, avoid_boxes))
                segments.extend(_clip_h_segment(y_max, bot_x0, bot_x1, avoid_boxes))
                segments.extend(_clip_v_segment(x_min, left_y0, left_y1, avoid_boxes))
                segments.append((diag_p1, diag_p2))
            else:
                segments.extend(_clip_h_segment(y_min, x_min, x_max, avoid_boxes))
                segments.extend(_clip_v_segment(x_max, y_min, y_max, avoid_boxes))
                segments.extend(_clip_h_segment(y_max, x_min, x_max, avoid_boxes))
                segments.extend(_clip_v_segment(x_min, y_min, y_max, avoid_boxes))

    nodes: list[list[Any]] = []
    for idx, ((x1, y1), (x2, y2)) in enumerate(segments):
        nodes.append(
            [
                Sym("fp_line"),
                [Sym("start"), fmt_num(x1), fmt_num(y1)],
                [Sym("end"), fmt_num(x2), fmt_num(y2)],
                [
                    Sym("stroke"),
                    [Sym("width"), fmt_num(SILK_STROKE_WIDTH_MM)],
                    [Sym("type"), Sym("solid")],
                ],
                [Sym("layer"), silk_layer],
                [Sym("uuid"), det_uuid(project_name, f"fp:{comp.ref}:silk:{idx}")],
            ]
        )

    if dot_center is not None:
        cx, cy = dot_center
        nodes.append(
            [
                Sym("fp_circle"),
                [Sym("center"), fmt_num(cx), fmt_num(cy)],
                [Sym("end"), fmt_num(cx + PIN1_DOT_RADIUS_MM), fmt_num(cy)],
                [
                    Sym("stroke"),
                    [Sym("width"), fmt_num(SILK_STROKE_WIDTH_MM)],
                    [Sym("type"), Sym("solid")],
                ],
                [Sym("fill"), True],
                [Sym("layer"), silk_layer],
                [Sym("uuid"), det_uuid(project_name, f"fp:{comp.ref}:silk:pin1")],
            ]
        )

    return nodes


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

        # Pad-safe silkscreen outline and polarity / pin-1 marker
        fp_node.extend(
            _build_silkscreen_nodes(project_name, comp, part, silk_layer)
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

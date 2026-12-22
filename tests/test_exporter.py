"""Unit tests for the deterministic KiCad 10 .kicad_pcb exporter using parse_sexpr AST validation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from pcb_designer.catalog import PartCatalog
from pcb_designer.exporter import (
    DEFAULT_ORIGIN_X_MM,
    DEFAULT_ORIGIN_Y_MM,
    KICAD10_FORMAT_VERSION,
    KiCadPcbExporter,
    parse_sexpr,
    verify_parentheses_balanced,
)
from pcb_designer.ir import (
    BoardSpec,
    Net,
    NetConnection,
    PlaceRelativeConstraint,
    ProjectIR,
)
from pcb_designer.solver import PlacementSolver
from pcb_designer.state import ProjectManager


def _find_child(node: list[Any], keyword: str) -> list[Any] | None:
    for item in node[1:]:
        if isinstance(item, list) and item and item[0] == keyword:
            return item
    return None


def _find_children(node: list[Any], keyword: str) -> list[list[Any]]:
    return [
        item
        for item in node[1:]
        if isinstance(item, list) and item and item[0] == keyword
    ]


def _make_demo_ir(layers: int = 2) -> ProjectIR:
    catalog = PartCatalog()
    return ProjectIR(
        project_name="export_led_demo",
        board=BoardSpec(width_mm=30.0, height_mm=20.0, layers=layers),
        components=[
            catalog.instantiate_component("Header_1x02", "J1", "5V_IN"),
            catalog.instantiate_component("R_0603", "R1", "330"),
            catalog.instantiate_component("LED_0603", "D1", "RED"),
        ],
        nets=[
            Net(name="VCC", connections=[NetConnection(ref="J1", pin="1"), NetConnection(ref="R1", pin="1")]),
            Net(name="N_LED", connections=[NetConnection(ref="R1", pin="2"), NetConnection(ref="D1", pin="1")]),
            Net(name="GND", connections=[NetConnection(ref="D1", pin="2"), NetConnection(ref="J1", pin="2")]),
        ],
        constraints=[
            PlaceRelativeConstraint(
                target_ref="R1", anchor_ref="J1", relation="right_of", distance_mm=3.0
            ),
            PlaceRelativeConstraint(
                target_ref="D1", anchor_ref="R1", relation="right_of", distance_mm=2.5
            ),
        ],
    )


def test_exporter_outputs_balanced_deterministic_kicad_pcb(tmp_path: Path) -> None:
    ir = _make_demo_ir()
    pm = ProjectManager(tmp_path)
    pm.save(ir)
    original_ir_text = pm.ir_path.read_text(encoding="utf-8")

    placement = PlacementSolver().solve(ir)
    for placed in placement.placements.values():
        assert 0.0 <= placed.x_mm <= ir.board.width_mm
        assert 0.0 <= placed.y_mm <= ir.board.height_mm

    exporter = KiCadPcbExporter()
    assert (exporter.origin_x_mm, exporter.origin_y_mm) == (
        DEFAULT_ORIGIN_X_MM,
        DEFAULT_ORIGIN_Y_MM,
    )

    out1 = exporter.export(ir, placement, tmp_path / "out1.kicad_pcb")
    out2 = exporter.export(ir, placement, tmp_path / "out2.kicad_pcb")

    text1 = out1.read_text(encoding="utf-8")
    text2 = out2.read_text(encoding="utf-8")
    assert text1 == text2
    assert verify_parentheses_balanced(text1) is True

    # Ensure legacy tokens are completely gone
    assert '(net 0 "")' not in text1
    assert "(tstamp " not in text1
    assert "(fp_text " not in text1

    ast = parse_sexpr(text1)
    assert ast[0] == "kicad_pcb"
    assert _find_child(ast, "version") == ["version", str(KICAD10_FORMAT_VERSION)]
    assert _find_child(ast, "generator") == ["generator", "pcbnew"]
    assert _find_child(ast, "generator_version") == ["generator_version", "10.0"]
    assert _find_child(ast, "embedded_fonts") == ["embedded_fonts", "no"]
    assert _find_children(ast, "net") == []

    general = _find_child(ast, "general")
    assert general is not None
    assert _find_child(general, "legacy_teardrops") == ["legacy_teardrops", "no"]

    # Board outline shifted by default A4 offset (100, 80)
    ox, oy = DEFAULT_ORIGIN_X_MM, DEFAULT_ORIGIN_Y_MM
    edge_lines = [
        node
        for node in _find_children(ast, "gr_line")
        if _find_child(node, "layer") == ["layer", "Edge.Cuts"]
    ]
    assert len(edge_lines) == 4
    expected_edges = [
        ((ox, oy), (ox + 30.0, oy)),
        ((ox + 30.0, oy), (ox + 30.0, oy + 20.0)),
        ((ox + 30.0, oy + 20.0), (ox, oy + 20.0)),
        ((ox, oy + 20.0), (ox, oy)),
    ]
    for line, (exp_start, exp_end) in zip(edge_lines, expected_edges):
        start = _find_child(line, "start")
        end = _find_child(line, "end")
        stroke = _find_child(line, "stroke")
        assert start is not None and end is not None and stroke is not None
        assert (float(start[1]), float(start[2])) == pytest.approx(exp_start)
        assert (float(end[1]), float(end[2])) == pytest.approx(exp_end)
        assert _find_child(stroke, "width") == ["width", "0.1"]
        assert _find_child(stroke, "type") == ["type", "solid"]
        assert _find_child(line, "uuid") is not None

    # Footprints use KiCad 10 property, uuid, attr, embedded_fonts, and string pad nets
    footprints = _find_children(ast, "footprint")
    assert len(footprints) == 3

    pad_nets: dict[tuple[str, str], str] = {}
    for fp in footprints:
        assert _find_child(fp, "uuid") is not None
        assert _find_child(fp, "embedded_fonts") == ["embedded_fonts", "no"]
        assert _find_child(fp, "attr") is not None

        props = _find_children(fp, "property")
        ref_prop = next(p for p in props if p[1] == "Reference")
        val_prop = next(p for p in props if p[1] == "Value")
        ref = ref_prop[2]
        assert _find_child(ref_prop, "layer") == ["layer", "F.SilkS"]
        assert _find_child(ref_prop, "uuid") is not None
        assert _find_child(val_prop, "layer") == ["layer", "F.Fab"]
        assert _find_child(val_prop, "uuid") is not None

        at_node = _find_child(fp, "at")
        assert at_node is not None
        placed = placement.placements[ref]
        assert (float(at_node[1]), float(at_node[2])) == pytest.approx(
            (placed.x_mm + ox, placed.y_mm + oy)
        )

        crtyd_lines = [
            line
            for line in _find_children(fp, "fp_line")
            if _find_child(line, "layer") == ["layer", "F.CrtYd"]
        ]
        assert len(crtyd_lines) == 4
        for cline in crtyd_lines:
            assert _find_child(cline, "stroke") is not None
            assert _find_child(cline, "uuid") is not None

        for pad in _find_children(fp, "pad"):
            assert _find_child(pad, "uuid") is not None
            net_node = _find_child(pad, "net")
            if net_node is not None:
                assert len(net_node) == 2
                pad_nets[(ref, pad[1])] = net_node[1]

    assert pad_nets == {
        ("J1", "1"): "VCC",
        ("R1", "1"): "VCC",
        ("R1", "2"): "N_LED",
        ("D1", "1"): "N_LED",
        ("D1", "2"): "GND",
        ("J1", "2"): "GND",
    }

    # project_ir.json remains completely untouched (one-way compilation)
    assert pm.ir_path.read_text(encoding="utf-8") == original_ir_text


def test_exporter_custom_origin_offset_does_not_mutate_solver(tmp_path: Path) -> None:
    ir = _make_demo_ir()
    placement = PlacementSolver().solve(ir)
    before = {ref: (p.x_mm, p.y_mm) for ref, p in placement.placements.items()}

    out = KiCadPcbExporter(origin_x_mm=120.0, origin_y_mm=90.0).export(
        ir, placement, tmp_path / "custom_offset.kicad_pcb"
    )
    ast = parse_sexpr(out.read_text(encoding="utf-8"))

    first_edge = _find_children(ast, "gr_line")[0]
    start = _find_child(first_edge, "start")
    end = _find_child(first_edge, "end")
    assert start is not None and end is not None
    assert (float(start[1]), float(start[2])) == pytest.approx((120.0, 90.0))
    assert (float(end[1]), float(end[2])) == pytest.approx((150.0, 90.0))

    for fp in _find_children(ast, "footprint"):
        ref = next(p[2] for p in _find_children(fp, "property") if p[1] == "Reference")
        at_node = _find_child(fp, "at")
        assert at_node is not None
        bx, by = before[ref]
        assert (float(at_node[1]), float(at_node[2])) == pytest.approx((bx + 120.0, by + 90.0))

    after = {ref: (p.x_mm, p.y_mm) for ref, p in placement.placements.items()}
    assert after == before


def test_exporter_supports_four_layer_board(tmp_path: Path) -> None:
    ir = _make_demo_ir(layers=4)
    placement = PlacementSolver().solve(ir)
    out = KiCadPcbExporter().export(ir, placement, tmp_path / "four_layer.kicad_pcb")
    text = out.read_text(encoding="utf-8")
    assert verify_parentheses_balanced(text) is True

    ast = parse_sexpr(text)
    layers_node = _find_child(ast, "layers")
    assert layers_node is not None
    layer_ids = {entry[1]: entry[0] for entry in layers_node[1:]}
    assert layer_ids["F.Cu"] == "0"
    assert layer_ids["B.Cu"] == "2"
    assert layer_ids["In1.Cu"] == "4"
    assert layer_ids["In2.Cu"] == "6"
    assert layer_ids["Edge.Cuts"] == "25"
    assert layer_ids["F.CrtYd"] == "31"


def test_silkscreen_outlines_and_polarity_pad_safe_for_all_catalog_parts(tmp_path: Path) -> None:
    from pcb_designer.exporter.kicad_pcb import (
        _point_to_box_distance,
        _segment_to_box_distance,
    )

    catalog = PartCatalog()
    parts = catalog.list_parts()
    assert len(parts) == 15
    exporter = KiCadPcbExporter(catalog=catalog)

    for idx, part in enumerate(parts):
        comp = catalog.instantiate_component(part.part_id, f"{part.ref_prefix}{idx + 1}")
        board_w = max(25.0, part.courtyard_mm.width + 6.0)
        board_h = max(25.0, part.courtyard_mm.height + 6.0)
        ir = ProjectIR(
            project_name=f"silk_{part.part_id}",
            board=BoardSpec(width_mm=board_w, height_mm=board_h),
            components=[comp],
        )
        placement = PlacementSolver(catalog=catalog).solve(ir)
        text = exporter.build_pcb_text(ir, placement)
        assert verify_parentheses_balanced(text) is True

        ast = parse_sexpr(text)
        fp = _find_children(ast, "footprint")[0]
        silk_lines = [
            node
            for node in _find_children(fp, "fp_line")
            if _find_child(node, "layer") == ["layer", "F.SilkS"]
        ]
        silk_circles = [
            node
            for node in _find_children(fp, "fp_circle")
            if _find_child(node, "layer") == ["layer", "F.SilkS"]
        ]
        assert silk_lines or silk_circles, f"No F.SilkS graphics emitted for {part.part_id}"

        half_w = part.courtyard_mm.width / 2.0
        half_h = part.courtyard_mm.height / 2.0
        pad_boxes = [
            (
                pad.x_mm - pad.width_mm / 2.0,
                pad.y_mm - pad.height_mm / 2.0,
                pad.x_mm + pad.width_mm / 2.0,
                pad.y_mm + pad.height_mm / 2.0,
            )
            for pad in part.pads
        ]

        # Every silkscreen line stays inside courtyard and keeps >= 0.10mm clearance from all pads
        for line in silk_lines:
            start = _find_child(line, "start")
            end = _find_child(line, "end")
            stroke = _find_child(line, "stroke")
            assert start is not None and end is not None and stroke is not None
            assert _find_child(line, "uuid") is not None
            w = float(_find_child(stroke, "width")[1])  # type: ignore[index]
            p1 = (float(start[1]), float(start[2]))
            p2 = (float(end[1]), float(end[2]))
            for px, py in (p1, p2):
                assert -half_w - 1e-4 <= px <= half_w + 1e-4, f"{part.part_id} silk X out of courtyard"
                assert -half_h - 1e-4 <= py <= half_h + 1e-4, f"{part.part_id} silk Y out of courtyard"
            for box in pad_boxes:
                edge_dist = _segment_to_box_distance(p1, p2, box) - w / 2.0
                assert edge_dist >= 0.10 - 1e-4, (
                    f"{part.part_id} F.SilkS line too close to pad ({edge_dist:.4f}mm)"
                )

        # Every silkscreen circle uses KiCad 10 canonical (fill yes) and clears all pads
        for circle in silk_circles:
            center = _find_child(circle, "center")
            end = _find_child(circle, "end")
            stroke = _find_child(circle, "stroke")
            assert center is not None and end is not None and stroke is not None
            assert _find_child(circle, "fill") == ["fill", "yes"]
            assert _find_child(circle, "uuid") is not None
            cx, cy = float(center[1]), float(center[2])
            ex, ey = float(end[1]), float(end[2])
            radius = ((ex - cx) ** 2 + (ey - cy) ** 2) ** 0.5
            w = float(_find_child(stroke, "width")[1])  # type: ignore[index]
            outer_r = radius + w / 2.0
            assert -half_w - 1e-4 <= cx - outer_r and cx + outer_r <= half_w + 1e-4
            assert -half_h - 1e-4 <= cy - outer_r and cy + outer_r <= half_h + 1e-4
            for box in pad_boxes:
                edge_dist = _point_to_box_distance(cx, cy, box) - outer_r
                assert edge_dist >= 0.10 - 1e-4, (
                    f"{part.part_id} F.SilkS pin-1 dot too close to pad ({edge_dist:.4f}mm)"
                )

        # Specific polarity / pin-1 marker checks
        if part.part_id in ("LED_0603", "LED_0402", "Diode_SOD323"):
            assert len(silk_lines) >= 3, f"{part.part_id} missing cathode bar"
            assert any(
                abs(float(_find_child(line, "start")[1]) - float(_find_child(line, "end")[1])) < 1e-6  # type: ignore[index]
                for line in silk_lines
            ), f"{part.part_id} missing vertical cathode polarity bar"
        elif part.part_id in ("SOT23_3_MOSFET", "SOT23_5_LDO", "XIAO_Module", "JST_PH_1x02", "Tactile_Switch_SMD"):
            assert len(silk_circles) == 1, f"{part.part_id} expected filled pin-1 fp_circle"
        elif part.part_id in ("Header_1x02", "Header_1x04", "Header_1x06"):
            # Compact header gets diagonal corner chamfer near pin 1
            assert any(
                abs(float(_find_child(line, "start")[1]) - float(_find_child(line, "end")[1])) > 0.1  # type: ignore[index]
                and abs(float(_find_child(line, "start")[2]) - float(_find_child(line, "end")[2])) > 0.1  # type: ignore[index]
                for line in silk_lines
            ), f"{part.part_id} missing pin-1 corner chamfer"
        elif part.part_id in ("R_0603", "C_0603", "R_0402", "C_0402"):
            assert len(silk_lines) == 2, f"{part.part_id} expected 2 horizontal silkscreen lines"

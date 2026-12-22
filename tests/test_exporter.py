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

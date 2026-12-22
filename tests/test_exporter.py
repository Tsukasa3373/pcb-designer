"""Unit tests for the deterministic KiCad .kicad_pcb exporter and kiutils parsing."""

from __future__ import annotations

from pathlib import Path

from kiutils.board import Board

from pcb_designer.catalog import PartCatalog
from pcb_designer.exporter import KiCadPcbExporter, verify_parentheses_balanced
from pcb_designer.ir import (
    BoardSpec,
    Net,
    NetConnection,
    PlaceRelativeConstraint,
    ProjectIR,
)
from pcb_designer.solver import PlacementSolver
from pcb_designer.state import ProjectManager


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
    exporter = KiCadPcbExporter()

    out1 = exporter.export(ir, placement, tmp_path / "out1.kicad_pcb")
    out2 = exporter.export(ir, placement, tmp_path / "out2.kicad_pcb")

    text1 = out1.read_text(encoding="utf-8")
    text2 = out2.read_text(encoding="utf-8")
    assert text1 == text2
    assert verify_parentheses_balanced(text1) is True

    # Required KiCad tokens
    assert '(net 0 "")' in text1
    assert '(net 1 "VCC")' in text1
    assert '(net 2 "N_LED")' in text1
    assert '(net 3 "GND")' in text1
    assert '"Edge.Cuts"' in text1
    assert '"F.SilkS"' in text1
    assert '"F.CrtYd"' in text1
    for ref in ("J1", "R1", "D1"):
        assert f'(fp_text reference "{ref}"' in text1

    # Third-party kiutils parser validation
    board = Board.from_file(str(out1))
    assert len(board.footprints) == 3
    assert {net.name for net in board.nets} == {"", "VCC", "N_LED", "GND"}

    edge_lines = [
        item for item in board.graphicItems if getattr(item, "layer", None) == "Edge.Cuts"
    ]
    assert len(edge_lines) == 4

    pad_nets: dict[tuple[str, str], str] = {}
    for fp in board.footprints:
        ref = next(
            item.text for item in fp.graphicItems if getattr(item, "type", None) == "reference"
        )
        for pad in fp.pads:
            if pad.net is not None:
                pad_nets[(ref, pad.number)] = pad.net.name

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


def test_exporter_supports_four_layer_board(tmp_path: Path) -> None:
    ir = _make_demo_ir(layers=4)
    placement = PlacementSolver().solve(ir)
    out = KiCadPcbExporter().export(ir, placement, tmp_path / "four_layer.kicad_pcb")
    text = out.read_text(encoding="utf-8")
    assert verify_parentheses_balanced(text) is True
    assert '"In1.Cu"' in text
    assert '"In2.Cu"' in text

    board = Board.from_file(str(out))
    layer_names = {layer.name for layer in board.layers}
    assert {"F.Cu", "In1.Cu", "In2.Cu", "B.Cu", "Edge.Cuts"}.issubset(layer_names)

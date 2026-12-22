"""Unit, mock-Freerouting, kiutils-parse, and conditional real tests for Phase 5 router."""

from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest
from kiutils.board import Board
from kiutils.items.brditems import Segment, Via

from pcb_designer.exporter import (
    KiCadPcbExporter,
    parse_sexpr,
    verify_parentheses_balanced,
)
from pcb_designer.router import (
    FreeroutingRunner,
    SpecctraDsnExporter,
    SpecctraSesImporter,
)
from pcb_designer.service import PCBDesignService
from pcb_designer.solver import PlacementSolver
from pcb_designer.verifier import KiCadCliRunner

_SAMPLE_SES = """(session "router_demo.ses"
  (base_design "router_demo.dsn")
  (placement
    (resolution um 10)
    (component "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical"
      (place J1 100000 -100000 front 0)
    )
  )
  (was_is
  )
  (routes
    (resolution um 10)
    (parser
      (string_quote ")
      (space_in_quoted_tokens on)
      (host_cad "pcb_designer")
      (host_version "0.5.0")
    )
    (library_out
      (padstack "Via_600_300_um"
        (shape (circle F.Cu 6000))
        (shape (circle B.Cu 6000))
      )
    )
    (network_out
      (net VCC
        (wire
          (path F.Cu 4500 100000 -100000 140000 -100000 140000 -120000)
        )
        (via "Via_600_300_um" 140000 -120000)
        (wire
          (path B.Cu 2500 140000 -120000 180000 -120000)
        )
      )
      (net N_LED
        (wire
          (path F.Cu 2500 150000 -100000 175000 -100000)
        )
      )
    )
  )
)
"""


def _write_fake_freerouting(target_path: Path, *, mode: str = "ok") -> Path:
    script = f"""#!{sys.executable}
import sys, time
from pathlib import Path

args = sys.argv[1:]
mode = {mode!r}
if mode == "fail":
    sys.stderr.write(("ERROR: freerouting routing failure\\n") * 50)
    sys.exit(3)
if mode == "sleep":
    time.sleep(2.0)
    sys.exit(0)

if "-de" in args and "-do" in args:
    dsn_path = Path(args[args.index("-de") + 1])
    ses_path = Path(args[args.index("-do") + 1])
    if not dsn_path.is_file():
        sys.stderr.write("missing input dsn\\n")
        sys.exit(2)
    ses_path.parent.mkdir(parents=True, exist_ok=True)
    ses_path.write_text({_SAMPLE_SES!r}, encoding="utf-8")
    sys.exit(0)

sys.stderr.write(f"unexpected args: {{args}}\\n")
sys.exit(1)
"""
    target_path.write_text(script, encoding="utf-8")
    target_path.chmod(target_path.stat().st_mode | stat.S_IXUSR)
    return target_path


def _build_demo_service(tmp_path: Path) -> PCBDesignService:
    svc = PCBDesignService(tmp_path)
    assert svc.create_project("router_demo", 30.0, 20.0)["ok"] is True
    assert svc.add_component("Header_1x02", "J1", "5V_IN")["ok"] is True
    assert svc.add_component("R_0603", "R1", "330")["ok"] is True
    assert svc.add_component("LED_0603", "D1", "RED")["ok"] is True
    assert svc.connect_net(
        "VCC", [{"ref": "J1", "pin": "1"}, {"ref": "R1", "pin": "1"}]
    )["ok"] is True
    assert svc.connect_net(
        "N_LED", [{"ref": "R1", "pin": "2"}, {"ref": "D1", "pin": "1"}]
    )["ok"] is True
    assert svc.connect_net(
        "GND", [{"ref": "D1", "pin": "2"}, {"ref": "J1", "pin": "2"}]
    )["ok"] is True
    assert svc.add_constraint(
        {"type": "trace_width", "net": "VCC", "width_mm": 0.45, "clearance_mm": 0.25}
    )["ok"] is True
    return svc


def test_dsn_exporter_reflects_boundary_nets_pads_and_trace_width(tmp_path: Path) -> None:
    svc = _build_demo_service(tmp_path)
    ir = svc.project_manager.load()
    placement = PlacementSolver().solve(ir)
    exporter = SpecctraDsnExporter()

    dsn1 = exporter.build_dsn_text(ir, placement)
    dsn2 = exporter.build_dsn_text(ir, placement)
    assert dsn1 == dsn2
    assert verify_parentheses_balanced(dsn1) is True

    # Specctra Y-inverted boundary (30mm x -20mm in um)
    assert "(path pcb 0 0 0 30000 0 30000 -20000 0 -20000 0 0)" in dsn1
    assert '(net "VCC"' in dsn1
    assert "(pins J1-1 R1-1)" in dsn1
    assert '(net "N_LED"' in dsn1
    assert '(net "GND"' in dsn1

    # TraceWidthConstraint reflected as dedicated NetClass_VCC rule (450 um / 250 um)
    assert '(class "NetClass_VCC" "VCC"' in dsn1
    assert "(width 450)" in dsn1
    assert "(clearance 250)" in dsn1
    assert '(class "Default" "N_LED" "GND"' in dsn1

    # Parseable via parse_sexpr
    ast = parse_sexpr(dsn1)
    assert ast[0] == "pcb"


def test_ses_importer_merges_segments_and_vias_parseable_by_kiutils(tmp_path: Path) -> None:
    svc = _build_demo_service(tmp_path)
    ir = svc.project_manager.load()
    placement = PlacementSolver().solve(ir)

    unrouted_pcb = KiCadPcbExporter().export(ir, placement, tmp_path / "board.kicad_pcb")
    ses_file = tmp_path / "board.ses"
    ses_file.write_text(_SAMPLE_SES, encoding="utf-8")

    importer = SpecctraSesImporter()
    summary1 = importer.merge_into_pcb(
        unrouted_pcb, ses_file, tmp_path / "routed.kicad_pcb", project_name="router_demo"
    )
    assert summary1.segment_count == 4  # 2 from VCC F.Cu polyline + 1 VCC B.Cu + 1 N_LED F.Cu
    assert summary1.via_count == 1
    assert summary1.routed_nets == ["N_LED", "VCC"]

    routed_text = (tmp_path / "routed.kicad_pcb").read_text(encoding="utf-8")
    assert verify_parentheses_balanced(routed_text) is True

    # Re-merging onto already-routed PCB is idempotent (strips prior segments/vias)
    summary2 = importer.merge_into_pcb(
        tmp_path / "routed.kicad_pcb",
        ses_file,
        tmp_path / "routed_twice.kicad_pcb",
        project_name="router_demo",
    )
    assert summary2.segment_count == 4
    assert summary2.via_count == 1
    assert (tmp_path / "routed_twice.kicad_pcb").read_text(encoding="utf-8") == routed_text

    # Third-party kiutils parser check
    board = Board.from_file(str(tmp_path / "routed.kicad_pcb"))
    segments = [item for item in board.traceItems if isinstance(item, Segment)]
    vias = [item for item in board.traceItems if isinstance(item, Via)]
    assert len(segments) == 4
    assert len(vias) == 1

    # Confirm Y-axis inverted back to KiCad (+Y down) and VCC net_id == 1
    vcc_seg = segments[0]
    assert vcc_seg.layer == "F.Cu"
    assert vcc_seg.width == pytest.approx(0.45)
    assert (vcc_seg.start.X, vcc_seg.start.Y) == pytest.approx((10.0, 10.0))
    assert (vcc_seg.end.X, vcc_seg.end.Y) == pytest.approx((14.0, 10.0))
    assert vcc_seg.net == 1

    vcc_via = vias[0]
    assert (vcc_via.position.X, vcc_via.position.Y) == pytest.approx((14.0, 12.0))
    assert vcc_via.size == pytest.approx(0.6)
    assert vcc_via.drill == pytest.approx(0.3)
    assert vcc_via.net == 1


def test_autoroute_pcb_with_mock_freerouting_and_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj_dir = tmp_path / "proj"
    svc = _build_demo_service(proj_dir)

    # Missing freerouting -> structured FREEROUTING_NOT_FOUND
    monkeypatch.delenv("FREEROUTING_JAR", raising=False)
    monkeypatch.setenv("FREEROUTING_CMD", str(tmp_path / "missing_freerouting"))
    missing = svc.autoroute_pcb(auto_export=True)
    assert missing["ok"] is False
    assert missing["errors"][0]["code"] == "FREEROUTING_NOT_FOUND"

    # Successful mock freerouting run
    fake_fr = _write_fake_freerouting(tmp_path / "fake_fr.py", mode="ok")
    monkeypatch.setenv("FREEROUTING_CMD", str(fake_fr))
    ok_res = svc.autoroute_pcb(auto_export=True)
    assert ok_res["ok"] is True
    assert ok_res["data"]["segment_count"] == 4
    assert ok_res["data"]["via_count"] == 1
    assert ok_res["data"]["routed_nets"] == ["N_LED", "VCC"]
    assert Path(ok_res["data"]["dsn_path"]).is_file()
    assert Path(ok_res["data"]["ses_path"]).is_file()
    routed_pcb = Path(ok_res["data"]["output_path"])
    assert routed_pcb.is_file()
    board = Board.from_file(str(routed_pcb))
    assert len(board.traceItems) == 5

    # Failure with multi-line stderr -> concise single-line error
    fail_fr = _write_fake_freerouting(tmp_path / "fail_fr.py", mode="fail")
    monkeypatch.setenv("FREEROUTING_CMD", str(fail_fr))
    failed = svc.autoroute_pcb(auto_export=False)
    assert failed["ok"] is False
    assert failed["errors"][0]["code"] == "FREEROUTING_FAILED"
    assert "\n" not in failed["errors"][0]["msg"]
    assert len(failed["errors"][0]["msg"]) < 300

    # Timeout
    sleep_fr = _write_fake_freerouting(tmp_path / "sleep_fr.py", mode="sleep")
    timeout_svc = PCBDesignService(
        proj_dir,
        freerouting_runner=FreeroutingRunner(freerouting_cmd=sleep_fr, timeout_sec=0.1),
    )
    timed_out = timeout_svc.autoroute_pcb(auto_export=False)
    assert timed_out["ok"] is False
    assert timed_out["errors"][0]["code"] == "FREEROUTING_TIMEOUT"


@pytest.mark.skipif(
    not FreeroutingRunner().is_available(),
    reason="Freerouting is not installed in this environment",
)
def test_real_freerouting_autoroute_integration(tmp_path: Path) -> None:
    svc = _build_demo_service(tmp_path)
    res = svc.autoroute_pcb(auto_export=True)
    assert res["ok"] is True
    routed_path = Path(res["data"]["output_path"])
    assert routed_path.is_file()
    board = Board.from_file(str(routed_path))
    assert len(board.traceItems) > 0
    if KiCadCliRunner().is_available():
        drc = svc.run_drc(pcb_path=routed_path, auto_export=False)
        assert drc["ok"] is True

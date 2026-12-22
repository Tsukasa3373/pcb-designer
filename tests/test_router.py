"""Unit, mock-Freerouting, parse_sexpr, and conditional real tests for Phase 5 router."""

from __future__ import annotations

import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from pcb_designer.exporter import (
    DEFAULT_ORIGIN_X_MM,
    DEFAULT_ORIGIN_Y_MM,
    KiCadPcbExporter,
    parse_sexpr,
    verify_parentheses_balanced,
)
from pcb_designer.router import (
    FreeroutingRunner,
    RouterError,
    SpecctraDsnExporter,
    SpecctraSesImporter,
)
from pcb_designer.service import PCBDesignService
from pcb_designer.solver import PlacementSolver
from pcb_designer.verifier import KiCadCliRunner

# Coordinates in (resolution um 10) already shifted by (100, 80) mm -> e.g. (110, 90) mm
_SAMPLE_SES = """(session "router_demo.ses"
  (base_design "router_demo.dsn")
  (placement
    (resolution um 10)
    (component "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical"
      (place J1 1100000 -900000 front 0)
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
          (path F.Cu 4500 1100000 -900000 1140000 -900000 1140000 -920000)
        )
        (via "Via_600_300_um" 1140000 -920000)
        (wire
          (path B.Cu 2500 1140000 -920000 1180000 -920000)
        )
      )
      (net N_LED
        (wire
          (path F.Cu 2500 1150000 -900000 1175000 -900000)
        )
      )
    )
  )
)
"""

# Board-local (0, 0) coordinates -> shifted by (100, 80) when dsn_includes_origin=False
_LOCAL_SAMPLE_SES = """(session "router_demo.ses"
  (base_design "router_demo.dsn")
  (routes
    (resolution um 10)
    (network_out
      (net VCC
        (wire
          (path F.Cu 4500 100000 -100000 140000 -100000)
        )
      )
    )
  )
)
"""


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

    # Specctra Y-inverted boundary shifted by (100, 80) mm in um
    assert "(path pcb 0 100000 -80000 130000 -80000 130000 -100000 100000 -100000 100000 -80000)" in dsn1
    assert '(net "VCC"' in dsn1
    assert "(pins J1-1 R1-1)" in dsn1
    assert '(net "N_LED"' in dsn1
    assert '(net "GND"' in dsn1

    # TraceWidthConstraint reflected as dedicated NetClass_VCC rule (450 um / 250 um)
    assert '(class "NetClass_VCC" "VCC"' in dsn1
    assert "(width 450)" in dsn1
    assert "(clearance 250)" in dsn1
    assert '(class "Default" "N_LED" "GND"' in dsn1

    # Parseable via parse_sexpr and component placements match (placed + origin)
    ast = parse_sexpr(dsn1)
    assert ast[0] == "pcb"
    placement_node = _find_child(ast, "placement")
    assert placement_node is not None
    dsn_places: dict[str, tuple[float, float]] = {}
    for comp_group in _find_children(placement_node, "component"):
        for place in _find_children(comp_group, "place"):
            dsn_places[place[1]] = (float(place[2]), float(place[3]))
    for ref, placed in placement.placements.items():
        assert dsn_places[ref] == pytest.approx(
            (
                (placed.x_mm + DEFAULT_ORIGIN_X_MM) * 1000.0,
                -(placed.y_mm + DEFAULT_ORIGIN_Y_MM) * 1000.0,
            )
        )


def test_ses_importer_merges_segments_and_vias_kicad10(tmp_path: Path) -> None:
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
    assert "(tstamp " not in routed_text

    # Re-merging onto already-routed PCB is idempotent (strips prior segments/vias/embedded_fonts)
    summary2 = importer.merge_into_pcb(
        tmp_path / "routed.kicad_pcb",
        ses_file,
        tmp_path / "routed_twice.kicad_pcb",
        project_name="router_demo",
    )
    assert summary2.segment_count == 4
    assert summary2.via_count == 1
    assert (tmp_path / "routed_twice.kicad_pcb").read_text(encoding="utf-8") == routed_text

    # KiCad 10 S-expression AST check
    ast = parse_sexpr(routed_text)
    assert ast[-1] == ["embedded_fonts", "no"]
    segments = _find_children(ast, "segment")
    vias = _find_children(ast, "via")
    assert len(segments) == 4
    assert len(vias) == 1

    # Confirm Y-axis inverted back to KiCad (+Y down) and string net "VCC" + uuid
    vcc_seg = segments[0]
    assert _find_child(vcc_seg, "layer") == ["layer", "F.Cu"]
    assert _find_child(vcc_seg, "width") == ["width", "0.45"]
    start = _find_child(vcc_seg, "start")
    end = _find_child(vcc_seg, "end")
    assert start is not None and end is not None
    assert (float(start[1]), float(start[2])) == pytest.approx((110.0, 90.0))
    assert (float(end[1]), float(end[2])) == pytest.approx((114.0, 90.0))
    assert _find_child(vcc_seg, "net") == ["net", "VCC"]
    assert _find_child(vcc_seg, "uuid") is not None

    vcc_via = vias[0]
    at_node = _find_child(vcc_via, "at")
    assert at_node is not None
    assert (float(at_node[1]), float(at_node[2])) == pytest.approx((114.0, 92.0))
    assert _find_child(vcc_via, "size") == ["size", "0.6"]
    assert _find_child(vcc_via, "drill") == ["drill", "0.3"]
    assert _find_child(vcc_via, "net") == ["net", "VCC"]
    assert _find_child(vcc_via, "uuid") is not None

    # Local-origin SES shifted when dsn_includes_origin=False
    local_ses = tmp_path / "local.ses"
    local_ses.write_text(_LOCAL_SAMPLE_SES, encoding="utf-8")
    local_importer = SpecctraSesImporter(dsn_includes_origin=False)
    local_importer.merge_into_pcb(
        unrouted_pcb, local_ses, tmp_path / "routed_local.kicad_pcb", project_name="router_demo"
    )
    local_ast = parse_sexpr((tmp_path / "routed_local.kicad_pcb").read_text(encoding="utf-8"))
    local_seg = _find_children(local_ast, "segment")[0]
    ls = _find_child(local_seg, "start")
    le = _find_child(local_seg, "end")
    assert ls is not None and le is not None
    assert (float(ls[1]), float(ls[2])) == pytest.approx((110.0, 90.0))
    assert (float(le[1]), float(le[2])) == pytest.approx((114.0, 90.0))

    # Unknown net in SES raises RouterError(UNKNOWN_SES_NET)
    bad_ses = tmp_path / "bad.ses"
    bad_ses.write_text(
        _LOCAL_SAMPLE_SES.replace("(net VCC", "(net UNKNOWN_NET"),
        encoding="utf-8",
    )
    with pytest.raises(RouterError) as exc_info:
        importer.merge_into_pcb(
            unrouted_pcb, bad_ses, tmp_path / "bad_out.kicad_pcb", project_name="router_demo"
        )
    assert exc_info.value.code == "UNKNOWN_SES_NET"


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
    ast = parse_sexpr(routed_pcb.read_text(encoding="utf-8"))
    assert len(_find_children(ast, "segment")) == 4
    assert len(_find_children(ast, "via")) == 1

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
    ast = parse_sexpr(routed_path.read_text(encoding="utf-8"))
    assert len(_find_children(ast, "segment")) + len(_find_children(ast, "via")) > 0
    if KiCadCliRunner().is_available():
        drc = svc.run_drc(pcb_path=routed_path, auto_export=False)
        assert drc["ok"] is True


@pytest.mark.parametrize("rotation_deg", [0.0, 90.0, 180.0, 270.0])
def test_dsn_rotated_footprint_pad_world_coords_match_kicad(rotation_deg: float) -> None:
    import math

    from pcb_designer.catalog import PartCatalog
    from pcb_designer.ir import BoardSpec, ProjectIR
    from pcb_designer.solver.placement_solver import PlacedComponent, PlacementResult

    catalog = PartCatalog()
    part = catalog.get_part("SOT23_5_LDO")
    comp = catalog.instantiate_component("SOT23_5_LDO", "U1")
    ir = ProjectIR(
        project_name="rot_test",
        board=BoardSpec(width_mm=30.0, height_mm=20.0),
        components=[comp],
    )
    placement = PlacementResult(
        board_margin_mm=0.5,
        component_clearance_mm=0.25,
        placements={
            "U1": PlacedComponent(
                ref="U1",
                x_mm=12.0,
                y_mm=8.5,
                rotation_deg=rotation_deg,
                layer="F.Cu",
                courtyard_width_mm=part.courtyard_mm.width,
                courtyard_height_mm=part.courtyard_mm.height,
            )
        },
    )

    pcb_ast = parse_sexpr(KiCadPcbExporter(catalog=catalog).build_pcb_text(ir, placement))
    dsn_ast = parse_sexpr(SpecctraDsnExporter(catalog=catalog).build_dsn_text(ir, placement))

    # Extract KiCad world pad coordinates
    fp_node = _find_children(pcb_ast, "footprint")[0]
    fp_at = _find_child(fp_node, "at")
    assert fp_at is not None
    fx, fy = float(fp_at[1]), float(fp_at[2])
    theta_deg = float(fp_at[3]) if len(fp_at) >= 4 else 0.0
    theta_rad = math.radians(theta_deg)

    kicad_pad_world: dict[str, tuple[float, float]] = {}
    for pad in _find_children(fp_node, "pad"):
        pad_at = _find_child(pad, "at")
        assert pad_at is not None
        px, py = float(pad_at[1]), float(pad_at[2])
        kx = fx + px * math.cos(theta_rad) + py * math.sin(theta_rad)
        ky = fy - px * math.sin(theta_rad) + py * math.cos(theta_rad)
        kicad_pad_world[pad[1]] = (kx, ky)

    # Extract DSN place & library image pin coordinates and transform back to KiCad mm (+Y down)
    placement_node = _find_child(dsn_ast, "placement")
    library_node = _find_child(dsn_ast, "library")
    assert placement_node is not None and library_node is not None

    comp_group = _find_children(placement_node, "component")[0]
    image_name = comp_group[1]
    place_node = _find_children(comp_group, "place")[0]
    assert place_node[1] == "U1"
    dx, dy = float(place_node[2]), float(place_node[3])
    phi_deg = float(place_node[5])
    assert phi_deg == pytest.approx(rotation_deg % 360.0)
    phi_rad = math.radians(phi_deg)

    image_node = next(
        img for img in _find_children(library_node, "image") if img[1] == image_name
    )
    dsn_pad_world: dict[str, tuple[float, float]] = {}
    for pin in _find_children(image_node, "pin"):
        pin_num = pin[2]
        qx, qy = float(pin[3]), float(pin[4])
        dsn_x_mm = (dx + qx * math.cos(phi_rad) - qy * math.sin(phi_rad)) / 1000.0
        dsn_y_mm = -(dy + qx * math.sin(phi_rad) + qy * math.cos(phi_rad)) / 1000.0
        dsn_pad_world[pin_num] = (dsn_x_mm, dsn_y_mm)

    assert set(dsn_pad_world.keys()) == {"1", "2", "3", "4", "5"}
    for pin_num, expected_xy in kicad_pad_world.items():
        assert dsn_pad_world[pin_num] == pytest.approx(expected_xy, abs=1e-4)

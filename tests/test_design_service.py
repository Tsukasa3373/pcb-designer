"""Unit tests for PCBDesignService, lightweight checks, auto-load, and CLI."""

from __future__ import annotations

import json
from pathlib import Path

from pcb_designer.cli import main as cli_main
from pcb_designer.service import PCBDesignService
from pcb_designer.state import ProjectManager


def test_service_builds_led_circuit_with_lightweight_warnings(tmp_path: Path) -> None:
    svc = PCBDesignService(tmp_path)

    res = svc.create_project("led_board", width_mm=30.0, height_mm=20.0)
    assert res["ok"] is True
    assert res["summary"]["board"] == {"width_mm": 30.0, "height_mm": 20.0, "layers": 2}
    assert res["warnings"] == []

    # Add 3 components -> 6 unconnected pins reported in warnings
    assert svc.add_component("Header_1x02", "J1", "5V_IN")["ok"] is True
    assert svc.add_component("R_0603", "R1", "330")["ok"] is True
    res_d1 = svc.add_component("LED_0603", "D1", "RED")
    assert res_d1["ok"] is True
    assert res_d1["summary"]["component_count"] == 3
    assert res_d1["summary"]["unconnected_pin_count"] == 6
    assert any("6 unconnected pin(s)" in w for w in res_d1["warnings"])

    # Connect single pin first -> floating net warning
    res_float = svc.connect_net("VCC", [{"ref": "J1", "pin": "1"}])
    assert res_float["ok"] is True
    assert res_float["summary"]["single_pin_net_count"] == 1
    assert res_float["summary"]["single_pin_nets"] == ["VCC"]
    assert any("Floating net 'VCC'" in w for w in res_float["warnings"])

    # Append second pin to existing net -> floating warning cleared
    res_vcc = svc.connect_net("VCC", [{"ref": "R1", "pin": "1"}])
    assert res_vcc["ok"] is True
    assert res_vcc["data"]["created"] is False
    assert res_vcc["summary"]["single_pin_net_count"] == 0

    # Idempotent re-connect on same net
    res_idem = svc.connect_net("VCC", [{"ref": "R1", "pin": "1"}])
    assert res_idem["ok"] is True
    assert res_idem["data"]["added"] == []
    assert res_idem["data"]["skipped_existing"] == [{"ref": "R1", "pin": "1"}]

    # Finish wiring -> zero warnings
    assert svc.connect_net("N_LED", [{"ref": "R1", "pin": "2"}, {"ref": "D1", "pin": "1"}])["ok"] is True
    res_gnd = svc.connect_net("GND", [{"ref": "D1", "pin": "2"}, {"ref": "J1", "pin": "2"}])
    assert res_gnd["ok"] is True
    assert res_gnd["summary"]["unconnected_pin_count"] == 0
    assert res_gnd["summary"]["single_pin_net_count"] == 0
    assert res_gnd["warnings"] == []

    # Update board outline
    res_outline = svc.set_board_outline(width_mm=40.0, height_mm=25.0, layers=4)
    assert res_outline["ok"] is True
    assert res_outline["summary"]["board"] == {"width_mm": 40.0, "height_mm": 25.0, "layers": 4}


def test_service_auto_loads_existing_project_on_restart(tmp_path: Path) -> None:
    svc1 = PCBDesignService(tmp_path)
    assert svc1.create_project("persisted_board", 35.0, 22.0)["ok"] is True
    assert svc1.add_component("Header_1x02", "J1", "5V")["ok"] is True

    # Simulate server restart: new service instance without calling create_project
    svc2 = PCBDesignService(tmp_path)
    summary = svc2.get_project_summary()
    assert summary["ok"] is True
    assert summary["summary"]["project_name"] == "persisted_board"
    assert summary["summary"]["component_count"] == 1

    # Continue modifying seamlessly
    res_r1 = svc2.add_component("R_0603", "R1", "1k")
    assert res_r1["ok"] is True
    assert res_r1["summary"]["component_count"] == 2
    assert len(ProjectManager(tmp_path).load().components) == 2


def test_remove_component_safe_and_cascade(tmp_path: Path) -> None:
    svc = PCBDesignService(tmp_path)
    assert svc.create_project("rm_test", 30.0, 20.0)["ok"] is True
    assert svc.add_component("Header_1x02", "J1", "5V")["ok"] is True
    assert svc.add_component("R_0603", "R1", "330")["ok"] is True
    assert svc.connect_net("VCC", [{"ref": "J1", "pin": "1"}, {"ref": "R1", "pin": "1"}])["ok"] is True
    assert svc.add_constraint(
        {"type": "place_relative", "target_ref": "R1", "anchor_ref": "J1", "relation": "right_of", "distance_mm": 3.0}
    )["ok"] is True
    assert svc.add_constraint(
        {"type": "keep_out", "x_mm": 0.0, "y_mm": 0.0, "width_mm": 3.0, "height_mm": 3.0, "allowed_refs": ["J1", "R1"]}
    )["ok"] is True

    before = (tmp_path / "project_ir.json").read_text(encoding="utf-8")

    # Default cascade=False rejects removal without altering disk state
    res_refused = svc.remove_component("R1")
    assert res_refused["ok"] is False
    assert res_refused["errors"][0]["code"] == "COMPONENT_IN_USE"
    assert (tmp_path / "project_ir.json").read_text(encoding="utf-8") == before

    # Explicit cascade=True cleans net connection, drops place_relative, trims keep_out.allowed_refs
    res_cascade = svc.remove_component("R1", cascade=True)
    assert res_cascade["ok"] is True
    assert res_cascade["data"]["removed_connections"] == 1
    assert res_cascade["data"]["removed_constraints"] == 1
    assert res_cascade["summary"]["component_count"] == 1
    assert res_cascade["summary"]["constraint_count"] == 1

    ir = ProjectManager(tmp_path).load()
    assert [c.ref for c in ir.components] == ["J1"]
    assert ir.constraints[0].type == "keep_out"
    assert ir.constraints[0].allowed_refs == ["J1"]


def test_transactional_failure_preserves_state_and_short_rejected(tmp_path: Path) -> None:
    svc = PCBDesignService(tmp_path)
    # Missing project returns ok=False cleanly
    assert svc.get_project_summary()["ok"] is False
    assert svc.get_project_summary()["errors"][0]["code"] == "PROJECT_NOT_FOUND"

    assert svc.create_project("tx_test", 25.0, 25.0)["ok"] is True
    assert svc.add_component("R_0603", "R1", "1k")["ok"] is True
    assert svc.connect_net("VCC", [{"ref": "R1", "pin": "1"}])["ok"] is True

    snapshot_json = (tmp_path / "project_ir.json").read_text(encoding="utf-8")

    # Duplicate ref
    dup_res = svc.add_component("R_0603", "R1", "10k")
    assert dup_res["ok"] is False
    assert dup_res["errors"][0]["code"] == "VALIDATION_ERROR"

    # Unknown part_id
    unk_res = svc.add_component("NO_SUCH_PART", "U1")
    assert unk_res["ok"] is False
    assert unk_res["errors"][0]["code"] == "UNKNOWN_PART_ID"

    # Short pin across different net
    short_res = svc.connect_net("GND", [{"ref": "R1", "pin": "1"}])
    assert short_res["ok"] is False
    assert short_res["errors"][0]["code"] == "VALIDATION_ERROR"

    # Invalid constraint
    bad_con = svc.add_constraint({"type": "trace_width", "net": "MISSING", "width_mm": 0.3})
    assert bad_con["ok"] is False
    assert bad_con["errors"][0]["code"] == "VALIDATION_ERROR"

    # Disk state completely untouched
    assert (tmp_path / "project_ir.json").read_text(encoding="utf-8") == snapshot_json


def test_cli_smoke_test(tmp_path: Path, capsys) -> None:
    rc = cli_main(["--project-dir", str(tmp_path), "list-catalog-parts"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["data"]["count"] == 5

    assert cli_main(["--project-dir", str(tmp_path), "create-project", "cli_proj", "30", "20"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    assert cli_main(["--project-dir", str(tmp_path), "add-component", "LED_0603", "D1", "--value", "GREEN"]) == 0
    add_out = json.loads(capsys.readouterr().out)
    assert add_out["ok"] is True
    assert add_out["data"]["component"]["value"] == "GREEN"

    assert cli_main(["--project-dir", str(tmp_path), "add-component", "LED_0603", "D1"]) == 1
    err_out = json.loads(capsys.readouterr().out)
    assert err_out["ok"] is False

"""Unit, fake-CLI, and conditional real kicad-cli tests for Phase 4 verifier."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import pytest

from pcb_designer.service import PCBDesignService
from pcb_designer.verifier import (
    DEFAULT_PREVIEW_LAYERS,
    KiCadCliRunner,
    summarize_drc_report,
)


def _sample_drc_payload(*, include_errors: bool = True) -> dict:
    violations: list[dict] = []
    if include_errors:
        violations.extend(
            [
                {
                    "type": "clearance",
                    "severity": "error",
                    "description": "Clearance violation (netclass 'Default' clearance 0.2000 mm; actual 0.1200 mm)",
                    "items": [
                        {
                            "description": "Pad 1 [VCC] of R1 on F.Cu",
                            "pos": {"x": 12.5, "y": 8.0},
                        },
                        {
                            "description": "Pad 2 [GND] of C1 on F.Cu",
                            "pos": {"x": 13.0, "y": 8.0},
                        },
                    ],
                },
                {
                    "type": "courtyards_overlap",
                    "severity": "error",
                    "description": "Courtyards overlap",
                    "pos": {"x": 15.2, "y": 10.4},
                    "items": [
                        {"description": "Footprint R1"},
                        {"description": "Footprint D1"},
                    ],
                },
            ]
        )

    violations.append(
        {
            "type": "silk_overlap",
            "severity": "warning",
            "description": "Silkscreen overlap",
            "pos": {"x": 10.0, "y": 5.5},
            "items": [
                {"description": "Reference field of R1"},
            ],
        }
    )

    return {
        "$schema": "https://schemas.kicad.org/drc.v1.json",
        "coordinate_units": "mm",
        "kicad_version": "8.0.0",
        "violations": violations,
        "unconnected_items": [
            {
                "type": "unconnected_items",
                "severity": "error",
                "description": "Missing connection between items",
                "items": [
                    {
                        "description": "Pad 2 [N_LED] of R1 on F.Cu",
                        "pos": {"x": 16.0, "y": 10.0},
                    },
                    {
                        "description": "Pad 1 [N_LED] of D1 on F.Cu",
                        "pos": {"x": 20.0, "y": 10.0},
                    },
                ],
            }
        ],
    }


def _write_fake_kicad_cli(
    target_path: Path,
    *,
    mode: str = "ok",
    drc_payload: dict | None = None,
) -> Path:
    payload_json = json.dumps(drc_payload or _sample_drc_payload(include_errors=False))
    script = f"""#!{sys.executable}
import json, sys, time
from pathlib import Path

args = sys.argv[1:]
mode = {mode!r}
if mode == "fail":
    sys.stderr.write(("ERROR: kicad-cli failure line\\n") * 60)
    sys.exit(2)
if mode == "sleep":
    time.sleep(2.0)
    sys.exit(0)

if args[:2] == ["pcb", "drc"]:
    out_idx = args.index("--output") + 1
    out_path = Path(args[out_idx])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text({payload_json!r}, encoding="utf-8")
    sys.exit(0)

if args[:3] == ["pcb", "export", "svg"]:
    out_idx = args.index("--output") + 1
    layers_idx = args.index("--layers") + 1
    out_path = Path(args[out_idx])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        f'<svg xmlns="http://www.w3.org/2000/svg" data-layers="{{args[layers_idx]}}"></svg>\\n',
        encoding="utf-8",
    )
    sys.exit(0)

sys.stderr.write(f"unexpected args: {{args}}\\n")
sys.exit(1)
"""
    target_path.write_text(script, encoding="utf-8")
    target_path.chmod(target_path.stat().st_mode | stat.S_IXUSR)
    return target_path


def _create_led_project(svc: PCBDesignService) -> None:
    assert svc.create_project("verify_led", 30.0, 20.0)["ok"] is True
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


def test_summarize_drc_separates_violations_warnings_and_unconnected() -> None:
    summary = summarize_drc_report(
        _sample_drc_payload(include_errors=True),
        pcb_path="/tmp/demo.kicad_pcb",
    )
    assert summary.passed is False
    assert summary.kicad_version == "8.0.0"
    assert summary.counts.errors == 2
    assert summary.counts.warnings == 1
    assert summary.counts.unconnected_items == 1
    assert summary.truncated is False

    clearance = summary.violations[0]
    assert clearance.type == "clearance"
    assert clearance.severity == "error"
    assert (clearance.x_mm, clearance.y_mm) == (12.5, 8.0)
    assert clearance.targets[0].ref == "R1"
    assert clearance.targets[0].pad == "1"
    assert clearance.targets[0].net == "VCC"
    assert clearance.targets[1].ref == "C1"
    assert clearance.targets[1].pad == "2"
    assert clearance.targets[1].net == "GND"

    overlap = summary.violations[1]
    assert overlap.type == "courtyards_overlap"
    assert (overlap.x_mm, overlap.y_mm) == (15.2, 10.4)
    assert [t.ref for t in overlap.targets] == ["R1", "D1"]

    assert summary.violations[2].severity == "warning"

    unconn = summary.unconnected_items[0]
    assert unconn.net == "N_LED"
    assert [(ep.ref, ep.pad) for ep in unconn.endpoints] == [("R1", "2"), ("D1", "1")]

    # When physical/rule errors == 0, warnings and unconnected items do NOT fail passed
    clean_summary = summarize_drc_report(_sample_drc_payload(include_errors=False))
    assert clean_summary.passed is True
    assert clean_summary.counts.errors == 0
    assert clean_summary.counts.warnings == 1
    assert clean_summary.counts.unconnected_items == 1


def test_summarize_drc_truncates_large_violation_lists() -> None:
    raw = {
        "coordinate_units": "mm",
        "violations": [
            {
                "type": "clearance",
                "severity": "error",
                "description": f"Violation {idx}",
                "items": [{"description": "Footprint R1", "pos": {"x": idx, "y": 1.0}}],
            }
            for idx in range(25)
        ],
        "unconnected_items": [],
    }
    summary = summarize_drc_report(raw, max_items=10)
    assert summary.passed is False
    assert summary.truncated is True
    assert summary.counts.errors == 25
    assert len(summary.violations) == 10


def test_service_run_drc_and_preview_with_fake_kicad_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_cli = _write_fake_kicad_cli(
        tmp_path / "fake_kicad_cli.py",
        mode="ok",
        drc_payload=_sample_drc_payload(include_errors=False),
    )
    monkeypatch.setenv("KICAD_CLI_PATH", str(fake_cli))

    proj_dir = tmp_path / "proj"
    svc = PCBDesignService(proj_dir)
    _create_led_project(svc)

    # auto_export=True generates .kicad_pcb automatically before running DRC
    drc_res = svc.run_drc(auto_export=True)
    assert drc_res["ok"] is True
    assert (proj_dir / "verify_led.kicad_pcb").is_file()
    assert drc_res["data"]["passed"] is True
    assert drc_res["data"]["counts"] == {
        "errors": 0,
        "warnings": 1,
        "unconnected_items": 1,
    }
    assert drc_res["summary"]["component_count"] == 3

    # Custom comma-separated layers preview
    prev_res = svc.render_board_preview(layers="F.Cu,Edge.Cuts", auto_export=False)
    assert prev_res["ok"] is True
    svg_path = Path(prev_res["data"]["output_path"])
    assert svg_path.is_file()
    assert prev_res["data"]["file_size_bytes"] > 0
    assert prev_res["data"]["layers"] == ["F.Cu", "Edge.Cuts"]
    assert 'data-layers="F.Cu,Edge.Cuts"' in svg_path.read_text(encoding="utf-8")

    # Default layers preview
    default_prev = svc.render_board_preview(output_path="default.svg", auto_export=False)
    assert default_prev["ok"] is True
    assert default_prev["data"]["layers"] == list(DEFAULT_PREVIEW_LAYERS)


def test_kicad_cli_missing_failed_timeout_and_missing_pcb(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj_dir = tmp_path / "proj"
    svc = PCBDesignService(proj_dir)
    _create_led_project(svc)

    # auto_export=False with missing PCB file
    missing_pcb = svc.run_drc(auto_export=False)
    assert missing_pcb["ok"] is False
    assert missing_pcb["errors"][0]["code"] == "PCB_FILE_NOT_FOUND"

    # Missing kicad-cli binary
    monkeypatch.setenv("KICAD_CLI_PATH", str(tmp_path / "nonexistent_kicad_cli"))
    missing_cli = svc.run_drc(auto_export=True)
    assert missing_cli["ok"] is False
    assert missing_cli["errors"][0]["code"] == "KICAD_CLI_NOT_FOUND"

    # Failing kicad-cli with huge multi-line stderr -> concise single-line message
    fail_cli = _write_fake_kicad_cli(tmp_path / "fail_cli.py", mode="fail")
    monkeypatch.setenv("KICAD_CLI_PATH", str(fail_cli))
    failed = svc.run_drc(auto_export=False)
    assert failed["ok"] is False
    assert failed["errors"][0]["code"] == "KICAD_CLI_FAILED"
    err_msg = failed["errors"][0]["msg"]
    assert "\n" not in err_msg
    assert len(err_msg) < 300

    # Timeout
    sleep_cli = _write_fake_kicad_cli(tmp_path / "sleep_cli.py", mode="sleep")
    timeout_svc = PCBDesignService(
        proj_dir,
        cli_runner=KiCadCliRunner(cli_path=sleep_cli, timeout_sec=0.1),
    )
    timed_out = timeout_svc.run_drc(auto_export=False)
    assert timed_out["ok"] is False
    assert timed_out["errors"][0]["code"] == "KICAD_CLI_TIMEOUT"


@pytest.mark.skipif(
    not KiCadCliRunner().is_available(),
    reason="kicad-cli is not installed in this environment",
)
def test_real_kicad_cli_drc_and_preview_integration(tmp_path: Path) -> None:
    svc = PCBDesignService(tmp_path)
    _create_led_project(svc)

    drc_res = svc.run_drc(auto_export=True)
    assert drc_res["ok"] is True
    assert drc_res["data"]["passed"] is True
    assert drc_res["data"]["counts"]["errors"] == 0

    svg_res = svc.render_board_preview(auto_export=False)
    assert svg_res["ok"] is True
    svg_path = Path(svg_res["data"]["output_path"])
    assert svg_path.is_file()
    assert svg_res["data"]["file_size_bytes"] > 0
    assert "<svg" in svg_path.read_text(encoding="utf-8")

"""Unit, fake-kicad-cli, and conditional real tests for Phase 5 manufacturing outputs."""

from __future__ import annotations

import csv
import stat
import sys
import zipfile
from pathlib import Path

import pytest

from pcb_designer.service import PCBDesignService
from pcb_designer.verifier import KiCadCliRunner


def _write_fake_gerber_cli(target_path: Path) -> Path:
    script = f"""#!{sys.executable}
import sys
from pathlib import Path

args = sys.argv[1:]
if args[:3] == ["pcb", "export", "gerbers"]:
    out_dir = Path(args[args.index("--output") + 1])
    out_dir.mkdir(parents=True, exist_ok=True)
    layers = args[args.index("--layers") + 1].split(",")
    for layer in layers:
        safe = layer.replace(".", "_")
        (out_dir / f"board-{{safe}}.gbr").write_text(f"G04 {{layer}}*\\nM02*\\n", encoding="utf-8")
    sys.exit(0)

if args[:3] == ["pcb", "export", "drill"]:
    out_dir = Path(args[args.index("--output") + 1])
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "board.drl").write_text("M48\\nMETRIC\\nM30\\n", encoding="utf-8")
    sys.exit(0)

sys.stderr.write(f"unexpected args: {{args}}\\n")
sys.exit(1)
"""
    target_path.write_text(script, encoding="utf-8")
    target_path.chmod(target_path.stat().st_mode | stat.S_IXUSR)
    return target_path


def _build_bom_demo_service(tmp_path: Path) -> PCBDesignService:
    svc = PCBDesignService(tmp_path)
    assert svc.create_project("mfg_demo", 35.0, 25.0)["ok"] is True
    assert svc.add_component("Header_1x02", "J1", "5V_IN")["ok"] is True
    assert svc.add_component("R_0603", "R1", "330")["ok"] is True
    assert svc.add_component("R_0603", "R2", "330")["ok"] is True
    assert svc.add_component("R_0603", "R3", "10k")["ok"] is True
    assert svc.add_component("LED_0603", "D1", "RED")["ok"] is True
    return svc


def test_bom_and_cpl_csv_without_kicad_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Ensure kicad-cli is unavailable; include_gerbers=False must still succeed
    monkeypatch.setenv("KICAD_CLI_PATH", str(tmp_path / "no_kicad_cli"))

    svc = _build_bom_demo_service(tmp_path / "proj")
    solved = svc.solve_placement()
    assert solved["ok"] is True
    placements = solved["data"]["placements"]

    res = svc.export_manufacturing_package(include_gerbers=False)
    assert res["ok"] is True
    data = res["data"]
    assert data["gerbers_zip"] is None
    assert data["bom"]["total_component_count"] == 5
    assert data["bom"]["line_item_count"] == 4  # R1+R2 grouped, R3 separate, J1, D1

    # Verify bom.csv grouping & exact columns
    bom_path = Path(data["bom"]["path"])
    with bom_path.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.reader(f))
    assert rows[0] == ["Comment", "Designator", "Footprint", "Quantity", "Part ID"]
    rows_by_ref = {row[1]: row for row in rows[1:]}
    assert rows_by_ref["R1,R2"] == [
        "330",
        "R1,R2",
        "Resistor_SMD:R_0603_1608Metric",
        "2",
        "R_0603",
    ]
    assert rows_by_ref["R3"] == [
        "10k",
        "R3",
        "Resistor_SMD:R_0603_1608Metric",
        "1",
        "R_0603",
    ]
    assert rows_by_ref["D1"][3] == "1"
    assert rows_by_ref["J1"][3] == "1"

    # Verify cpl.csv coordinates, layer, rotation
    cpl_path = Path(data["cpl"]["path"])
    with cpl_path.open("r", encoding="utf-8", newline="") as f:
        cpl_rows = list(csv.reader(f))
    assert cpl_rows[0] == ["Designator", "Mid X", "Mid Y", "Layer", "Rotation"]
    assert len(cpl_rows) == 6
    for row in cpl_rows[1:]:
        ref, mid_x, mid_y, layer, rot = row
        p = placements[ref]
        assert float(mid_x) == pytest.approx(p["x_mm"])
        assert float(mid_y) == pytest.approx(p["y_mm"])
        assert layer == "Top"
        assert float(rot) == pytest.approx(p["rotation_deg"])


def test_manufacturing_package_with_mock_kicad_cli_and_missing_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj_dir = tmp_path / "proj"
    svc = _build_bom_demo_service(proj_dir)

    # include_gerbers=True without kicad-cli -> KICAD_CLI_NOT_FOUND
    monkeypatch.setenv("KICAD_CLI_PATH", str(tmp_path / "missing_kicad_cli"))
    missing = svc.export_manufacturing_package(include_gerbers=True)
    assert missing["ok"] is False
    assert missing["errors"][0]["code"] == "KICAD_CLI_NOT_FOUND"

    # Working fake kicad-cli -> bom.csv + cpl.csv + mfg_demo_gerbers.zip
    fake_cli = _write_fake_gerber_cli(tmp_path / "fake_gerber_cli.py")
    monkeypatch.setenv("KICAD_CLI_PATH", str(fake_cli))

    res = svc.export_manufacturing_package(include_gerbers=True, auto_export=True)
    assert res["ok"] is True
    data = res["data"]
    assert Path(data["bom"]["path"]).is_file()
    assert Path(data["cpl"]["path"]).is_file()

    gz = data["gerbers_zip"]
    assert gz is not None
    zip_path = Path(gz["path"])
    assert zip_path.is_file()
    assert gz["file_size_bytes"] > 0

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = sorted(zf.namelist())
    assert names == sorted(gz["archived_files"])
    assert any(name.endswith(".gbr") for name in names)
    assert any(name.endswith(".drl") for name in names)
    assert any("Edge_Cuts" in name for name in names)


@pytest.mark.skipif(
    not KiCadCliRunner().is_available(),
    reason="kicad-cli is not installed in this environment",
)
def test_real_kicad_cli_manufacturing_package_integration(tmp_path: Path) -> None:
    svc = _build_bom_demo_service(tmp_path)
    res = svc.export_manufacturing_package(include_gerbers=True, auto_export=True)
    assert res["ok"] is True
    gz = res["data"]["gerbers_zip"]
    assert gz is not None
    assert Path(gz["path"]).is_file()
    assert gz["file_size_bytes"] > 0

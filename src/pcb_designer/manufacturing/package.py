"""Manufacturing package builder (BOM, CPL, and Gerber/Drill ZIP)."""

from __future__ import annotations

import os
import re
import tempfile
import zipfile
from pathlib import Path

from pcb_designer.ir.schema import ProjectIR, StrictModel
from pcb_designer.solver.placement_solver import PlacementResult
from pcb_designer.verifier.cli_runner import KiCadCliRunner, VerifierError

from .bom_cpl import BomArtifact, CplArtifact, generate_bom_csv, generate_cpl_csv


def _safe_slug(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")
    return slug or "board"


class GerberZipArtifact(StrictModel):
    """Metadata describing a packaged Gerber/Drill ZIP archive."""

    path: str
    file_size_bytes: int
    archived_files: list[str]


class ManufacturingManifest(StrictModel):
    """Manifest of all generated manufacturing output artifacts."""

    output_dir: str
    pcb_path: str | None = None
    bom: BomArtifact
    cpl: CplArtifact
    gerbers_zip: GerberZipArtifact | None = None


def _gerber_layers(layer_count: int) -> list[str]:
    layers = ["F.Cu"]
    if layer_count > 2:
        for idx in range(1, layer_count - 1):
            layers.append(f"In{idx}.Cu")
    if layer_count >= 2:
        layers.append("B.Cu")
    layers.extend(["F.Paste", "F.SilkS", "F.Mask"])
    if layer_count >= 2:
        layers.extend(["B.Paste", "B.SilkS", "B.Mask"])
    layers.append("Edge.Cuts")
    return layers


class ManufacturingPackager:
    """Export BOM, CPL, and optional Gerber/Drill ZIP manufacturing deliverables."""

    def __init__(self, cli_runner: KiCadCliRunner | None = None) -> None:
        self.cli_runner = cli_runner if cli_runner is not None else KiCadCliRunner()

    def export_package(
        self,
        ir: ProjectIR,
        placement: PlacementResult,
        output_dir: Path | str,
        pcb_path: Path | str | None = None,
        include_gerbers: bool = True,
    ) -> ManufacturingManifest:
        """Generate BOM CSV, CPL CSV, and optionally Gerber/Drill ZIP."""
        pcb_file: Path | None = Path(pcb_path) if pcb_path is not None else None
        if include_gerbers:
            if pcb_file is None or not pcb_file.is_file():
                raise VerifierError(
                    code="PCB_FILE_NOT_FOUND",
                    msg=f"PCB file '{pcb_file}' does not exist for Gerber export",
                    loc="pcb_path",
                )
            # Fail fast before writing partial BOM/CPL outputs when kicad-cli is missing
            self.cli_runner.resolve_cli_path()

        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        bom = generate_bom_csv(ir, out_dir / "bom.csv")
        cpl = generate_cpl_csv(ir, placement, out_dir / "cpl.csv")

        gerbers_zip: GerberZipArtifact | None = None
        if include_gerbers:
            assert pcb_file is not None
            gerbers_zip = self._export_gerbers_zip(ir, pcb_file, out_dir)

        return ManufacturingManifest(
            output_dir=str(out_dir),
            pcb_path=str(pcb_file) if pcb_file is not None else None,
            bom=bom,
            cpl=cpl,
            gerbers_zip=gerbers_zip,
        )

    def _export_gerbers_zip(
        self,
        ir: ProjectIR,
        pcb_file: Path,
        out_dir: Path,
    ) -> GerberZipArtifact:
        layers_csv = ",".join(_gerber_layers(ir.board.layers))
        zip_path = out_dir / f"{_safe_slug(ir.project_name)}_gerbers.zip"

        with tempfile.TemporaryDirectory(prefix="pcb_gerbers_") as staging:
            staging_dir = Path(staging)
            self.cli_runner.run(
                [
                    "pcb",
                    "export",
                    "gerbers",
                    "--layers",
                    layers_csv,
                    "--output",
                    f"{staging_dir}/",
                    str(pcb_file),
                ]
            )
            self.cli_runner.run(
                [
                    "pcb",
                    "export",
                    "drill",
                    "--format",
                    "excellon",
                    "--excellon-units",
                    "mm",
                    "--output",
                    f"{staging_dir}/",
                    str(pcb_file),
                ]
            )

            files = sorted(
                (p for p in staging_dir.iterdir() if p.is_file()),
                key=lambda p: p.name,
            )
            if not files:
                raise VerifierError(
                    code="GERBER_OUTPUT_MISSING",
                    msg="kicad-cli produced no Gerber/Drill output files",
                    loc="gerbers",
                )

            tmp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    dir=out_dir,
                    prefix=f".{zip_path.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as tmp_handle:
                    tmp_path = Path(tmp_handle.name)
                with zipfile.ZipFile(
                    tmp_path, mode="w", compression=zipfile.ZIP_DEFLATED
                ) as zf:
                    for item in files:
                        zf.write(item, arcname=item.name)
                os.replace(tmp_path, zip_path)
            except Exception:
                if tmp_path is not None and tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)
                raise

        return GerberZipArtifact(
            path=str(zip_path),
            file_size_bytes=zip_path.stat().st_size,
            archived_files=[p.name for p in files],
        )

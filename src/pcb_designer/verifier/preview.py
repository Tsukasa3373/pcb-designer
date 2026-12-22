"""Board SVG preview rendering via kicad-cli."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from pcb_designer.ir.schema import StrictModel

from .cli_runner import KiCadCliRunner, VerifierError

DEFAULT_PREVIEW_LAYERS: tuple[str, ...] = (
    "F.Cu",
    "B.Cu",
    "F.SilkS",
    "F.CrtYd",
    "Edge.Cuts",
)


class PreviewResult(StrictModel):
    """Metadata describing a rendered board SVG preview."""

    pcb_path: str
    output_path: str
    file_size_bytes: int
    layers: list[str]


def normalize_layers(layers: Sequence[str] | str | None) -> list[str]:
    """Normalize a layer specification (None, comma-separated string, or list)."""
    if layers is None:
        return list(DEFAULT_PREVIEW_LAYERS)

    tokens: list[str] = []
    if isinstance(layers, str):
        tokens = [part.strip() for part in layers.split(",") if part.strip()]
    else:
        for item in layers:
            tokens.extend(part.strip() for part in str(item).split(",") if part.strip())

    if not tokens:
        raise VerifierError(
            code="INVALID_LAYERS",
            msg="At least one layer must be provided for SVG preview",
            loc="layers",
        )
    return tokens


class BoardPreviewRenderer:
    """Render SVG board previews from .kicad_pcb files using kicad-cli."""

    def __init__(self, cli_runner: KiCadCliRunner | None = None) -> None:
        self.cli_runner = cli_runner if cli_runner is not None else KiCadCliRunner()

    def render_svg(
        self,
        pcb_path: Path | str,
        output_path: Path | str | None = None,
        layers: Sequence[str] | str | None = None,
    ) -> PreviewResult:
        """Render an SVG preview of pcb_path and verify the output file."""
        pcb_file = Path(pcb_path)
        if not pcb_file.is_file():
            raise VerifierError(
                code="PCB_FILE_NOT_FOUND",
                msg=f"PCB file '{pcb_file}' does not exist",
                loc="pcb_path",
            )

        resolved_layers = normalize_layers(layers)
        svg_file = (
            Path(output_path)
            if output_path is not None
            else pcb_file.with_name(f"{pcb_file.stem}_preview.svg")
        )
        svg_file.parent.mkdir(parents=True, exist_ok=True)

        self.cli_runner.run(
            [
                "pcb",
                "export",
                "svg",
                "--layers",
                ",".join(resolved_layers),
                "--page-size-mode",
                "2",
                "--exclude-drawing-sheet",
                "--output",
                str(svg_file),
                str(pcb_file),
            ]
        )

        if not svg_file.is_file():
            raise VerifierError(
                code="PREVIEW_OUTPUT_MISSING",
                msg=f"SVG preview file was not created or is empty: '{svg_file}'",
                loc="output_path",
            )
        size = svg_file.stat().st_size
        if size <= 0:
            raise VerifierError(
                code="PREVIEW_OUTPUT_MISSING",
                msg=f"SVG preview file was not created or is empty: '{svg_file}'",
                loc="output_path",
            )

        return PreviewResult(
            pcb_path=str(pcb_file),
            output_path=str(svg_file),
            file_size_bytes=size,
            layers=resolved_layers,
        )

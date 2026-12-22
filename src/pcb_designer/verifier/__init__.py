"""Verification loop exports (kicad-cli wrapper, DRC summarizer, SVG preview)."""

from .cli_runner import CliRunResult, KiCadCliRunner, VerifierError
from .drc import (
    DrcCounts,
    DrcSummary,
    DrcTargetRef,
    DrcUnconnectedSummary,
    DrcVerifier,
    DrcViolationSummary,
    summarize_drc_report,
)
from .preview import (
    DEFAULT_PREVIEW_LAYERS,
    BoardPreviewRenderer,
    PreviewResult,
    normalize_layers,
)

__all__ = [
    "BoardPreviewRenderer",
    "CliRunResult",
    "DEFAULT_PREVIEW_LAYERS",
    "DrcCounts",
    "DrcSummary",
    "DrcTargetRef",
    "DrcUnconnectedSummary",
    "DrcVerifier",
    "DrcViolationSummary",
    "KiCadCliRunner",
    "PreviewResult",
    "VerifierError",
    "normalize_layers",
    "summarize_drc_report",
]

"""KiCad DRC execution and lightweight LLM-friendly JSON report summarization."""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from pcb_designer.ir.schema import StrictModel

from .cli_runner import KiCadCliRunner, VerifierError

_PAD_ITEM_RE = re.compile(
    r"(?:[A-Z]+\s+)?Pad\s+([^\s\[]+)\s*(?:\[([^\]]*)\])?\s+of\s+([A-Za-z0-9_]+)"
)
_FP_ITEM_RE = re.compile(r"Footprint\s+([A-Za-z0-9_]+)")

_UNIT_SCALES: dict[str, float] = {
    "mm": 1.0,
    "in": 25.4,
    "mils": 0.0254,
}


class DrcTargetRef(StrictModel):
    """Extracted reference to a pad, footprint, or board item in a DRC entry."""

    description: str
    ref: str | None = None
    pad: str | None = None
    net: str | None = None
    x_mm: float | None = None
    y_mm: float | None = None


class DrcViolationSummary(StrictModel):
    """Concise summary of a physical or rule DRC violation."""

    type: str
    severity: Literal["error", "warning"]
    description: str
    x_mm: float | None = None
    y_mm: float | None = None
    targets: list[DrcTargetRef] = Field(default_factory=list)


class DrcUnconnectedSummary(StrictModel):
    """Concise summary of an unrouted connection reported by DRC."""

    description: str
    net: str | None = None
    endpoints: list[DrcTargetRef] = Field(default_factory=list)


class DrcCounts(StrictModel):
    """Full (pre-truncation) counts of DRC findings."""

    errors: int = 0
    warnings: int = 0
    unconnected_items: int = 0


class DrcSummary(StrictModel):
    """Lightweight DRC summary separating rule errors from unconnected items."""

    passed: bool
    pcb_path: str
    kicad_version: str | None = None
    counts: DrcCounts
    violations: list[DrcViolationSummary] = Field(default_factory=list)
    unconnected_items: list[DrcUnconnectedSummary] = Field(default_factory=list)
    truncated: bool = False


def _extract_pos_mm(
    raw_obj: dict[str, Any],
    unit_scale: float,
) -> tuple[float | None, float | None]:
    pos = raw_obj.get("pos")
    if isinstance(pos, dict) and "x" in pos and "y" in pos:
        try:
            return (
                round(float(pos["x"]) * unit_scale, 4),
                round(float(pos["y"]) * unit_scale, 4),
            )
        except (TypeError, ValueError):
            return None, None
    return None, None


def _parse_drc_item(raw_item: dict[str, Any], unit_scale: float) -> DrcTargetRef:
    desc = str(raw_item.get("description", "")).strip()
    ref: str | None = None
    pad: str | None = None
    net: str | None = None

    pad_match = _PAD_ITEM_RE.search(desc)
    if pad_match:
        pad = pad_match.group(1)
        raw_net = pad_match.group(2)
        if raw_net and raw_net != "<no net>":
            net = raw_net
        ref = pad_match.group(3)
    else:
        fp_match = _FP_ITEM_RE.search(desc)
        if fp_match:
            ref = fp_match.group(1)

    if raw_item.get("ref") is not None:
        ref = str(raw_item["ref"]).strip() or ref
    if raw_item.get("pad") is not None:
        pad = str(raw_item["pad"]).strip() or pad
    if raw_item.get("net") is not None:
        explicit_net = str(raw_item["net"]).strip()
        if explicit_net and explicit_net != "<no net>":
            net = explicit_net

    x_mm, y_mm = _extract_pos_mm(raw_item, unit_scale)
    return DrcTargetRef(
        description=desc,
        ref=ref,
        pad=pad,
        net=net,
        x_mm=x_mm,
        y_mm=y_mm,
    )


def summarize_drc_report(
    raw_report: dict[str, Any],
    pcb_path: str | Path = "",
    max_items: int = 20,
) -> DrcSummary:
    """Summarize raw KiCad DRC JSON into a compact, LLM-ready DrcSummary."""
    units = str(raw_report.get("coordinate_units", "mm")).strip().lower()
    unit_scale = _UNIT_SCALES.get(units, 1.0)
    kicad_version_raw = raw_report.get("kicad_version")
    kicad_version = str(kicad_version_raw) if kicad_version_raw is not None else None

    violations: list[DrcViolationSummary] = []
    unconnected: list[DrcUnconnectedSummary] = []

    raw_violations = raw_report.get("violations", [])
    if isinstance(raw_violations, list):
        for entry in raw_violations:
            if not isinstance(entry, dict):
                continue
            v_type = str(entry.get("type", "unknown")).strip()
            raw_items = entry.get("items", [])
            parsed_items = (
                [
                    _parse_drc_item(item, unit_scale)
                    for item in raw_items
                    if isinstance(item, dict)
                ]
                if isinstance(raw_items, list)
                else []
            )
            desc = str(entry.get("description", "")).strip()

            if v_type == "unconnected_items":
                net = next(
                    (item.net for item in parsed_items if item.net is not None),
                    None,
                )
                unconnected.append(
                    DrcUnconnectedSummary(
                        description=desc,
                        net=net,
                        endpoints=parsed_items,
                    )
                )
                continue

            raw_sev = str(entry.get("severity", "warning")).strip().lower()
            if raw_sev == "ignore":
                continue
            severity: Literal["error", "warning"] = (
                "error" if raw_sev == "error" else "warning"
            )

            x_mm, y_mm = _extract_pos_mm(entry, unit_scale)
            if x_mm is None:
                for item in parsed_items:
                    if item.x_mm is not None and item.y_mm is not None:
                        x_mm, y_mm = item.x_mm, item.y_mm
                        break

            violations.append(
                DrcViolationSummary(
                    type=v_type,
                    severity=severity,
                    description=desc,
                    x_mm=x_mm,
                    y_mm=y_mm,
                    targets=parsed_items,
                )
            )

    raw_unconnected = raw_report.get("unconnected_items", [])
    if isinstance(raw_unconnected, list):
        for entry in raw_unconnected:
            if not isinstance(entry, dict):
                continue
            raw_items = entry.get("items", [])
            endpoints = (
                [
                    _parse_drc_item(item, unit_scale)
                    for item in raw_items
                    if isinstance(item, dict)
                ]
                if isinstance(raw_items, list)
                else []
            )
            net = next((ep.net for ep in endpoints if ep.net is not None), None)
            unconnected.append(
                DrcUnconnectedSummary(
                    description=str(entry.get("description", "")).strip(),
                    net=net,
                    endpoints=endpoints,
                )
            )

    error_count = sum(1 for v in violations if v.severity == "error")
    warning_count = sum(1 for v in violations if v.severity == "warning")
    unconnected_count = len(unconnected)
    truncated = len(violations) > max_items or len(unconnected) > max_items

    return DrcSummary(
        passed=(error_count == 0),
        pcb_path=str(pcb_path),
        kicad_version=kicad_version,
        counts=DrcCounts(
            errors=error_count,
            warnings=warning_count,
            unconnected_items=unconnected_count,
        ),
        violations=violations[:max_items],
        unconnected_items=unconnected[:max_items],
        truncated=truncated,
    )


class DrcVerifier:
    """Run kicad-cli DRC and return a compact DrcSummary."""

    def __init__(
        self,
        cli_runner: KiCadCliRunner | None = None,
        max_items: int = 20,
    ) -> None:
        self.cli_runner = cli_runner if cli_runner is not None else KiCadCliRunner()
        self.max_items = max_items

    def _run_and_parse(self, pcb_file: Path, report_file: Path) -> DrcSummary:
        self.cli_runner.run(
            [
                "pcb",
                "drc",
                "--format",
                "json",
                "--units",
                "mm",
                "--severity-all",
                "--output",
                str(report_file),
                str(pcb_file),
            ]
        )
        try:
            raw_text = report_file.read_text(encoding="utf-8")
            raw_data = json.loads(raw_text)
        except (OSError, json.JSONDecodeError) as exc:
            raise VerifierError(
                code="DRC_REPORT_INVALID",
                msg=f"Failed to parse DRC JSON output: {exc}",
                loc="drc_report",
            ) from exc

        if not isinstance(raw_data, dict):
            raise VerifierError(
                code="DRC_REPORT_INVALID",
                msg="DRC JSON output root must be an object",
                loc="drc_report",
            )

        return summarize_drc_report(
            raw_data,
            pcb_path=str(pcb_file),
            max_items=self.max_items,
        )

    def run_drc(
        self,
        pcb_path: Path | str,
        report_output_path: Path | str | None = None,
    ) -> DrcSummary:
        """Execute DRC against pcb_path and summarize the resulting report."""
        pcb_file = Path(pcb_path)
        if not pcb_file.is_file():
            raise VerifierError(
                code="PCB_FILE_NOT_FOUND",
                msg=f"PCB file '{pcb_file}' does not exist",
                loc="pcb_path",
            )

        if report_output_path is not None:
            report_file = Path(report_output_path)
            report_file.parent.mkdir(parents=True, exist_ok=True)
            return self._run_and_parse(pcb_file, report_file)

        with tempfile.TemporaryDirectory(prefix="pcb_drc_") as tmp_dir:
            report_file = Path(tmp_dir) / "drc_report.json"
            return self._run_and_parse(pcb_file, report_file)

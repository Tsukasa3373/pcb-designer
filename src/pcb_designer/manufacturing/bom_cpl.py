"""Pure-Python BOM and CPL (pick-and-place) CSV generators."""

from __future__ import annotations

import csv
import io
import re
from collections import defaultdict
from pathlib import Path

from pcb_designer.exporter.sexpr import fmt_num
from pcb_designer.ir.schema import ProjectIR, StrictModel
from pcb_designer.solver.placement_solver import PlacementResult
from pcb_designer.state.project_manager import _atomic_write_text

_REF_SPLIT_RE = re.compile(r"^([A-Za-z_]+)(\d+)(.*)$")


class BomArtifact(StrictModel):
    """Metadata describing a generated bom.csv artifact."""

    path: str
    file_size_bytes: int
    line_item_count: int
    total_component_count: int


class CplArtifact(StrictModel):
    """Metadata describing a generated cpl.csv artifact."""

    path: str
    file_size_bytes: int
    component_count: int


def _natural_ref_key(ref: str) -> tuple[str, int, str]:
    match = _REF_SPLIT_RE.match(ref)
    if match:
        return (match.group(1), int(match.group(2)), match.group(3))
    return (ref, 0, "")


def generate_bom_csv(ir: ProjectIR, output_path: Path | str) -> BomArtifact:
    """Generate a grouped bill-of-materials CSV (no kicad-cli required)."""
    groups: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for comp in ir.components:
        key = (comp.part_id, comp.value, comp.footprint)
        groups[key].append(comp.ref)

    rows: list[tuple[tuple[str, int, str], list[str]]] = []
    for (part_id, value, footprint), refs in groups.items():
        sorted_refs = sorted(refs, key=_natural_ref_key)
        comment = value if value else part_id
        rows.append(
            (
                _natural_ref_key(sorted_refs[0]),
                [comment, ",".join(sorted_refs), footprint, str(len(sorted_refs)), part_id],
            )
        )
    rows.sort(key=lambda entry: entry[0])

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["Comment", "Designator", "Footprint", "Quantity", "Part ID"])
    for _, row in rows:
        writer.writerow(row)

    target = Path(output_path)
    content = buf.getvalue()
    _atomic_write_text(target, content)
    return BomArtifact(
        path=str(target),
        file_size_bytes=target.stat().st_size,
        line_item_count=len(rows),
        total_component_count=len(ir.components),
    )


def generate_cpl_csv(
    ir: ProjectIR,
    placement: PlacementResult,
    output_path: Path | str,
) -> CplArtifact:
    """Generate a pick-and-place CPL CSV in mm units (no kicad-cli required)."""
    sorted_refs = sorted([comp.ref for comp in ir.components], key=_natural_ref_key)

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])
    for ref in sorted_refs:
        if ref not in placement.placements:
            raise KeyError(f"Missing placement entry for component '{ref}'")
        placed = placement.placements[ref]
        layer_label = "Top" if placed.layer == "F.Cu" else "Bottom"
        writer.writerow(
            [
                ref,
                str(fmt_num(placed.x_mm)),
                str(fmt_num(placed.y_mm)),
                layer_label,
                str(fmt_num(placed.rotation_deg)),
            ]
        )

    target = Path(output_path)
    content = buf.getvalue()
    _atomic_write_text(target, content)
    return CplArtifact(
        path=str(target),
        file_size_bytes=target.stat().st_size,
        component_count=len(sorted_refs),
    )

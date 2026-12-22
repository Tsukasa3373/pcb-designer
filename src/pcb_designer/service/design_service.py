"""Transactional high-level API layer over ProjectIR and ProjectManager."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from pcb_designer.catalog.loader import (
    CUSTOM_PARTS_FILENAME,
    InvalidCatalogError,
    PartCatalog,
    UnknownPartIdError,
)
from pcb_designer.exporter.kicad_pcb import (
    DEFAULT_ORIGIN_X_MM,
    DEFAULT_ORIGIN_Y_MM,
    KiCadPcbExporter,
)
from pcb_designer.ir.schema import (
    BoardSpec,
    NetConnection,
    ProjectIR,
    format_validation_error,
)
from pcb_designer.manufacturing.package import ManufacturingPackager
from pcb_designer.router.dsn import SpecctraDsnExporter
from pcb_designer.router.freerouting import FreeroutingRunner, RouterError
from pcb_designer.router.ses import SpecctraSesImporter
from pcb_designer.solver.placement_solver import PlacementError, PlacementSolver
from pcb_designer.state.project_manager import (
    CheckpointNotFoundError,
    ProjectManager,
    ProjectNotLoadedError,
)
from pcb_designer.verifier.cli_runner import KiCadCliRunner, VerifierError
from pcb_designer.verifier.drc import DrcVerifier
from pcb_designer.verifier.preview import BoardPreviewRenderer

from .checks import analyze_ir
from .responses import ErrorDetail, IRSummary, ToolResponse


def _safe_slug(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")
    return slug or "board"


def _validation_errors(exc: ValidationError) -> list[ErrorDetail]:
    return [
        ErrorDetail(code="VALIDATION_ERROR", msg=item["msg"], loc=item["loc"])
        for item in format_validation_error(exc)
    ]


class PCBDesignService:
    """High-level transactional operations returning unified JSON-serializable dicts."""

    def __init__(
        self,
        project_dir: Path | str,
        catalog: PartCatalog | None = None,
        cli_runner: KiCadCliRunner | None = None,
        freerouting_runner: FreeroutingRunner | None = None,
        origin_x_mm: float = DEFAULT_ORIGIN_X_MM,
        origin_y_mm: float = DEFAULT_ORIGIN_Y_MM,
    ) -> None:
        self.project_manager = ProjectManager(project_dir)
        self.catalog = (
            catalog
            if catalog is not None
            else PartCatalog(
                custom_catalog_path=self.project_manager.project_dir
                / CUSTOM_PARTS_FILENAME,
                defer_custom_load=True,
            )
        )
        self.solver = PlacementSolver(catalog=self.catalog)
        self.exporter = KiCadPcbExporter(
            catalog=self.catalog,
            origin_x_mm=origin_x_mm,
            origin_y_mm=origin_y_mm,
        )
        self.cli_runner = cli_runner if cli_runner is not None else KiCadCliRunner()
        self.drc_verifier = DrcVerifier(cli_runner=self.cli_runner)
        self.preview_renderer = BoardPreviewRenderer(cli_runner=self.cli_runner)
        self.freerouting_runner = (
            freerouting_runner
            if freerouting_runner is not None
            else FreeroutingRunner()
        )
        self.dsn_exporter = SpecctraDsnExporter(
            catalog=self.catalog,
            origin_x_mm=origin_x_mm,
            origin_y_mm=origin_y_mm,
        )
        self.ses_importer = SpecctraSesImporter(
            origin_x_mm=origin_x_mm,
            origin_y_mm=origin_y_mm,
            dsn_includes_origin=True,
        )
        self.packager = ManufacturingPackager(cli_runner=self.cli_runner)

        # Automatically load an existing project_ir.json on initialization so restarts
        # can continue without calling create_project. Defer corrupt-file errors until
        # a tool call so construction never crashes.
        if self.project_manager.ir_path.exists():
            try:
                self.project_manager.load()
            except (ValidationError, ValueError, OSError):
                pass

    def _require_ir(self) -> ProjectIR:
        """Load the latest project_ir.json if present, or raise ProjectNotLoadedError."""
        if self.project_manager.ir_path.exists():
            return self.project_manager.load()
        return self.project_manager.ir

    def _safe_summary(self) -> IRSummary | None:
        try:
            ir = self._require_ir()
            summary, _ = analyze_ir(ir)
            return summary
        except (ProjectNotLoadedError, ValidationError, ValueError, OSError):
            return None

    def _ok_with_ir(
        self,
        ir: ProjectIR,
        data: dict[str, Any],
        extra_warnings: list[str] | None = None,
    ) -> dict[str, Any]:
        summary, warnings = analyze_ir(ir)
        if extra_warnings:
            warnings = [*extra_warnings, *warnings]
        return ToolResponse(
            ok=True,
            data=data,
            summary=summary,
            warnings=warnings,
            errors=[],
        ).model_dump()

    def _error(
        self,
        errors: list[ErrorDetail],
        *,
        include_summary: bool = True,
    ) -> dict[str, Any]:
        return ToolResponse(
            ok=False,
            data=None,
            summary=self._safe_summary() if include_summary else None,
            warnings=[],
            errors=errors,
        ).model_dump()

    def _handle_exception(self, exc: Exception) -> dict[str, Any]:
        if isinstance(exc, ValidationError):
            return self._error(_validation_errors(exc))
        if isinstance(exc, InvalidCatalogError):
            return self._error(
                [
                    ErrorDetail(
                        code="CUSTOM_CATALOG_INVALID",
                        msg=str(exc),
                        loc=CUSTOM_PARTS_FILENAME,
                    )
                ]
            )
        if isinstance(exc, UnknownPartIdError):
            return self._error([ErrorDetail(code="UNKNOWN_PART_ID", msg=str(exc))])
        if isinstance(exc, PlacementError):
            return self._error(
                [
                    ErrorDetail(
                        code=exc.code,
                        msg=exc.msg,
                        loc=",".join(exc.refs),
                    )
                ]
            )
        if isinstance(exc, VerifierError):
            return self._error([ErrorDetail(code=exc.code, msg=exc.msg, loc=exc.loc)])
        if isinstance(exc, RouterError):
            return self._error([ErrorDetail(code=exc.code, msg=exc.msg, loc=exc.loc)])
        if isinstance(exc, ProjectNotLoadedError):
            return self._error(
                [ErrorDetail(code="PROJECT_NOT_FOUND", msg=str(exc))],
                include_summary=False,
            )
        if isinstance(exc, CheckpointNotFoundError):
            return self._error([ErrorDetail(code="CHECKPOINT_NOT_FOUND", msg=str(exc))])
        if isinstance(exc, OSError):
            return self._error([ErrorDetail(code="IO_ERROR", msg=str(exc))])
        raise exc

    def list_catalog_parts(self) -> dict[str, Any]:
        """Return all available components defined in the built-in and custom catalogs."""
        try:
            parts = [part.model_dump() for part in self.catalog.list_parts()]
            return ToolResponse(
                ok=True,
                data={"parts": parts, "count": len(parts)},
                summary=self._safe_summary(),
                warnings=[],
                errors=[],
            ).model_dump()
        except (InvalidCatalogError, OSError) as exc:
            return self._handle_exception(exc)

    def create_project(
        self,
        name: str,
        width_mm: float,
        height_mm: float,
        layers: int = 2,
    ) -> dict[str, Any]:
        """Create and persist a new ProjectIR with the specified board outline."""
        try:
            ir = ProjectIR(
                project_name=name,
                board=BoardSpec(width_mm=width_mm, height_mm=height_mm, layers=layers),
            )
            saved_path = self.project_manager.save(ir)
            return self._ok_with_ir(
                self.project_manager.ir,
                data={
                    "project_name": ir.project_name,
                    "ir_path": str(saved_path),
                    "board": ir.board.model_dump(),
                },
            )
        except (ValidationError, OSError) as exc:
            return self._handle_exception(exc)

    def get_project_summary(self) -> dict[str, Any]:
        """Return project metadata, component/net/constraint views, and check metrics."""
        try:
            ir = self._require_ir()
            return self._ok_with_ir(
                ir,
                data={
                    "schema_version": ir.schema_version,
                    "project_name": ir.project_name,
                    "ir_path": str(self.project_manager.ir_path),
                    "board": ir.board.model_dump(),
                    "components": [
                        {
                            "ref": comp.ref,
                            "part_id": comp.part_id,
                            "value": comp.value,
                            "footprint": comp.footprint,
                            "pins": [pin.model_dump() for pin in comp.pins],
                        }
                        for comp in ir.components
                    ],
                    "nets": [net.model_dump() for net in ir.nets],
                    "constraints": [c.model_dump() for c in ir.constraints],
                },
            )
        except (ProjectNotLoadedError, ValidationError, OSError) as exc:
            return self._handle_exception(exc)

    def set_board_outline(
        self,
        width_mm: float,
        height_mm: float,
        layers: int | None = None,
    ) -> dict[str, Any]:
        """Update board outline dimensions and optionally layer count."""
        try:
            current = self._require_ir()
            candidate = current.model_dump()
            candidate["board"]["width_mm"] = width_mm
            candidate["board"]["height_mm"] = height_mm
            if layers is not None:
                candidate["board"]["layers"] = layers
            validated = ProjectIR.model_validate(candidate)
            self.project_manager.save(validated)
            return self._ok_with_ir(
                validated,
                data={"board": validated.board.model_dump()},
            )
        except (ProjectNotLoadedError, ValidationError, OSError) as exc:
            return self._handle_exception(exc)

    def add_component(
        self,
        part_id: str,
        ref: str,
        value: str | None = None,
    ) -> dict[str, Any]:
        """Instantiate a part from the catalog and add it transactionally."""
        try:
            current = self._require_ir()
            component = self.catalog.instantiate_component(
                part_id=part_id,
                ref=ref,
                value=value,
            )
            candidate = current.model_dump()
            candidate["components"].append(component.model_dump())
            validated = ProjectIR.model_validate(candidate)
            self.project_manager.save(validated)
            return self._ok_with_ir(
                validated,
                data={"component": component.model_dump()},
            )
        except (
            ProjectNotLoadedError,
            UnknownPartIdError,
            InvalidCatalogError,
            ValidationError,
            OSError,
        ) as exc:
            return self._handle_exception(exc)

    def remove_component(
        self,
        ref: str,
        cascade: bool = False,
    ) -> dict[str, Any]:
        """Remove a component safely, optionally cascading removal to nets and constraints."""
        try:
            current = self._require_ir()
            target_ref = ref.strip()
            if not any(comp.ref == target_ref for comp in current.components):
                return self._error(
                    [
                        ErrorDetail(
                            code="COMPONENT_NOT_FOUND",
                            msg=f"Component ref '{target_ref}' does not exist",
                            loc="components",
                        )
                    ]
                )

            ref_nets = [
                net.name
                for net in current.nets
                if any(conn.ref == target_ref for conn in net.connections)
            ]
            ref_constraints = [
                idx
                for idx, constraint in enumerate(current.constraints)
                if target_ref in constraint.referenced_refs()
            ]

            if not cascade and (ref_nets or ref_constraints):
                parts: list[str] = []
                if ref_nets:
                    parts.append(f"nets={ref_nets}")
                if ref_constraints:
                    parts.append(f"constraint_indices={ref_constraints}")
                return self._error(
                    [
                        ErrorDetail(
                            code="COMPONENT_IN_USE",
                            msg=(
                                f"Component '{target_ref}' is still referenced by "
                                f"{', '.join(parts)}. Disconnect references or pass cascade=True."
                            ),
                            loc="components",
                        )
                    ]
                )

            candidate = current.model_dump()
            candidate["components"] = [
                comp for comp in candidate["components"] if comp["ref"] != target_ref
            ]

            removed_connections = 0
            for net in candidate["nets"]:
                before = len(net["connections"])
                net["connections"] = [
                    conn for conn in net["connections"] if conn["ref"] != target_ref
                ]
                removed_connections += before - len(net["connections"])

            new_constraints: list[dict[str, Any]] = []
            removed_constraints = 0
            for orig_constraint, raw_constraint in zip(
                current.constraints, candidate["constraints"]
            ):
                if target_ref in orig_constraint.referenced_refs():
                    if orig_constraint.type == "keep_out":
                        updated = dict(raw_constraint)
                        updated["allowed_refs"] = [
                            r for r in updated["allowed_refs"] if r != target_ref
                        ]
                        new_constraints.append(updated)
                    else:
                        removed_constraints += 1
                else:
                    new_constraints.append(raw_constraint)
            candidate["constraints"] = new_constraints

            validated = ProjectIR.model_validate(candidate)
            self.project_manager.save(validated)
            return self._ok_with_ir(
                validated,
                data={
                    "removed_ref": target_ref,
                    "cascade": cascade,
                    "removed_connections": removed_connections,
                    "removed_constraints": removed_constraints,
                },
            )
        except (ProjectNotLoadedError, ValidationError, OSError) as exc:
            return self._handle_exception(exc)

    def connect_net(
        self,
        net_name: str,
        connections: list[dict[str, str]],
    ) -> dict[str, Any]:
        """Create a net or append pin connections idempotently within the same net."""
        try:
            current = self._require_ir()
            stripped_name = net_name.strip()
            if not stripped_name:
                return self._error(
                    [
                        ErrorDetail(
                            code="VALIDATION_ERROR",
                            msg="net_name must be a non-empty string",
                            loc="net_name",
                        )
                    ]
                )
            if not connections:
                return self._error(
                    [
                        ErrorDetail(
                            code="EMPTY_CONNECTIONS",
                            msg="connections must contain at least one {ref, pin} entry",
                            loc="connections",
                        )
                    ]
                )

            parsed_connections = [
                NetConnection.model_validate(item) for item in connections
            ]

            candidate = current.model_dump()
            target_net: dict[str, Any] | None = None
            for net in candidate["nets"]:
                if net["name"] == stripped_name:
                    target_net = net
                    break

            created = False
            if target_net is None:
                target_net = {"name": stripped_name, "connections": []}
                candidate["nets"].append(target_net)
                created = True

            existing_keys = {
                (conn["ref"], conn["pin"]) for conn in target_net["connections"]
            }
            added: list[dict[str, str]] = []
            skipped_existing: list[dict[str, str]] = []
            for conn in parsed_connections:
                key = (conn.ref, conn.pin)
                dumped = conn.model_dump()
                if key in existing_keys:
                    skipped_existing.append(dumped)
                else:
                    target_net["connections"].append(dumped)
                    existing_keys.add(key)
                    added.append(dumped)

            validated = ProjectIR.model_validate(candidate)
            self.project_manager.save(validated)
            return self._ok_with_ir(
                validated,
                data={
                    "net_name": stripped_name,
                    "created": created,
                    "added": added,
                    "skipped_existing": skipped_existing,
                },
            )
        except (ProjectNotLoadedError, ValidationError, OSError) as exc:
            return self._handle_exception(exc)

    def add_constraint(self, constraint_dict: dict[str, Any]) -> dict[str, Any]:
        """Validate and append a constraint dictionary to the active ProjectIR."""
        try:
            current = self._require_ir()
            if not isinstance(constraint_dict, dict):
                return self._error(
                    [
                        ErrorDetail(
                            code="INVALID_INPUT",
                            msg="constraint_dict must be a JSON object/dict",
                            loc="constraint_dict",
                        )
                    ]
                )

            candidate = current.model_dump()
            candidate["constraints"].append(constraint_dict)
            validated = ProjectIR.model_validate(candidate)
            self.project_manager.save(validated)
            added_constraint = validated.constraints[-1]
            return self._ok_with_ir(
                validated,
                data={
                    "constraint": added_constraint.model_dump(),
                    "constraint_index": len(validated.constraints) - 1,
                },
            )
        except (ProjectNotLoadedError, ValidationError, OSError) as exc:
            return self._handle_exception(exc)

    def save_checkpoint(self, label: str = "") -> dict[str, Any]:
        """Persist a validated snapshot checkpoint of the current IR."""
        try:
            current = self._require_ir()
            meta = self.project_manager.save_checkpoint(label=label)
            return self._ok_with_ir(
                current,
                data={"checkpoint": meta.model_dump()},
            )
        except (ProjectNotLoadedError, ValidationError, OSError) as exc:
            return self._handle_exception(exc)

    def list_checkpoints(self) -> dict[str, Any]:
        """Return metadata for all saved checkpoints in creation order."""
        try:
            checkpoints = [
                meta.model_dump() for meta in self.project_manager.list_checkpoints()
            ]
            return ToolResponse(
                ok=True,
                data={"checkpoints": checkpoints, "count": len(checkpoints)},
                summary=self._safe_summary(),
                warnings=[],
                errors=[],
            ).model_dump()
        except (ValidationError, OSError) as exc:
            return self._handle_exception(exc)

    def rollback_checkpoint(self, checkpoint_id: str) -> dict[str, Any]:
        """Roll back the active IR and project_ir.json to a saved checkpoint."""
        try:
            restored = self.project_manager.rollback_checkpoint(checkpoint_id)
            return self._ok_with_ir(
                restored,
                data={"restored_checkpoint_id": checkpoint_id},
            )
        except (CheckpointNotFoundError, ValidationError, OSError) as exc:
            return self._handle_exception(exc)

    def solve_placement(self) -> dict[str, Any]:
        """Run the deterministic placement solver without modifying project_ir.json."""
        try:
            ir = self._require_ir()
            result = self.solver.solve(ir)
            return self._ok_with_ir(ir, data=result.model_dump())
        except (
            ProjectNotLoadedError,
            PlacementError,
            UnknownPartIdError,
            InvalidCatalogError,
            ValidationError,
            OSError,
        ) as exc:
            return self._handle_exception(exc)

    def export_kicad_pcb(
        self,
        output_path: str | Path | None = None,
    ) -> dict[str, Any]:
        """Solve placement and compile the active ProjectIR to a .kicad_pcb file."""
        try:
            ir = self._require_ir()
            placement = self.solver.solve(ir)

            if output_path is None:
                target = (
                    self.project_manager.project_dir
                    / f"{_safe_slug(ir.project_name)}.kicad_pcb"
                )
            else:
                candidate = Path(output_path)
                target = (
                    candidate
                    if candidate.is_absolute()
                    else self.project_manager.project_dir / candidate
                )

            written = self.exporter.export(ir, placement, target)
            return self._ok_with_ir(
                ir,
                data={
                    "output_path": str(written),
                    "footprint_count": len(ir.components),
                    "net_count": len(ir.nets),
                    "board_origin_mm": {
                        "x_mm": self.exporter.origin_x_mm,
                        "y_mm": self.exporter.origin_y_mm,
                    },
                    "placements": {
                        ref: placed.model_dump()
                        for ref, placed in placement.placements.items()
                    },
                },
            )
        except (
            ProjectNotLoadedError,
            PlacementError,
            UnknownPartIdError,
            InvalidCatalogError,
            ValidationError,
            OSError,
        ) as exc:
            return self._handle_exception(exc)

    def _resolve_pcb_for_verification(
        self,
        pcb_path: str | Path | None,
        auto_export: bool,
    ) -> tuple[Path, ProjectIR | None]:
        if pcb_path is None:
            ir = self._require_ir()
            target = (
                self.project_manager.project_dir
                / f"{_safe_slug(ir.project_name)}.kicad_pcb"
            )
            if auto_export:
                placement = self.solver.solve(ir)
                self.exporter.export(ir, placement, target)
            elif not target.is_file():
                raise VerifierError(
                    code="PCB_FILE_NOT_FOUND",
                    msg=(
                        f"PCB file '{target}' does not exist "
                        "(set auto_export=True or export first)"
                    ),
                    loc="pcb_path",
                )
            return target, ir

        candidate = Path(pcb_path)
        target = (
            candidate
            if candidate.is_absolute()
            else self.project_manager.project_dir / candidate
        )
        if not target.is_file():
            if auto_export:
                ir = self._require_ir()
                placement = self.solver.solve(ir)
                self.exporter.export(ir, placement, target)
                return target, ir
            raise VerifierError(
                code="PCB_FILE_NOT_FOUND",
                msg=f"PCB file '{target}' does not exist",
                loc="pcb_path",
            )

        loaded_ir = (
            self._require_ir() if self.project_manager.ir_path.exists() else None
        )
        return target, loaded_ir

    def run_drc(
        self,
        pcb_path: str | Path | None = None,
        auto_export: bool = True,
    ) -> dict[str, Any]:
        """Run kicad-cli DRC and return a compact summary JSON response."""
        try:
            target_pcb, ir = self._resolve_pcb_for_verification(pcb_path, auto_export)
            report_path = (
                self.project_manager.project_dir
                / ".verification"
                / f"{target_pcb.stem}_drc.json"
            )
            drc_summary = self.drc_verifier.run_drc(
                target_pcb,
                report_output_path=report_path,
            )
            if ir is not None:
                return self._ok_with_ir(ir, data=drc_summary.model_dump())
            return ToolResponse(
                ok=True,
                data=drc_summary.model_dump(),
                summary=None,
                warnings=[],
                errors=[],
            ).model_dump()
        except (
            ProjectNotLoadedError,
            PlacementError,
            UnknownPartIdError,
            InvalidCatalogError,
            VerifierError,
            ValidationError,
            OSError,
        ) as exc:
            return self._handle_exception(exc)

    def render_board_preview(
        self,
        pcb_path: str | Path | None = None,
        output_path: str | Path | None = None,
        layers: list[str] | str | None = None,
        auto_export: bool = True,
    ) -> dict[str, Any]:
        """Render an SVG board preview via kicad-cli and return metadata."""
        try:
            target_pcb, ir = self._resolve_pcb_for_verification(pcb_path, auto_export)
            if output_path is None:
                target_svg = (
                    self.project_manager.project_dir
                    / f"{target_pcb.stem}_preview.svg"
                )
            else:
                candidate = Path(output_path)
                target_svg = (
                    candidate
                    if candidate.is_absolute()
                    else self.project_manager.project_dir / candidate
                )
            preview = self.preview_renderer.render_svg(
                target_pcb,
                output_path=target_svg,
                layers=layers,
            )
            if ir is not None:
                return self._ok_with_ir(ir, data=preview.model_dump())
            return ToolResponse(
                ok=True,
                data=preview.model_dump(),
                summary=None,
                warnings=[],
                errors=[],
            ).model_dump()
        except (
            ProjectNotLoadedError,
            PlacementError,
            UnknownPartIdError,
            InvalidCatalogError,
            VerifierError,
            ValidationError,
            OSError,
        ) as exc:
            return self._handle_exception(exc)

    def autoroute_pcb(
        self,
        pcb_path: str | Path | None = None,
        output_path: str | Path | None = None,
        auto_export: bool = True,
    ) -> dict[str, Any]:
        """Export Specctra DSN, run Freerouting headlessly, and merge SES into routed .kicad_pcb."""
        try:
            ir = self._require_ir()
            placement = self.solver.solve(ir)

            if pcb_path is None:
                input_pcb = (
                    self.project_manager.project_dir
                    / f"{_safe_slug(ir.project_name)}.kicad_pcb"
                )
                if auto_export:
                    self.exporter.export(ir, placement, input_pcb)
                elif not input_pcb.is_file():
                    raise VerifierError(
                        code="PCB_FILE_NOT_FOUND",
                        msg=(
                            f"PCB file '{input_pcb}' does not exist "
                            "(set auto_export=True or export first)"
                        ),
                        loc="pcb_path",
                    )
            else:
                candidate = Path(pcb_path)
                input_pcb = (
                    candidate
                    if candidate.is_absolute()
                    else self.project_manager.project_dir / candidate
                )
                if not input_pcb.is_file():
                    if auto_export:
                        self.exporter.export(ir, placement, input_pcb)
                    else:
                        raise VerifierError(
                            code="PCB_FILE_NOT_FOUND",
                            msg=f"PCB file '{input_pcb}' does not exist",
                            loc="pcb_path",
                        )

            routing_dir = self.project_manager.project_dir / ".routing"
            dsn_path = routing_dir / f"{input_pcb.stem}.dsn"
            ses_path = routing_dir / f"{input_pcb.stem}.ses"
            self.dsn_exporter.export(ir, placement, dsn_path)

            self.freerouting_runner.route(dsn_path, ses_path)

            if output_path is None:
                routed_pcb = (
                    self.project_manager.project_dir
                    / f"{_safe_slug(ir.project_name)}_routed.kicad_pcb"
                )
            else:
                candidate = Path(output_path)
                routed_pcb = (
                    candidate
                    if candidate.is_absolute()
                    else self.project_manager.project_dir / candidate
                )

            summary = self.ses_importer.merge_into_pcb(
                input_pcb,
                ses_path,
                routed_pcb,
                project_name=ir.project_name,
                valid_nets={net.name for net in ir.nets},
            )
            return self._ok_with_ir(
                ir,
                data={"dsn_path": str(dsn_path), **summary.model_dump()},
            )
        except (
            ProjectNotLoadedError,
            PlacementError,
            UnknownPartIdError,
            InvalidCatalogError,
            VerifierError,
            RouterError,
            ValidationError,
            OSError,
        ) as exc:
            return self._handle_exception(exc)

    def export_manufacturing_package(
        self,
        pcb_path: str | Path | None = None,
        output_dir: str | Path | None = None,
        include_gerbers: bool = True,
        auto_export: bool = True,
    ) -> dict[str, Any]:
        """Export BOM CSV, CPL CSV, and optional Gerber/Drill ZIP manifest."""
        try:
            ir = self._require_ir()
            placement = self.solver.solve(ir)

            if output_dir is None:
                target_dir = self.project_manager.project_dir / "manufacturing"
            else:
                candidate = Path(output_dir)
                target_dir = (
                    candidate
                    if candidate.is_absolute()
                    else self.project_manager.project_dir / candidate
                )

            resolved_pcb: Path | None = None
            if include_gerbers:
                resolved_pcb, _ = self._resolve_pcb_for_verification(
                    pcb_path, auto_export
                )
            elif pcb_path is not None:
                candidate = Path(pcb_path)
                resolved_pcb = (
                    candidate
                    if candidate.is_absolute()
                    else self.project_manager.project_dir / candidate
                )
            elif auto_export:
                default_pcb = (
                    self.project_manager.project_dir
                    / f"{_safe_slug(ir.project_name)}.kicad_pcb"
                )
                self.exporter.export(ir, placement, default_pcb)
                resolved_pcb = default_pcb

            manifest = self.packager.export_package(
                ir,
                placement,
                output_dir=target_dir,
                pcb_path=resolved_pcb,
                include_gerbers=include_gerbers,
            )
            return self._ok_with_ir(ir, data=manifest.model_dump())
        except (
            ProjectNotLoadedError,
            PlacementError,
            UnknownPartIdError,
            InvalidCatalogError,
            VerifierError,
            ValidationError,
            OSError,
        ) as exc:
            return self._handle_exception(exc)

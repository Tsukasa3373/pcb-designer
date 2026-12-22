"""FastMCP server exposing high-level PCB IR design operations as tools."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

from pcb_designer.service.design_service import PCBDesignService


def create_mcp_server(project_dir: Path | str | None = None) -> FastMCP:
    """Create a FastMCP server bound to the given project directory.

    If project_dir is omitted, PCB_PROJECT_DIR is used (default: './pcb_project').
    Existing project_ir.json files in the directory are auto-loaded on startup
    and on tool calls.
    """
    resolved_dir = Path(
        project_dir
        if project_dir is not None
        else os.environ.get("PCB_PROJECT_DIR", "./pcb_project")
    )
    service = PCBDesignService(resolved_dir)
    mcp = FastMCP("pcb-designer")

    @mcp.tool
    def list_catalog_parts() -> dict[str, Any]:
        """List all available parts in the catalog with part_id, footprint, default_value, and pin definitions.

        Returns structured JSON: {"ok": bool, "data": {"parts": [...], "count": int}, "summary": ..., "warnings": [...], "errors": [...]}.
        """
        return service.list_catalog_parts()

    @mcp.tool
    def create_project(
        name: str,
        width_mm: float,
        height_mm: float,
        layers: int = 2,
    ) -> dict[str, Any]:
        """Create and save a new PCB project IR (project_ir.json).

        Args:
            name: Project name.
            width_mm: Board width in mm (> 0).
            height_mm: Board height in mm (> 0).
            layers: Copper layer count (1 or even 2..32; default 2).

        Returns structured JSON with ok, data, summary, warnings, and errors.
        """
        return service.create_project(
            name=name,
            width_mm=width_mm,
            height_mm=height_mm,
            layers=layers,
        )

    @mcp.tool
    def get_project_summary() -> dict[str, Any]:
        """Get the current project state, components, nets, constraints, and connectivity check summary.

        Returns structured JSON with ok, data, summary, warnings, and errors.
        """
        return service.get_project_summary()

    @mcp.tool
    def set_board_outline(
        width_mm: float,
        height_mm: float,
        layers: int | None = None,
    ) -> dict[str, Any]:
        """Update board outline dimensions and optionally layer count.

        Args:
            width_mm: New board width in mm (> 0).
            height_mm: New board height in mm (> 0).
            layers: Optional new copper layer count (1 or even 2..32).

        Returns structured JSON with ok, data, summary, warnings, and errors.
        """
        return service.set_board_outline(
            width_mm=width_mm,
            height_mm=height_mm,
            layers=layers,
        )

    @mcp.tool
    def add_component(
        part_id: str,
        ref: str,
        value: str | None = None,
    ) -> dict[str, Any]:
        """Add a component from the parts catalog to the project IR.

        Pin definitions and footprint are automatically expanded from the catalog.

        Args:
            part_id: Catalog part ID (use list_catalog_parts to inspect valid IDs).
            ref: Unique component reference designator (e.g. 'R1', 'D1', 'J1').
            value: Optional component value override (defaults to catalog default_value).

        Returns structured JSON with ok, data, summary, warnings, and errors.
        """
        return service.add_component(part_id=part_id, ref=ref, value=value)

    @mcp.tool
    def remove_component(ref: str, cascade: bool = False) -> dict[str, Any]:
        """Remove a component from the project IR.

        Args:
            ref: Component reference designator to remove.
            cascade: If False (default), reject when referenced by nets/constraints.
                If True, also strip its net connections and referencing constraints.

        Returns structured JSON with ok, data, summary, warnings, and errors.
        """
        return service.remove_component(ref=ref, cascade=cascade)

    @mcp.tool
    def connect_net(
        net_name: str,
        connections: list[dict[str, str]],
    ) -> dict[str, Any]:
        """Create a net or append pin connections to an existing net.

        Re-adding a pin already on the same net is idempotent. Connecting a pin
        already assigned to a different net is rejected with ok=False.

        Args:
            net_name: Electrical net name (e.g. 'VCC', 'GND', 'N_LED').
            connections: Non-empty list of objects like [{"ref": "R1", "pin": "1"}].

        Returns structured JSON with ok, data, summary, warnings, and errors.
        """
        return service.connect_net(net_name=net_name, connections=connections)

    @mcp.tool
    def add_constraint(constraint_dict: dict[str, Any]) -> dict[str, Any]:
        """Add a placement or routing constraint to the project IR.

        Supported schemas:
        - {"type": "place_relative", "target_ref": "R1", "anchor_ref": "J1", "relation": "left_of|right_of|above|below|near", "distance_mm": 2.0}
        - {"type": "keep_out", "x_mm": 0, "y_mm": 0, "width_mm": 5, "height_mm": 5, "layer": "all|top|bottom", "allowed_refs": []}
        - {"type": "trace_width", "net": "VCC", "width_mm": 0.4, "clearance_mm": 0.2}

        Returns structured JSON with ok, data, summary, warnings, and errors.
        """
        return service.add_constraint(constraint_dict=constraint_dict)

    @mcp.tool
    def save_checkpoint(label: str = "") -> dict[str, Any]:
        """Save a validated checkpoint snapshot of the current project IR.

        Args:
            label: Optional human-readable description for this checkpoint.

        Returns structured JSON with ok, data (checkpoint metadata), summary, warnings, and errors.
        """
        return service.save_checkpoint(label=label)

    @mcp.tool
    def list_checkpoints() -> dict[str, Any]:
        """List all saved checkpoints in creation order.

        Returns structured JSON with ok, data (checkpoints list and count), summary, warnings, and errors.
        """
        return service.list_checkpoints()

    @mcp.tool
    def rollback_checkpoint(checkpoint_id: str) -> dict[str, Any]:
        """Roll back the active project IR and project_ir.json to a saved checkpoint.

        Args:
            checkpoint_id: Checkpoint ID returned by save_checkpoint or list_checkpoints (e.g. 'cp_0001').

        Returns structured JSON with ok, data, summary, warnings, and errors.
        """
        return service.rollback_checkpoint(checkpoint_id=checkpoint_id)

    @mcp.tool
    def solve_placement() -> dict[str, Any]:
        """Run the deterministic relative placement solver on the current project IR.

        Returns calculated physical coordinates (x_mm, y_mm, rotation_deg, layer)
        and courtyard bounds without modifying project_ir.json.

        Returns structured JSON with ok, data (placements), summary, warnings, and errors.
        """
        return service.solve_placement()

    @mcp.tool
    def export_kicad_pcb(output_path: str | None = None) -> dict[str, Any]:
        """Solve placement and compile the current project IR into a .kicad_pcb file.

        Args:
            output_path: Optional target path for the .kicad_pcb file.
                Defaults to '<project_dir>/<project_name>.kicad_pcb'.
                Relative paths are resolved under project_dir.

        Returns structured JSON with ok, data (output_path, placements, counts), summary, warnings, and errors.
        """
        return service.export_kicad_pcb(output_path=output_path)

    @mcp.tool
    def run_drc(
        pcb_path: str | None = None,
        auto_export: bool = True,
    ) -> dict[str, Any]:
        """Run kicad-cli DRC and return a compact summary separating errors from unconnected items.

        Args:
            pcb_path: Optional path to an existing .kicad_pcb file.
                Defaults to '<project_dir>/<project_name>.kicad_pcb'.
            auto_export: When True (default), automatically solve placement and export
                the latest project IR before running DRC if needed.

        Returns structured JSON with ok, data (passed, counts, violations, unconnected_items, truncated), summary, warnings, and errors.
        """
        return service.run_drc(pcb_path=pcb_path, auto_export=auto_export)

    @mcp.tool
    def render_board_preview(
        pcb_path: str | None = None,
        output_path: str | None = None,
        layers: list[str] | str | None = None,
        auto_export: bool = True,
    ) -> dict[str, Any]:
        """Render an SVG board preview via kicad-cli and return its path and metadata.

        Args:
            pcb_path: Optional path to a .kicad_pcb file (defaults to project PCB output).
            output_path: Optional destination SVG path (defaults to '<pcb_stem>_preview.svg').
            layers: Optional list of layer names or comma-separated string
                (defaults to F.Cu,B.Cu,F.SilkS,F.CrtYd,Edge.Cuts).
            auto_export: When True (default), automatically export the latest project IR
                if pcb_path is omitted or missing.

        Returns structured JSON with ok, data (pcb_path, output_path, file_size_bytes, layers), summary, warnings, and errors.
        """
        return service.render_board_preview(
            pcb_path=pcb_path,
            output_path=output_path,
            layers=layers,
            auto_export=auto_export,
        )

    @mcp.tool
    def autoroute_pcb(
        pcb_path: str | None = None,
        output_path: str | None = None,
        auto_export: bool = True,
    ) -> dict[str, Any]:
        """Autoroute the board via Specctra DSN/SES and Freerouting, merging tracks/vias into .kicad_pcb.

        Args:
            pcb_path: Optional path to an unrouted .kicad_pcb file.
                Defaults to '<project_dir>/<project_name>.kicad_pcb'.
            output_path: Optional path for the routed output file.
                Defaults to '<project_dir>/<project_name>_routed.kicad_pcb'.
            auto_export: When True (default), automatically export the latest project IR
                to an unrouted .kicad_pcb before routing if needed.

        Returns structured JSON with ok, data (dsn_path, ses_path, output_path, segment_count, via_count, routed_nets), summary, warnings, and errors.
        """
        return service.autoroute_pcb(
            pcb_path=pcb_path,
            output_path=output_path,
            auto_export=auto_export,
        )

    @mcp.tool
    def export_manufacturing_package(
        pcb_path: str | None = None,
        output_dir: str | None = None,
        include_gerbers: bool = True,
        auto_export: bool = True,
    ) -> dict[str, Any]:
        """Export BOM CSV, CPL CSV, and optional Gerber/Drill ZIP manufacturing deliverables.

        Args:
            pcb_path: Optional path to a .kicad_pcb file used for Gerber/Drill export.
            output_dir: Optional output directory (defaults to '<project_dir>/manufacturing').
            include_gerbers: When True (default), invoke kicad-cli to generate Gerbers/Drill ZIP.
                When False, generate only BOM and CPL CSVs without requiring kicad-cli.
            auto_export: When True (default), export the latest project IR if pcb_path is missing.

        Returns structured JSON with ok, data (manifest of bom, cpl, gerbers_zip), summary, warnings, and errors.
        """
        return service.export_manufacturing_package(
            pcb_path=pcb_path,
            output_dir=output_dir,
            include_gerbers=include_gerbers,
            auto_export=auto_export,
        )

    return mcp


def main(argv: list[str] | None = None) -> None:
    """CLI entry point to start the FastMCP stdio server."""
    parser = argparse.ArgumentParser(
        prog="pcb-designer-mcp",
        description="Run the PCB designer FastMCP server.",
    )
    parser.add_argument(
        "--project-dir",
        default=None,
        help="Directory holding project_ir.json (defaults to PCB_PROJECT_DIR or ./pcb_project).",
    )
    args = parser.parse_args(argv)
    server = create_mcp_server(project_dir=args.project_dir)
    server.run()


if __name__ == "__main__":
    main()

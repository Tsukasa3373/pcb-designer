"""Lightweight argparse CLI calling PCBDesignService and printing structured JSON."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from pcb_designer.service.design_service import PCBDesignService


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pcb-designer",
        description="CLI interface to the constraint-based JSON IR PCB design tool.",
    )
    parser.add_argument(
        "--project-dir",
        default="./pcb_project",
        help="Project directory containing project_ir.json (default: ./pcb_project).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list-catalog-parts", help="List available parts in the catalog.")

    p_create = sub.add_parser("create-project", help="Create a new project_ir.json.")
    p_create.add_argument("name")
    p_create.add_argument("width_mm", type=float)
    p_create.add_argument("height_mm", type=float)
    p_create.add_argument("--layers", type=int, default=2)

    sub.add_parser("get-project-summary", help="Show project summary and warnings.")

    p_outline = sub.add_parser("set-board-outline", help="Update board outline size.")
    p_outline.add_argument("width_mm", type=float)
    p_outline.add_argument("height_mm", type=float)
    p_outline.add_argument("--layers", type=int, default=None)

    p_add = sub.add_parser("add-component", help="Add a component from the catalog.")
    p_add.add_argument("part_id")
    p_add.add_argument("ref")
    p_add.add_argument("--value", default=None)

    p_rm = sub.add_parser("remove-component", help="Remove a component by ref.")
    p_rm.add_argument("ref")
    p_rm.add_argument("--cascade", action="store_true")

    p_net = sub.add_parser("connect-net", help="Create or append pins to a net.")
    p_net.add_argument("net_name")
    p_net.add_argument(
        "connections_json",
        help='JSON array of connections, e.g. \'[{"ref":"R1","pin":"1"}]\'.',
    )

    p_con = sub.add_parser("add-constraint", help="Add a constraint from a JSON object.")
    p_con.add_argument("constraint_json", help="Constraint JSON object string.")

    p_cp = sub.add_parser("save-checkpoint", help="Save a checkpoint snapshot.")
    p_cp.add_argument("--label", default="")

    sub.add_parser("list-checkpoints", help="List saved checkpoints.")

    p_rb = sub.add_parser("rollback-checkpoint", help="Roll back to a checkpoint ID.")
    p_rb.add_argument("checkpoint_id")

    sub.add_parser("solve-placement", help="Compute deterministic component placement.")

    p_exp = sub.add_parser(
        "export-kicad-pcb",
        help="Solve placement and export a self-contained .kicad_pcb file.",
    )
    p_exp.add_argument("--output-path", default=None)

    p_drc = sub.add_parser("run-drc", help="Run kicad-cli DRC and emit a compact JSON summary.")
    p_drc.add_argument("--pcb-path", default=None)
    p_drc.add_argument("--no-auto-export", action="store_true")

    p_prev = sub.add_parser(
        "render-board-preview",
        help="Render an SVG board preview via kicad-cli.",
    )
    p_prev.add_argument("--pcb-path", default=None)
    p_prev.add_argument("--output-path", default=None)
    p_prev.add_argument("--layers", default=None, help="Comma-separated layer list.")
    p_prev.add_argument("--no-auto-export", action="store_true")

    p_ar = sub.add_parser(
        "autoroute-pcb",
        help="Export Specctra DSN, run Freerouting, and merge SES into routed .kicad_pcb.",
    )
    p_ar.add_argument("--pcb-path", default=None)
    p_ar.add_argument("--output-path", default=None)
    p_ar.add_argument("--no-auto-export", action="store_true")

    p_mfg = sub.add_parser(
        "export-manufacturing-package",
        help="Generate BOM CSV, CPL CSV, and optional Gerber/Drill ZIP.",
    )
    p_mfg.add_argument("--pcb-path", default=None)
    p_mfg.add_argument("--output-dir", default=None)
    p_mfg.add_argument("--no-gerbers", action="store_true")
    p_mfg.add_argument("--no-auto-export", action="store_true")

    return parser


def _parse_json_arg(raw: str, field_name: str) -> tuple[Any, dict[str, Any] | None]:
    try:
        return json.loads(raw), None
    except json.JSONDecodeError as exc:
        return None, {
            "ok": False,
            "data": None,
            "summary": None,
            "warnings": [],
            "errors": [
                {
                    "code": "INVALID_JSON",
                    "msg": f"Invalid JSON for {field_name}: {exc.msg}",
                    "loc": field_name,
                }
            ],
        }


def main(argv: list[str] | None = None) -> int:
    """Execute a CLI subcommand and emit structured JSON to stdout."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    service = PCBDesignService(args.project_dir)

    cmd = args.command
    if cmd == "list-catalog-parts":
        result = service.list_catalog_parts()
    elif cmd == "create-project":
        result = service.create_project(
            name=args.name,
            width_mm=args.width_mm,
            height_mm=args.height_mm,
            layers=args.layers,
        )
    elif cmd == "get-project-summary":
        result = service.get_project_summary()
    elif cmd == "set-board-outline":
        result = service.set_board_outline(
            width_mm=args.width_mm,
            height_mm=args.height_mm,
            layers=args.layers,
        )
    elif cmd == "add-component":
        result = service.add_component(
            part_id=args.part_id,
            ref=args.ref,
            value=args.value,
        )
    elif cmd == "remove-component":
        result = service.remove_component(ref=args.ref, cascade=args.cascade)
    elif cmd == "connect-net":
        parsed, err = _parse_json_arg(args.connections_json, "connections_json")
        if err is not None:
            result = err
        elif not isinstance(parsed, list):
            result = {
                "ok": False,
                "data": None,
                "summary": None,
                "warnings": [],
                "errors": [
                    {
                        "code": "INVALID_INPUT",
                        "msg": "connections_json must decode to a JSON array",
                        "loc": "connections_json",
                    }
                ],
            }
        else:
            result = service.connect_net(net_name=args.net_name, connections=parsed)
    elif cmd == "add-constraint":
        parsed, err = _parse_json_arg(args.constraint_json, "constraint_json")
        if err is not None:
            result = err
        else:
            result = service.add_constraint(constraint_dict=parsed)
    elif cmd == "save-checkpoint":
        result = service.save_checkpoint(label=args.label)
    elif cmd == "list-checkpoints":
        result = service.list_checkpoints()
    elif cmd == "rollback-checkpoint":
        result = service.rollback_checkpoint(checkpoint_id=args.checkpoint_id)
    elif cmd == "solve-placement":
        result = service.solve_placement()
    elif cmd == "export-kicad-pcb":
        result = service.export_kicad_pcb(output_path=args.output_path)
    elif cmd == "run-drc":
        result = service.run_drc(
            pcb_path=args.pcb_path,
            auto_export=not args.no_auto_export,
        )
    elif cmd == "render-board-preview":
        result = service.render_board_preview(
            pcb_path=args.pcb_path,
            output_path=args.output_path,
            layers=args.layers,
            auto_export=not args.no_auto_export,
        )
    elif cmd == "autoroute-pcb":
        result = service.autoroute_pcb(
            pcb_path=args.pcb_path,
            output_path=args.output_path,
            auto_export=not args.no_auto_export,
        )
    elif cmd == "export-manufacturing-package":
        result = service.export_manufacturing_package(
            pcb_path=args.pcb_path,
            output_dir=args.output_dir,
            include_gerbers=not args.no_gerbers,
            auto_export=not args.no_auto_export,
        )
    else:  # pragma: no cover
        parser.error(f"Unknown command: {cmd}")
        return 2

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())

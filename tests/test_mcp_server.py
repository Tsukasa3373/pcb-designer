"""Integration tests invoking Phase 2 tools through FastMCP Client."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client

from pcb_designer.exporter import (
    DEFAULT_ORIGIN_X_MM,
    DEFAULT_ORIGIN_Y_MM,
    KICAD10_FORMAT_VERSION,
    parse_sexpr,
    verify_parentheses_balanced,
)
from pcb_designer.mcp_server import create_mcp_server
from pcb_designer.state import ProjectManager

EXPECTED_TOOLS = {
    "list_catalog_parts",
    "create_project",
    "get_project_summary",
    "set_board_outline",
    "add_component",
    "remove_component",
    "connect_net",
    "add_constraint",
    "save_checkpoint",
    "list_checkpoints",
    "rollback_checkpoint",
    "solve_placement",
    "export_kicad_pcb",
    "run_drc",
    "render_board_preview",
    "autoroute_pcb",
    "export_manufacturing_package",
}


def _find_child(node: list[Any], keyword: str) -> list[Any] | None:
    for item in node[1:]:
        if isinstance(item, list) and item and item[0] == keyword:
            return item
    return None


def _find_children(node: list[Any], keyword: str) -> list[list[Any]]:
    return [
        item
        for item in node[1:]
        if isinstance(item, list) and item and item[0] == keyword
    ]


def _payload(result: Any) -> dict[str, Any]:
    assert result.is_error is False
    assert isinstance(result.data, dict)
    assert {"ok", "data", "summary", "warnings", "errors"} == set(result.data.keys())
    return result.data


def test_mcp_e2e_build_circuit_restart_and_errors(tmp_path: Path) -> None:
    async def run() -> None:
        server = create_mcp_server(tmp_path)
        async with Client(server) as client:
            tools = await client.list_tools()
            assert {t.name for t in tools} == EXPECTED_TOOLS

            parts = _payload(await client.call_tool("list_catalog_parts", {}))
            assert parts["ok"] is True
            assert parts["data"]["count"] == 15

            created = _payload(
                await client.call_tool(
                    "create_project",
                    {"name": "mcp_led_demo", "width_mm": 30.0, "height_mm": 20.0},
                )
            )
            assert created["ok"] is True

            assert _payload(
                await client.call_tool(
                    "add_component",
                    {"part_id": "Header_1x02", "ref": "J1", "value": "5V_IN"},
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "add_component",
                    {"part_id": "R_0603", "ref": "R1", "value": "330"},
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "add_component",
                    {"part_id": "LED_0603", "ref": "D1", "value": "RED"},
                )
            )["ok"] is True

            assert _payload(
                await client.call_tool(
                    "connect_net",
                    {
                        "net_name": "VCC",
                        "connections": [
                            {"ref": "J1", "pin": "1"},
                            {"ref": "R1", "pin": "1"},
                        ],
                    },
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "connect_net",
                    {
                        "net_name": "N_LED",
                        "connections": [
                            {"ref": "R1", "pin": "2"},
                            {"ref": "D1", "pin": "1"},
                        ],
                    },
                )
            )["ok"] is True
            gnd = _payload(
                await client.call_tool(
                    "connect_net",
                    {
                        "net_name": "GND",
                        "connections": [
                            {"ref": "D1", "pin": "2"},
                            {"ref": "J1", "pin": "2"},
                        ],
                    },
                )
            )
            assert gnd["ok"] is True
            assert gnd["warnings"] == []

            rel_con = _payload(
                await client.call_tool(
                    "add_constraint",
                    {
                        "constraint_dict": {
                            "type": "place_relative",
                            "target_ref": "R1",
                            "anchor_ref": "J1",
                            "relation": "right_of",
                            "distance_mm": 3.5,
                        }
                    },
                )
            )
            assert rel_con["ok"] is True

            valid_ir_text = (tmp_path / "project_ir.json").read_text(encoding="utf-8")

            # Invalid calls must return ok=False without crashing or corrupting disk state
            dup_ref = _payload(
                await client.call_tool(
                    "add_component",
                    {"part_id": "R_0603", "ref": "R1", "value": "10k"},
                )
            )
            assert dup_ref["ok"] is False
            assert dup_ref["errors"][0]["code"] == "VALIDATION_ERROR"

            unk_part = _payload(
                await client.call_tool(
                    "add_component",
                    {"part_id": "MISSING_PART", "ref": "U1"},
                )
            )
            assert unk_part["ok"] is False
            assert unk_part["errors"][0]["code"] == "UNKNOWN_PART_ID"

            bad_pin = _payload(
                await client.call_tool(
                    "connect_net",
                    {
                        "net_name": "BAD_NET",
                        "connections": [{"ref": "D1", "pin": "9"}],
                    },
                )
            )
            assert bad_pin["ok"] is False
            assert bad_pin["errors"][0]["code"] == "VALIDATION_ERROR"
            assert "valid pins: 1, 2" in bad_pin["errors"][0]["msg"]

            bad_con = _payload(
                await client.call_tool(
                    "add_constraint",
                    {
                        "constraint_dict": {
                            "type": "place_relative",
                            "target_ref": "R1",
                            "anchor_ref": "R1",
                            "relation": "above",
                            "distance_mm": 2.0,
                        }
                    },
                )
            )
            assert bad_con["ok"] is False
            assert bad_con["errors"][0]["code"] == "VALIDATION_ERROR"

            assert (tmp_path / "project_ir.json").read_text(encoding="utf-8") == valid_ir_text

        # Simulate MCP server restart without calling create_project
        restarted_server = create_mcp_server(tmp_path)
        async with Client(restarted_server) as client2:
            summary = _payload(await client2.call_tool("get_project_summary", {}))
            assert summary["ok"] is True
            assert summary["summary"]["project_name"] == "mcp_led_demo"
            assert summary["summary"]["component_count"] == 3
            assert summary["summary"]["constraint_count"] == 1

            added_con = _payload(
                await client2.call_tool(
                    "add_constraint",
                    {
                        "constraint_dict": {
                            "type": "place_relative",
                            "target_ref": "D1",
                            "anchor_ref": "R1",
                            "relation": "right_of",
                            "distance_mm": 3.0,
                        }
                    },
                )
            )
            assert added_con["ok"] is True
            assert added_con["summary"]["constraint_count"] == 2

        ir = ProjectManager(tmp_path).load()
        assert len(ir.components) == 3
        assert len(ir.nets) == 3
        assert len(ir.constraints) == 2

    asyncio.run(run())


def test_mcp_checkpoint_and_rollback_flow(tmp_path: Path) -> None:
    async def run() -> None:
        server = create_mcp_server(tmp_path)
        async with Client(server) as client:
            assert _payload(
                await client.call_tool(
                    "create_project",
                    {"name": "cp_flow", "width_mm": 30.0, "height_mm": 20.0},
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "add_component",
                    {"part_id": "Header_1x02", "ref": "J1", "value": "5V"},
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "add_component",
                    {"part_id": "R_0603", "ref": "R1", "value": "330"},
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "add_component",
                    {"part_id": "LED_0603", "ref": "D1", "value": "RED"},
                )
            )["ok"] is True

            cp_res = _payload(
                await client.call_tool("save_checkpoint", {"label": "before_cap"})
            )
            assert cp_res["ok"] is True
            cp_id = cp_res["data"]["checkpoint"]["checkpoint_id"]
            assert cp_id == "cp_0001"

            add_c1 = _payload(
                await client.call_tool(
                    "add_component",
                    {"part_id": "C_0603", "ref": "C1", "value": "100nF"},
                )
            )
            assert add_c1["ok"] is True
            assert add_c1["summary"]["component_count"] == 4

            listed = _payload(await client.call_tool("list_checkpoints", {}))
            assert listed["ok"] is True
            assert listed["data"]["count"] == 1
            assert listed["data"]["checkpoints"][0]["checkpoint_id"] == cp_id

            bad_rb = _payload(
                await client.call_tool(
                    "rollback_checkpoint", {"checkpoint_id": "cp_9999"}
                )
            )
            assert bad_rb["ok"] is False
            assert bad_rb["errors"][0]["code"] == "CHECKPOINT_NOT_FOUND"

            rb_res = _payload(
                await client.call_tool("rollback_checkpoint", {"checkpoint_id": cp_id})
            )
            assert rb_res["ok"] is True
            assert rb_res["data"]["restored_checkpoint_id"] == cp_id
            assert rb_res["summary"]["component_count"] == 3

        ir = ProjectManager(tmp_path).load()
        assert [c.ref for c in ir.components] == ["J1", "R1", "D1"]

    asyncio.run(run())


def test_mcp_solve_placement_export_and_errors(tmp_path: Path) -> None:
    async def run() -> None:
        server = create_mcp_server(tmp_path)
        async with Client(server) as client:
            assert _payload(
                await client.call_tool(
                    "create_project",
                    {"name": "mcp_export_demo", "width_mm": 30.0, "height_mm": 20.0},
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "add_component",
                    {"part_id": "Header_1x02", "ref": "J1", "value": "5V_IN"},
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "add_component",
                    {"part_id": "R_0603", "ref": "R1", "value": "330"},
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "add_component",
                    {"part_id": "LED_0603", "ref": "D1", "value": "RED"},
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "connect_net",
                    {
                        "net_name": "VCC",
                        "connections": [{"ref": "J1", "pin": "1"}, {"ref": "R1", "pin": "1"}],
                    },
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "connect_net",
                    {
                        "net_name": "N_LED",
                        "connections": [{"ref": "R1", "pin": "2"}, {"ref": "D1", "pin": "1"}],
                    },
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "connect_net",
                    {
                        "net_name": "GND",
                        "connections": [{"ref": "D1", "pin": "2"}, {"ref": "J1", "pin": "2"}],
                    },
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "add_constraint",
                    {
                        "constraint_dict": {
                            "type": "place_relative",
                            "target_ref": "R1",
                            "anchor_ref": "J1",
                            "relation": "right",
                            "distance_mm": 3.0,
                        }
                    },
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "add_constraint",
                    {
                        "constraint_dict": {
                            "type": "keep_out",
                            "x_mm": 0.0,
                            "y_mm": 0.0,
                            "width_mm": 4.0,
                            "height_mm": 4.0,
                            "layer": "all",
                            "allowed_refs": [],
                        }
                    },
                )
            )["ok"] is True

            solved = _payload(await client.call_tool("solve_placement", {}))
            assert solved["ok"] is True
            placements = solved["data"]["placements"]
            assert set(placements.keys()) == {"J1", "R1", "D1"}
            assert placements["R1"]["x_mm"] > placements["J1"]["x_mm"]

            exported = _payload(await client.call_tool("export_kicad_pcb", {}))
            assert exported["ok"] is True
            assert exported["data"]["board_origin_mm"] == {
                "x_mm": DEFAULT_ORIGIN_X_MM,
                "y_mm": DEFAULT_ORIGIN_Y_MM,
            }
            pcb_path = Path(exported["data"]["output_path"])
            assert pcb_path.exists()
            text = pcb_path.read_text(encoding="utf-8")
            assert verify_parentheses_balanced(text) is True

            ast = parse_sexpr(text)
            assert _find_child(ast, "version") == ["version", str(KICAD10_FORMAT_VERSION)]
            footprints = _find_children(ast, "footprint")
            assert len(footprints) == 3
            pad_nets: set[str] = set()
            for fp in footprints:
                ref = next(p[2] for p in _find_children(fp, "property") if p[1] == "Reference")
                at_node = _find_child(fp, "at")
                assert at_node is not None
                assert (float(at_node[1]), float(at_node[2])) == pytest.approx(
                    (
                        placements[ref]["x_mm"] + DEFAULT_ORIGIN_X_MM,
                        placements[ref]["y_mm"] + DEFAULT_ORIGIN_Y_MM,
                    )
                )
                for pad in _find_children(fp, "pad"):
                    net_node = _find_child(pad, "net")
                    if net_node is not None:
                        pad_nets.add(net_node[1])
            assert pad_nets == {"VCC", "N_LED", "GND"}

            # Save checkpoint before introducing unfeasible states
            cp = _payload(
                await client.call_tool("save_checkpoint", {"label": "valid_board"})
            )["data"]["checkpoint"]["checkpoint_id"]

            # Cyclic place_relative -> structured ok=False error
            assert _payload(
                await client.call_tool(
                    "add_constraint",
                    {
                        "constraint_dict": {
                            "type": "place_relative",
                            "target_ref": "J1",
                            "anchor_ref": "R1",
                            "relation": "right_of",
                            "distance_mm": 2.0,
                        }
                    },
                )
            )["ok"] is True
            cyc_res = _payload(await client.call_tool("solve_placement", {}))
            assert cyc_res["ok"] is False
            assert cyc_res["errors"][0]["code"] == "PLACEMENT_CYCLE"

            # Roll back, shrink board too small -> COMPONENT_TOO_LARGE
            assert _payload(
                await client.call_tool("rollback_checkpoint", {"checkpoint_id": cp})
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "set_board_outline", {"width_mm": 4.0, "height_mm": 4.0}
                )
            )["ok"] is True
            small_res = _payload(await client.call_tool("export_kicad_pcb", {}))
            assert small_res["ok"] is False
            assert small_res["errors"][0]["code"] == "COMPONENT_TOO_LARGE"
            assert "J1" in small_res["errors"][0]["loc"]

    asyncio.run(run())


def test_mcp_drc_and_preview_loop_and_cli_not_found(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    from tests.test_verifier import _sample_drc_payload, _write_fake_kicad_cli

    async def run() -> None:
        server = create_mcp_server(tmp_path)
        async with Client(server) as client:
            assert _payload(
                await client.call_tool(
                    "create_project",
                    {"name": "mcp_verify_demo", "width_mm": 30.0, "height_mm": 20.0},
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "add_component",
                    {"part_id": "Header_1x02", "ref": "J1", "value": "5V_IN"},
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "add_component",
                    {"part_id": "R_0603", "ref": "R1", "value": "330"},
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "add_component",
                    {"part_id": "LED_0603", "ref": "D1", "value": "RED"},
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "connect_net",
                    {
                        "net_name": "VCC",
                        "connections": [{"ref": "J1", "pin": "1"}, {"ref": "R1", "pin": "1"}],
                    },
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "connect_net",
                    {
                        "net_name": "N_LED",
                        "connections": [{"ref": "R1", "pin": "2"}, {"ref": "D1", "pin": "1"}],
                    },
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "connect_net",
                    {
                        "net_name": "GND",
                        "connections": [{"ref": "D1", "pin": "2"}, {"ref": "J1", "pin": "2"}],
                    },
                )
            )["ok"] is True

            # Missing kicad-cli -> structured ok=False response
            monkeypatch.setenv("KICAD_CLI_PATH", str(tmp_path / "missing_kicad_cli"))
            missing = _payload(await client.call_tool("run_drc", {"auto_export": True}))
            assert missing["ok"] is False
            assert missing["errors"][0]["code"] == "KICAD_CLI_NOT_FOUND"

            # Working fake kicad-cli -> DRC & SVG preview loop succeeds
            fake_cli = _write_fake_kicad_cli(
                tmp_path / "fake_cli.py",
                mode="ok",
                drc_payload=_sample_drc_payload(include_errors=False),
            )
            monkeypatch.setenv("KICAD_CLI_PATH", str(fake_cli))

            drc = _payload(await client.call_tool("run_drc", {"auto_export": True}))
            assert drc["ok"] is True
            assert drc["data"]["passed"] is True
            assert drc["data"]["counts"]["errors"] == 0
            assert drc["data"]["counts"]["unconnected_items"] == 1
            assert (tmp_path / "mcp_verify_demo.kicad_pcb").is_file()

            prev = _payload(
                await client.call_tool(
                    "render_board_preview",
                    {"layers": ["F.Cu", "Edge.Cuts"], "auto_export": False},
                )
            )
            assert prev["ok"] is True
            assert prev["data"]["file_size_bytes"] > 0
            assert prev["data"]["layers"] == ["F.Cu", "Edge.Cuts"]
            assert Path(prev["data"]["output_path"]).is_file()

    asyncio.run(run())


def test_mcp_autoroute_and_manufacturing_package_e2e(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    from tests.test_manufacturing import _write_fake_gerber_cli
    from tests.test_router import _write_fake_freerouting

    async def run() -> None:
        server = create_mcp_server(tmp_path)
        async with Client(server) as client:
            assert _payload(
                await client.call_tool(
                    "create_project",
                    {"name": "router_demo", "width_mm": 30.0, "height_mm": 20.0},
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "add_component",
                    {"part_id": "Header_1x02", "ref": "J1", "value": "5V_IN"},
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "add_component",
                    {"part_id": "R_0603", "ref": "R1", "value": "330"},
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "add_component",
                    {"part_id": "LED_0603", "ref": "D1", "value": "RED"},
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "connect_net",
                    {
                        "net_name": "VCC",
                        "connections": [{"ref": "J1", "pin": "1"}, {"ref": "R1", "pin": "1"}],
                    },
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "connect_net",
                    {
                        "net_name": "N_LED",
                        "connections": [{"ref": "R1", "pin": "2"}, {"ref": "D1", "pin": "1"}],
                    },
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "connect_net",
                    {
                        "net_name": "GND",
                        "connections": [{"ref": "D1", "pin": "2"}, {"ref": "J1", "pin": "2"}],
                    },
                )
            )["ok"] is True

            # Missing freerouting -> structured ok=False
            monkeypatch.delenv("FREEROUTING_JAR", raising=False)
            monkeypatch.setenv("FREEROUTING_CMD", str(tmp_path / "no_freerouting"))
            miss_fr = _payload(await client.call_tool("autoroute_pcb", {"auto_export": True}))
            assert miss_fr["ok"] is False
            assert miss_fr["errors"][0]["code"] == "FREEROUTING_NOT_FOUND"

            # Working mock freerouting -> routed PCB parsed via parse_sexpr
            fake_fr = _write_fake_freerouting(tmp_path / "fake_fr.py", mode="ok")
            monkeypatch.setenv("FREEROUTING_CMD", str(fake_fr))
            routed = _payload(await client.call_tool("autoroute_pcb", {"auto_export": True}))
            assert routed["ok"] is True
            assert routed["data"]["segment_count"] == 4
            assert routed["data"]["via_count"] == 1
            routed_path = Path(routed["data"]["output_path"])
            assert routed_path.is_file()
            routed_ast = parse_sexpr(routed_path.read_text(encoding="utf-8"))
            assert len(_find_children(routed_ast, "segment")) == 4
            assert len(_find_children(routed_ast, "via")) == 1

            # Manufacturing without kicad-cli (include_gerbers=False)
            monkeypatch.setenv("KICAD_CLI_PATH", str(tmp_path / "no_kicad_cli"))
            bom_only = _payload(
                await client.call_tool(
                    "export_manufacturing_package",
                    {"include_gerbers": False},
                )
            )
            assert bom_only["ok"] is True
            assert bom_only["data"]["gerbers_zip"] is None
            assert Path(bom_only["data"]["bom"]["path"]).is_file()
            assert Path(bom_only["data"]["cpl"]["path"]).is_file()

            # Missing kicad-cli with include_gerbers=True -> structured error
            miss_kicad = _payload(
                await client.call_tool(
                    "export_manufacturing_package",
                    {"include_gerbers": True},
                )
            )
            assert miss_kicad["ok"] is False
            assert miss_kicad["errors"][0]["code"] == "KICAD_CLI_NOT_FOUND"

            # Full manufacturing package with mock kicad-cli
            fake_cli = _write_fake_gerber_cli(tmp_path / "fake_gerber_cli.py")
            monkeypatch.setenv("KICAD_CLI_PATH", str(fake_cli))
            full_pkg = _payload(
                await client.call_tool(
                    "export_manufacturing_package",
                    {"pcb_path": str(routed_path), "include_gerbers": True},
                )
            )
            assert full_pkg["ok"] is True
            assert full_pkg["data"]["gerbers_zip"]["file_size_bytes"] > 0
            assert Path(full_pkg["data"]["gerbers_zip"]["path"]).is_file()

    asyncio.run(run())


def test_mcp_custom_parts_and_erc_feedback(tmp_path: Path) -> None:
    import json

    from pcb_designer.catalog import CUSTOM_PARTS_FILENAME

    async def run() -> None:
        custom_payload = {
            "schema_version": "1.0",
            "parts": [
                {
                    "part_id": "Custom_LED_Big",
                    "category": "led",
                    "ref_prefix": "D",
                    "footprint": "Custom:LED_Big",
                    "default_value": "GREEN",
                    "pins": [
                        {"number": "1", "name": "Anode", "pin_type": "passive"},
                        {"number": "2", "name": "Cathode", "pin_type": "passive"},
                    ],
                    "courtyard_mm": {"width": 5.0, "height": 3.0},
                    "pads": [
                        {"number": "1", "x_mm": -1.5, "y_mm": 0.0, "width_mm": 1.2, "height_mm": 1.4, "pad_type": "smd", "shape": "roundrect"},
                        {"number": "2", "x_mm": 1.5, "y_mm": 0.0, "width_mm": 1.2, "height_mm": 1.4, "pad_type": "smd", "shape": "roundrect"},
                    ],
                }
            ],
        }
        (tmp_path / CUSTOM_PARTS_FILENAME).write_text(
            json.dumps(custom_payload), encoding="utf-8"
        )

        server = create_mcp_server(tmp_path)
        async with Client(server) as client:
            parts = _payload(await client.call_tool("list_catalog_parts", {}))
            assert parts["ok"] is True
            assert parts["data"]["count"] == 16
            assert any(p["part_id"] == "Custom_LED_Big" for p in parts["data"]["parts"])

            assert _payload(
                await client.call_tool(
                    "create_project",
                    {"name": "mcp_custom_demo", "width_mm": 30.0, "height_mm": 20.0},
                )
            )["ok"] is True
            assert _payload(
                await client.call_tool(
                    "add_component", {"part_id": "Custom_LED_Big", "ref": "D1"}
                )
            )["ok"] is True
            ldo = _payload(
                await client.call_tool(
                    "add_component", {"part_id": "SOT23_5_LDO", "ref": "U1"}
                )
            )
            assert ldo["ok"] is True
            assert ldo["summary"]["erc_warning_count"] == 1
            assert ldo["summary"]["erc_warnings"][0]["code"] == "ERC_FLOATING_INPUT"

            exported = _payload(await client.call_tool("export_kicad_pcb", {}))
            assert exported["ok"] is True
            ast = parse_sexpr(Path(exported["data"]["output_path"]).read_text(encoding="utf-8"))
            fps = _find_children(ast, "footprint")
            assert {fp[1] for fp in fps} == {"Custom:LED_Big", "Package_TO_SOT_SMD:SOT-23-5"}

    asyncio.run(run())




"""Unit tests for the deterministic relative placement solver."""

from __future__ import annotations

import pytest

from pcb_designer.catalog import PartCatalog
from pcb_designer.ir import (
    BoardSpec,
    KeepOutConstraint,
    Net,
    NetConnection,
    PlaceRelativeConstraint,
    ProjectIR,
)
from pcb_designer.solver import BoundingBox, PlacementError, PlacementSolver


def _make_led_circuit_ir(
    *,
    width_mm: float = 30.0,
    height_mm: float = 20.0,
    constraints: list | None = None,
) -> ProjectIR:
    catalog = PartCatalog()
    return ProjectIR(
        project_name="solver_led_demo",
        board=BoardSpec(width_mm=width_mm, height_mm=height_mm),
        components=[
            catalog.instantiate_component("Header_1x02", "J1", "5V_IN"),
            catalog.instantiate_component("R_0603", "R1", "330"),
            catalog.instantiate_component("LED_0603", "D1", "RED"),
        ],
        nets=[
            Net(name="VCC", connections=[NetConnection(ref="J1", pin="1"), NetConnection(ref="R1", pin="1")]),
            Net(name="N_LED", connections=[NetConnection(ref="R1", pin="2"), NetConnection(ref="D1", pin="1")]),
            Net(name="GND", connections=[NetConnection(ref="D1", pin="2"), NetConnection(ref="J1", pin="2")]),
        ],
        constraints=constraints or [],
    )


def test_solver_places_led_circuit_with_relative_aliases_and_keepout() -> None:
    constraints = [
        # Using "right" and "bottom" aliases normalized by PlaceRelativeConstraint
        PlaceRelativeConstraint(
            target_ref="R1",
            anchor_ref="J1",
            relation="right",  # type: ignore[arg-type]
            distance_mm=2.5,
        ),
        PlaceRelativeConstraint(
            target_ref="D1",
            anchor_ref="R1",
            relation="bottom",  # type: ignore[arg-type]
            distance_mm=2.0,
        ),
        KeepOutConstraint(
            x_mm=10.0,
            y_mm=6.0,
            width_mm=6.0,
            height_mm=6.0,
            layer="all",
            allowed_refs=["J1"],
        ),
    ]
    assert constraints[0].relation == "right_of"
    assert constraints[1].relation == "below"

    ir = _make_led_circuit_ir(constraints=constraints)
    solver = PlacementSolver()
    result = solver.solve(ir)

    assert set(result.placements.keys()) == {"J1", "R1", "D1"}

    # Board margin containment
    margin = result.board_margin_mm
    for placed in result.placements.values():
        box = placed.bbox()
        assert box.min_x >= margin - 1e-6
        assert box.max_x <= ir.board.width_mm - margin + 1e-6
        assert box.min_y >= margin - 1e-6
        assert box.max_y <= ir.board.height_mm - margin + 1e-6

    # Pairwise courtyard non-overlap with clearance
    items = list(result.placements.values())
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            assert not items[i].bbox().overlaps(
                items[j].bbox(), clearance=result.component_clearance_mm
            )

    # Keep-out avoided for non-allowed refs (J1 is allowed inside keep-out)
    ko_box = BoundingBox(min_x=10.0, min_y=6.0, max_x=16.0, max_y=12.0)
    assert not result.placements["R1"].bbox().overlaps(ko_box)
    assert not result.placements["D1"].bbox().overlaps(ko_box)

    # Relative directional relations satisfied
    assert result.placements["R1"].x_mm > result.placements["J1"].x_mm
    assert result.placements["D1"].y_mm > result.placements["R1"].y_mm


def test_solver_handles_xiao_module_and_near_constraint_deterministically() -> None:
    catalog = PartCatalog()
    ir = ProjectIR(
        project_name="xiao_demo",
        board=BoardSpec(width_mm=40.0, height_mm=30.0),
        components=[
            catalog.instantiate_component("XIAO_Module", "U1"),
            catalog.instantiate_component("C_0603", "C1", "100nF"),
            catalog.instantiate_component("R_0603", "R1", "330"),
            catalog.instantiate_component("LED_0603", "D1", "RED"),
        ],
        nets=[
            Net(name="3V3", connections=[NetConnection(ref="U1", pin="12"), NetConnection(ref="C1", pin="1")]),
            Net(
                name="GND",
                connections=[
                    NetConnection(ref="U1", pin="13"),
                    NetConnection(ref="C1", pin="2"),
                    NetConnection(ref="D1", pin="2"),
                ],
            ),
            Net(name="D0", connections=[NetConnection(ref="U1", pin="1"), NetConnection(ref="R1", pin="1")]),
            Net(name="N_LED", connections=[NetConnection(ref="R1", pin="2"), NetConnection(ref="D1", pin="1")]),
        ],
        constraints=[
            PlaceRelativeConstraint(
                target_ref="C1", anchor_ref="U1", relation="near", distance_mm=1.5
            ),
            PlaceRelativeConstraint(
                target_ref="R1", anchor_ref="U1", relation="left", distance_mm=2.0  # type: ignore[arg-type]
            ),
            PlaceRelativeConstraint(
                target_ref="D1", anchor_ref="R1", relation="top", distance_mm=2.0  # type: ignore[arg-type]
            ),
        ],
    )

    solver = PlacementSolver()
    res1 = solver.solve(ir)
    res2 = solver.solve(ir)
    assert res1 == res2
    assert res1.placements["R1"].x_mm < res1.placements["U1"].x_mm
    assert res1.placements["D1"].y_mm < res1.placements["R1"].y_mm


def test_solver_rejects_two_and_three_node_cycles() -> None:
    solver = PlacementSolver()

    ir_2cycle = _make_led_circuit_ir(
        constraints=[
            PlaceRelativeConstraint(target_ref="R1", anchor_ref="J1", relation="right_of", distance_mm=2.0),
            PlaceRelativeConstraint(target_ref="J1", anchor_ref="R1", relation="right_of", distance_mm=2.0),
        ]
    )
    with pytest.raises(PlacementError) as exc2:
        solver.solve(ir_2cycle)
    assert exc2.value.code == "PLACEMENT_CYCLE"
    assert set(exc2.value.refs) == {"J1", "R1"}

    ir_3cycle = _make_led_circuit_ir(
        constraints=[
            PlaceRelativeConstraint(target_ref="R1", anchor_ref="J1", relation="near", distance_mm=2.0),
            PlaceRelativeConstraint(target_ref="D1", anchor_ref="R1", relation="near", distance_mm=2.0),
            PlaceRelativeConstraint(target_ref="J1", anchor_ref="D1", relation="near", distance_mm=2.0),
        ]
    )
    with pytest.raises(PlacementError) as exc3:
        solver.solve(ir_3cycle)
    assert exc3.value.code == "PLACEMENT_CYCLE"
    assert set(exc3.value.refs) == {"J1", "R1", "D1"}


def test_solver_rejects_contradictory_axis_constraints() -> None:
    ir = _make_led_circuit_ir(
        constraints=[
            PlaceRelativeConstraint(target_ref="R1", anchor_ref="J1", relation="left", distance_mm=2.0),  # type: ignore[arg-type]
            PlaceRelativeConstraint(target_ref="R1", anchor_ref="J1", relation="right", distance_mm=2.0),  # type: ignore[arg-type]
        ]
    )
    with pytest.raises(PlacementError) as exc_info:
        PlacementSolver().solve(ir)
    assert exc_info.value.code == "PLACEMENT_CYCLE"
    assert "J1" in exc_info.value.refs and "R1" in exc_info.value.refs


def test_solver_rejects_component_too_large_for_board() -> None:
    catalog = PartCatalog()
    ir = ProjectIR(
        project_name="too_small",
        board=BoardSpec(width_mm=10.0, height_mm=10.0),
        components=[catalog.instantiate_component("XIAO_Module", "U1")],
        nets=[],
        constraints=[],
    )
    with pytest.raises(PlacementError) as exc_info:
        PlacementSolver().solve(ir)
    assert exc_info.value.code == "COMPONENT_TOO_LARGE"
    assert exc_info.value.refs == ["U1"]


def test_solver_rejects_overcrowded_unfeasible_board() -> None:
    # Single header (2.6x5.1) fits in 6.5x6.5 usable area (5.5x5.5),
    # and single 0603 (2.96x1.46) fits, but 4 parts cannot all fit without overlap.
    catalog = PartCatalog()
    ir = ProjectIR(
        project_name="overcrowded",
        board=BoardSpec(width_mm=6.5, height_mm=6.5),
        components=[
            catalog.instantiate_component("Header_1x02", "J1"),
            catalog.instantiate_component("R_0603", "R1"),
            catalog.instantiate_component("R_0603", "R2"),
            catalog.instantiate_component("LED_0603", "D1"),
        ],
        nets=[],
        constraints=[],
    )
    with pytest.raises(PlacementError) as exc_info:
        PlacementSolver().solve(ir)
    assert exc_info.value.code == "UNFEASIBLE_PLACEMENT"
    assert len(exc_info.value.refs) == 1

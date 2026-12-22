"""Unit tests for Phase 1 IR schema and cross-validation rules."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from pcb_designer.ir import (
    BoardSpec,
    Component,
    KeepOutConstraint,
    Net,
    NetConnection,
    PinSpec,
    PlaceRelativeConstraint,
    ProjectIR,
    TraceWidthConstraint,
    format_validation_error,
)


def make_led_power_ir() -> ProjectIR:
    """Create a valid minimal LED + resistor + power connector IR."""
    return ProjectIR(
        project_name="led_indicator",
        board=BoardSpec(width_mm=30.0, height_mm=20.0),
        components=[
            Component(
                ref="J1",
                part_id="CONN_2PIN_5V",
                footprint="Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical",
                value="5V_IN",
                pins=[
                    PinSpec(number="1", name="VCC", pin_type="power_out"),
                    PinSpec(number="2", name="GND", pin_type="power_out"),
                ],
                description="5V power input header",
            ),
            Component(
                ref="R1",
                part_id="RES_0603_330",
                footprint="Resistor_SMD:R_0603_1608Metric",
                value="330",
                pins=[
                    PinSpec(number="1", name="1", pin_type="passive"),
                    PinSpec(number="2", name="2", pin_type="passive"),
                ],
            ),
            Component(
                ref="D1",
                part_id="LED_0603_RED",
                footprint="LED_SMD:LED_0603_1608Metric",
                value="RED",
                pins=[
                    PinSpec(number="1", name="A", pin_type="passive"),
                    PinSpec(number="2", name="K", pin_type="passive"),
                ],
            ),
        ],
        nets=[
            Net(
                name="VCC",
                connections=[
                    NetConnection(ref="J1", pin="1"),
                    NetConnection(ref="R1", pin="1"),
                ],
            ),
            Net(
                name="N_LED",
                connections=[
                    NetConnection(ref="R1", pin="2"),
                    NetConnection(ref="D1", pin="1"),
                ],
            ),
            Net(
                name="GND",
                connections=[
                    NetConnection(ref="D1", pin="2"),
                    NetConnection(ref="J1", pin="2"),
                ],
            ),
        ],
        constraints=[
            PlaceRelativeConstraint(
                target_ref="R1",
                anchor_ref="J1",
                relation="right_of",
                distance_mm=4.0,
            ),
            PlaceRelativeConstraint(
                target_ref="D1",
                anchor_ref="R1",
                relation="right_of",
                distance_mm=3.0,
            ),
            KeepOutConstraint(
                x_mm=0.0,
                y_mm=0.0,
                width_mm=3.0,
                height_mm=3.0,
                layer="all",
                allowed_refs=["J1"],
            ),
            TraceWidthConstraint(
                net="VCC",
                width_mm=0.4,
                clearance_mm=0.2,
            ),
        ],
    )


def test_valid_led_power_ir_round_trip() -> None:
    ir = make_led_power_ir()
    assert ir.board.layers == 2
    assert ir.schema_version == "1.0"
    assert len(ir.components) == 3
    assert len(ir.nets) == 3
    assert len(ir.constraints) == 4

    serialized = ir.model_dump_json(indent=2)
    restored = ProjectIR.model_validate_json(serialized)
    assert restored == ir


def test_duplicate_component_ref_rejected() -> None:
    data = make_led_power_ir().model_dump()
    dup_component = dict(data["components"][1])
    data["components"].append(dup_component)

    with pytest.raises(ValidationError) as exc_info:
        ProjectIR.model_validate(data)
    assert "Duplicate component ref(s): 'R1'" in str(exc_info.value)


def test_duplicate_pin_number_in_component_rejected() -> None:
    with pytest.raises(ValidationError) as exc_info:
        Component(
            ref="R9",
            part_id="RES_BAD",
            footprint="Resistor_SMD:R_0603_1608Metric",
            value="1k",
            pins=[
                PinSpec(number="1", name="A", pin_type="passive"),
                PinSpec(number="1", name="B", pin_type="passive"),
            ],
        )
    assert "duplicate pin number(s): '1'" in str(exc_info.value)


def test_net_undefined_ref_rejected() -> None:
    data = make_led_power_ir().model_dump()
    data["nets"][0]["connections"].append({"ref": "U99", "pin": "1"})

    with pytest.raises(ValidationError) as exc_info:
        ProjectIR.model_validate(data)
    assert "undefined component ref 'U99'" in str(exc_info.value)


def test_net_undefined_pin_rejected_with_valid_pins() -> None:
    data = make_led_power_ir().model_dump()
    data["nets"][1]["connections"][1]["pin"] = "3"

    with pytest.raises(ValidationError) as exc_info:
        ProjectIR.model_validate(data)
    msg = str(exc_info.value)
    assert "undefined pin '3'" in msg
    assert "component 'D1'" in msg
    assert "valid pins: 1, 2" in msg


def test_duplicate_net_name_rejected() -> None:
    data = make_led_power_ir().model_dump()
    data["nets"].append({"name": "VCC", "connections": []})

    with pytest.raises(ValidationError) as exc_info:
        ProjectIR.model_validate(data)
    assert "Duplicate net name(s): 'VCC'" in str(exc_info.value)


def test_pin_duplicated_in_same_net_rejected() -> None:
    data = make_led_power_ir().model_dump()
    data["nets"][0]["connections"].append({"ref": "R1", "pin": "1"})

    with pytest.raises(ValidationError) as exc_info:
        ProjectIR.model_validate(data)
    assert "Pin 'R1.1' is connected more than once in net 'VCC'" in str(exc_info.value)


def test_pin_shorted_across_two_nets_rejected() -> None:
    data = make_led_power_ir().model_dump()
    data["nets"][2]["connections"].append({"ref": "R1", "pin": "1"})

    with pytest.raises(ValidationError) as exc_info:
        ProjectIR.model_validate(data)
    msg = str(exc_info.value)
    assert "Pin 'R1.1' is already assigned to net 'VCC'" in msg
    assert "net 'GND'" in msg


def test_constraint_place_relative_undefined_ref_rejected() -> None:
    data = make_led_power_ir().model_dump()
    data["constraints"].append(
        {
            "type": "place_relative",
            "target_ref": "C99",
            "anchor_ref": "R1",
            "relation": "near",
            "distance_mm": 2.0,
        }
    )

    with pytest.raises(ValidationError) as exc_info:
        ProjectIR.model_validate(data)
    assert "undefined component ref 'C99'" in str(exc_info.value)


def test_constraint_keep_out_undefined_allowed_ref_rejected() -> None:
    data = make_led_power_ir().model_dump()
    data["constraints"].append(
        {
            "type": "keep_out",
            "x_mm": 5.0,
            "y_mm": 5.0,
            "width_mm": 4.0,
            "height_mm": 4.0,
            "layer": "top",
            "allowed_refs": ["H1"],
        }
    )

    with pytest.raises(ValidationError) as exc_info:
        ProjectIR.model_validate(data)
    assert "undefined component ref 'H1'" in str(exc_info.value)


def test_constraint_trace_width_undefined_net_rejected() -> None:
    data = make_led_power_ir().model_dump()
    data["constraints"].append(
        {
            "type": "trace_width",
            "net": "USB_DP",
            "width_mm": 0.25,
        }
    )

    with pytest.raises(ValidationError) as exc_info:
        ProjectIR.model_validate(data)
    assert "undefined net 'USB_DP'" in str(exc_info.value)


def test_place_relative_self_reference_rejected() -> None:
    with pytest.raises(ValidationError) as exc_info:
        PlaceRelativeConstraint(
            target_ref="R1",
            anchor_ref="R1",
            relation="above",
            distance_mm=2.0,
        )
    assert "same component" in str(exc_info.value)


@pytest.mark.parametrize("width,height", [(0.0, 20.0), (-5.0, 20.0), (30.0, 0.0), (30.0, -1.0)])
def test_invalid_board_dimensions_rejected(width: float, height: float) -> None:
    with pytest.raises(ValidationError):
        BoardSpec(width_mm=width, height_mm=height)


@pytest.mark.parametrize("layers", [0, -2, 3, 5, 34])
def test_invalid_layer_count_rejected(layers: int) -> None:
    with pytest.raises(ValidationError):
        BoardSpec(width_mm=30.0, height_mm=20.0, layers=layers)


def test_extra_fields_forbidden() -> None:
    data = make_led_power_ir().model_dump()
    data["components"][0]["x"] = 10.0
    data["components"][0]["y"] = 15.0

    with pytest.raises(ValidationError) as exc_info:
        ProjectIR.model_validate(data)

    formatted = format_validation_error(exc_info.value)
    assert len(formatted) == 2
    assert {item["type"] for item in formatted} == {"extra_forbidden"}
    assert {item["loc"] for item in formatted} == {"components.0.x", "components.0.y"}

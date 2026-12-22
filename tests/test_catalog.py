"""Unit tests for the bundled parts catalog and loader."""

from __future__ import annotations

import pytest

from pcb_designer.catalog import (
    PartCatalog,
    UnknownPartIdError,
    list_catalog_parts,
)


EXPECTED_PART_IDS = {"R_0603", "C_0603", "LED_0603", "Header_1x02", "XIAO_Module"}


def test_default_catalog_contains_required_parts() -> None:
    catalog = PartCatalog()
    parts = {part.part_id: part for part in catalog.list_parts()}
    assert EXPECTED_PART_IDS.issubset(parts.keys())
    assert len(parts) == 5

    assert [p.number for p in parts["R_0603"].pins] == ["1", "2"]
    assert [p.number for p in parts["C_0603"].pins] == ["1", "2"]
    assert [(p.number, p.name) for p in parts["LED_0603"].pins] == [
        ("1", "Anode"),
        ("2", "Cathode"),
    ]
    assert [p.number for p in parts["Header_1x02"].pins] == ["1", "2"]

    xiao_pins = {p.number: (p.name, p.pin_type) for p in parts["XIAO_Module"].pins}
    assert len(xiao_pins) == 14
    assert xiao_pins["1"] == ("D0_A0", "bidirectional")
    assert xiao_pins["12"] == ("3V3", "power_out")
    assert xiao_pins["13"] == ("GND", "power_in")
    assert xiao_pins["14"] == ("5V", "power_in")


def test_list_catalog_parts_returns_serializable_dicts() -> None:
    items = list_catalog_parts()
    assert {item["part_id"] for item in items} == EXPECTED_PART_IDS
    for item in items:
        assert "footprint" in item
        assert "default_value" in item
        assert "pins" in item and len(item["pins"]) >= 2


def test_instantiate_component_default_and_custom_value() -> None:
    catalog = PartCatalog()

    r_default = catalog.instantiate_component("R_0603", "R1")
    assert r_default.ref == "R1"
    assert r_default.part_id == "R_0603"
    assert r_default.value == "1k"
    assert r_default.footprint == "Resistor_SMD:R_0603_1608Metric"
    assert [p.number for p in r_default.pins] == ["1", "2"]

    r_custom = catalog.instantiate_component("R_0603", "R2", value="330")
    assert r_custom.value == "330"

    # Mutating instantiated pins must not mutate catalog template
    r_default.pins[0].name = "MUTATED"
    assert catalog.get_part("R_0603").pins[0].name == "1"


def test_unknown_part_id_raises_with_available_ids() -> None:
    catalog = PartCatalog()
    with pytest.raises(UnknownPartIdError) as exc_info:
        catalog.instantiate_component("UNKNOWN_IC", "U1")
    msg = str(exc_info.value)
    assert "UNKNOWN_IC" in msg
    assert "R_0603" in msg
    assert "XIAO_Module" in msg


def test_all_catalog_parts_have_valid_courtyard_and_pads() -> None:
    catalog = PartCatalog()
    for part in catalog.list_parts():
        assert part.courtyard_mm.width > 0
        assert part.courtyard_mm.height > 0
        pin_numbers = {p.number for p in part.pins}
        pad_numbers = {p.number for p in part.pads}
        assert pin_numbers == pad_numbers

        half_w = part.courtyard_mm.width / 2.0
        half_h = part.courtyard_mm.height / 2.0
        for pad in part.pads:
            assert pad.x_mm - pad.width_mm / 2.0 >= -half_w - 1e-6
            assert pad.x_mm + pad.width_mm / 2.0 <= half_w + 1e-6
            assert pad.y_mm - pad.height_mm / 2.0 >= -half_h - 1e-6
            assert pad.y_mm + pad.height_mm / 2.0 <= half_h + 1e-6
            if pad.pad_type == "thru_hole":
                assert pad.drill_mm is not None
                assert 0 < pad.drill_mm < min(pad.width_mm, pad.height_mm)
            else:
                assert pad.drill_mm is None


def test_catalog_part_rejects_invalid_physical_geometry() -> None:
    from pydantic import ValidationError

    from pcb_designer.catalog import CatalogPart, CourtyardSpec, PadSpec
    from pcb_designer.ir import PinSpec

    # Pin/pad number mismatch
    with pytest.raises(ValidationError):
        CatalogPart(
            part_id="BAD_PIN_PAD",
            category="test",
            ref_prefix="U",
            footprint="Test:Bad",
            pins=[PinSpec(number="1", name="1"), PinSpec(number="2", name="2")],
            courtyard_mm=CourtyardSpec(width=4.0, height=2.0),
            pads=[PadSpec(number="1", x_mm=-0.8, y_mm=0.0, width_mm=0.8, height_mm=0.9)],
        )

    # thru_hole missing drill_mm
    with pytest.raises(ValidationError):
        PadSpec(
            number="1",
            x_mm=0.0,
            y_mm=0.0,
            width_mm=1.7,
            height_mm=1.7,
            pad_type="thru_hole",
            shape="circle",
        )

    # smd must not specify drill_mm
    with pytest.raises(ValidationError):
        PadSpec(
            number="1",
            x_mm=0.0,
            y_mm=0.0,
            width_mm=0.8,
            height_mm=0.95,
            pad_type="smd",
            shape="roundrect",
            drill_mm=0.3,
        )

    # Pad protruding outside courtyard
    with pytest.raises(ValidationError):
        CatalogPart(
            part_id="BAD_CRTYD",
            category="test",
            ref_prefix="R",
            footprint="Test:Overflow",
            pins=[PinSpec(number="1", name="1")],
            courtyard_mm=CourtyardSpec(width=1.0, height=1.0),
            pads=[PadSpec(number="1", x_mm=0.5, y_mm=0.0, width_mm=0.8, height_mm=0.8)],
        )


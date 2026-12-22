"""Pydantic v2 schema definitions and cross-validation for project_ir.json."""

from __future__ import annotations

from collections import Counter
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .constraints import Constraint

PinType = Literal[
    "passive",
    "power_in",
    "power_out",
    "input",
    "output",
    "bidirectional",
    "unspecified",
]


class StrictModel(BaseModel):
    """Strict base model rejecting unknown fields and trimming surrounding whitespace."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class BoardSpec(StrictModel):
    """Board physical outline and layer count specification."""

    width_mm: float = Field(..., gt=0)
    height_mm: float = Field(..., gt=0)
    layers: int = Field(default=2)

    @field_validator("layers")
    @classmethod
    def validate_layers(cls, value: int) -> int:
        if value == 1 or (2 <= value <= 32 and value % 2 == 0):
            return value
        raise ValueError(
            f"Invalid layer count {value}; must be 1 or an even integer between 2 and 32"
        )


class PinSpec(StrictModel):
    """Logical and physical pin specification on a component."""

    number: str = Field(..., min_length=1)
    name: str = Field(default="")
    pin_type: PinType = Field(default="unspecified")


class Component(StrictModel):
    """Component instance declared in the IR without direct physical coordinates."""

    ref: str = Field(..., min_length=1)
    part_id: str = Field(..., min_length=1)
    footprint: str = Field(..., min_length=1)
    value: str = Field(default="")
    pins: list[PinSpec] = Field(..., min_length=1)
    description: str | None = Field(default=None)

    @model_validator(mode="after")
    def validate_unique_pins(self) -> Component:
        counts = Counter(pin.number for pin in self.pins)
        duplicates = sorted(num for num, count in counts.items() if count > 1)
        if duplicates:
            dup_str = ", ".join(repr(num) for num in duplicates)
            raise ValueError(
                f"Component '{self.ref}' has duplicate pin number(s): {dup_str}"
            )
        return self


class NetConnection(StrictModel):
    """Reference to a single pin on a component belonging to a net."""

    ref: str = Field(..., min_length=1)
    pin: str = Field(..., min_length=1)


class Net(StrictModel):
    """Electrical net connecting component pins."""

    name: str = Field(..., min_length=1)
    connections: list[NetConnection] = Field(default_factory=list)


class ProjectIR(StrictModel):
    """Root intermediate representation stored in project_ir.json."""

    schema_version: str = Field(default="1.0", min_length=1)
    project_name: str = Field(..., min_length=1)
    board: BoardSpec
    components: list[Component] = Field(default_factory=list)
    nets: list[Net] = Field(default_factory=list)
    constraints: list[Constraint] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_cross_references(self) -> ProjectIR:
        # 1. Duplicate component refs
        ref_counts = Counter(comp.ref for comp in self.components)
        dup_refs = sorted(ref for ref, count in ref_counts.items() if count > 1)
        if dup_refs:
            dup_str = ", ".join(repr(ref) for ref in dup_refs)
            raise ValueError(f"Duplicate component ref(s): {dup_str}")

        # 2. Build component -> valid pin number lookup
        comp_pins: dict[str, set[str]] = {
            comp.ref: {pin.number for pin in comp.pins} for comp in self.components
        }

        # 3. Duplicate net names
        net_counts = Counter(net.name for net in self.nets)
        dup_nets = sorted(name for name, count in net_counts.items() if count > 1)
        if dup_nets:
            dup_str = ", ".join(repr(name) for name in dup_nets)
            raise ValueError(f"Duplicate net name(s): {dup_str}")

        net_names = set(net_counts.keys())

        # 4. Validate net connections and prevent duplicate/shorted pin assignments
        assigned_pins: dict[tuple[str, str], str] = {}
        for net in self.nets:
            for conn in net.connections:
                if conn.ref not in comp_pins:
                    raise ValueError(
                        f"Net '{net.name}' references undefined component ref '{conn.ref}'"
                    )
                valid_pins = comp_pins[conn.ref]
                if conn.pin not in valid_pins:
                    sorted_pins = ", ".join(sorted(valid_pins))
                    raise ValueError(
                        f"Net '{net.name}' references undefined pin '{conn.pin}' "
                        f"on component '{conn.ref}' (valid pins: {sorted_pins})"
                    )
                pin_key = (conn.ref, conn.pin)
                if pin_key in assigned_pins:
                    prev_net = assigned_pins[pin_key]
                    if prev_net == net.name:
                        raise ValueError(
                            f"Pin '{conn.ref}.{conn.pin}' is connected more than once "
                            f"in net '{net.name}'"
                        )
                    raise ValueError(
                        f"Pin '{conn.ref}.{conn.pin}' is already assigned to net "
                        f"'{prev_net}' and cannot also be connected to net '{net.name}'"
                    )
                assigned_pins[pin_key] = net.name

        # 5. Validate constraint references via BaseConstraint hooks
        for idx, constraint in enumerate(self.constraints):
            for ref in sorted(constraint.referenced_refs()):
                if ref not in comp_pins:
                    raise ValueError(
                        f"Constraint[{idx}] (type='{constraint.type}') references "
                        f"undefined component ref '{ref}'"
                    )
            for net_name in sorted(constraint.referenced_nets()):
                if net_name not in net_names:
                    raise ValueError(
                        f"Constraint[{idx}] (type='{constraint.type}') references "
                        f"undefined net '{net_name}'"
                    )

        return self


def format_validation_error(exc: ValidationError) -> list[dict[str, Any]]:
    """Convert a Pydantic ValidationError into concise structured error items."""
    return [
        {
            "loc": ".".join(str(part) for part in err["loc"]),
            "msg": err["msg"],
            "type": err["type"],
        }
        for err in exc.errors()
    ]

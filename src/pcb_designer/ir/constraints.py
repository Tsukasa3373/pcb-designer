"""Extensible placement and routing constraint models for PCB IR."""

from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class BaseConstraint(BaseModel):
    """Base class for all IR constraints with reference extraction hooks."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    def referenced_refs(self) -> set[str]:
        """Return component reference designators referenced by this constraint."""
        return set()

    def referenced_nets(self) -> set[str]:
        """Return net names referenced by this constraint."""
        return set()


class PlaceRelativeConstraint(BaseConstraint):
    """Constrain a target component to be placed relative to an anchor component."""

    type: Literal["place_relative"] = "place_relative"
    target_ref: str = Field(..., min_length=1)
    anchor_ref: str = Field(..., min_length=1)
    relation: Literal["left_of", "right_of", "above", "below", "near"]
    distance_mm: float = Field(default=2.0, gt=0)

    @field_validator("relation", mode="before")
    @classmethod
    def normalize_relation_alias(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            aliases = {
                "left": "left_of",
                "right": "right_of",
                "top": "above",
                "bottom": "below",
            }
            return aliases.get(stripped, stripped)
        return value

    @model_validator(mode="after")
    def validate_distinct_refs(self) -> PlaceRelativeConstraint:
        if self.target_ref == self.anchor_ref:
            raise ValueError(
                f"place_relative constraint cannot reference the same component "
                f"for target_ref and anchor_ref ('{self.target_ref}')"
            )
        return self

    def referenced_refs(self) -> set[str]:
        return {self.target_ref, self.anchor_ref}


class KeepOutConstraint(BaseConstraint):
    """Rectangular keep-out region on the board."""

    type: Literal["keep_out"] = "keep_out"
    x_mm: float = Field(..., ge=0)
    y_mm: float = Field(..., ge=0)
    width_mm: float = Field(..., gt=0)
    height_mm: float = Field(..., gt=0)
    layer: Literal["all", "top", "bottom"] = "all"
    allowed_refs: list[str] = Field(default_factory=list)

    @field_validator("allowed_refs")
    @classmethod
    def validate_allowed_refs(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for idx, ref in enumerate(value):
            stripped = ref.strip()
            if not stripped:
                raise ValueError(
                    f"keep_out allowed_refs[{idx}] must be a non-empty string"
                )
            cleaned.append(stripped)
        return cleaned

    def referenced_refs(self) -> set[str]:
        return set(self.allowed_refs)


class TraceWidthConstraint(BaseConstraint):
    """Routing trace width and optional clearance constraint for a net."""

    type: Literal["trace_width"] = "trace_width"
    net: str = Field(..., min_length=1)
    width_mm: float = Field(..., gt=0)
    clearance_mm: float | None = Field(default=None, gt=0)

    def referenced_nets(self) -> set[str]:
        return {self.net}


Constraint = Annotated[
    Union[
        PlaceRelativeConstraint,
        KeepOutConstraint,
        TraceWidthConstraint,
    ],
    Field(discriminator="type"),
]

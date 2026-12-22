"""Validated parts catalog loader and component instantiation."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, ValidationError, model_validator

from pcb_designer.ir.schema import Component, PinSpec, StrictModel

DEFAULT_CATALOG_PATH = Path(__file__).with_name("parts_catalog.json")
CUSTOM_PARTS_FILENAME = "custom_parts.json"

_GEOM_EPS = 1e-6


class CatalogError(Exception):
    """Base error for parts catalog operations."""


class UnknownPartIdError(CatalogError):
    """Raised when a requested part_id does not exist in the catalog."""


class InvalidCatalogError(CatalogError):
    """Raised when a custom parts catalog file cannot be read or validated."""


class CourtyardSpec(StrictModel):
    """Component courtyard bounding box dimensions centered at (0, 0)."""

    width: float = Field(..., gt=0)
    height: float = Field(..., gt=0)


class PadSpec(StrictModel):
    """Physical pad geometry relative to footprint origin (0, 0)."""

    number: str = Field(..., min_length=1)
    x_mm: float
    y_mm: float
    width_mm: float = Field(..., gt=0)
    height_mm: float = Field(..., gt=0)
    pad_type: Literal["smd", "thru_hole"] = "smd"
    shape: Literal["rect", "roundrect", "circle", "oval"] = "rect"
    drill_mm: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_drill(self) -> PadSpec:
        if self.pad_type == "thru_hole":
            if self.drill_mm is None:
                raise ValueError(
                    f"thru_hole pad '{self.number}' must specify drill_mm"
                )
            min_dim = min(self.width_mm, self.height_mm)
            if self.drill_mm >= min_dim:
                raise ValueError(
                    f"thru_hole pad '{self.number}' drill_mm ({self.drill_mm}) must be "
                    f"smaller than min(width_mm, height_mm) ({min_dim})"
                )
        elif self.drill_mm is not None:
            raise ValueError(
                f"smd pad '{self.number}' must not specify drill_mm"
            )
        return self


class CatalogPart(StrictModel):
    """Reusable component template stored in parts_catalog.json."""

    part_id: str = Field(..., min_length=1)
    category: str = Field(..., min_length=1)
    ref_prefix: str = Field(..., min_length=1)
    footprint: str = Field(..., min_length=1)
    default_value: str = Field(default="")
    description: str = Field(default="")
    pins: list[PinSpec] = Field(..., min_length=1)
    courtyard_mm: CourtyardSpec
    pads: list[PadSpec] = Field(..., min_length=1)

    @model_validator(mode="after")
    def validate_pins_and_geometry(self) -> CatalogPart:
        pin_counts = Counter(pin.number for pin in self.pins)
        dup_pins = sorted(num for num, count in pin_counts.items() if count > 1)
        if dup_pins:
            dup_str = ", ".join(repr(num) for num in dup_pins)
            raise ValueError(
                f"Catalog part '{self.part_id}' has duplicate pin number(s): {dup_str}"
            )

        pad_counts = Counter(pad.number for pad in self.pads)
        dup_pads = sorted(num for num, count in pad_counts.items() if count > 1)
        if dup_pads:
            dup_str = ", ".join(repr(num) for num in dup_pads)
            raise ValueError(
                f"Catalog part '{self.part_id}' has duplicate pad number(s): {dup_str}"
            )

        pin_set = set(pin_counts.keys())
        pad_set = set(pad_counts.keys())
        if pin_set != pad_set:
            missing_pads = sorted(pin_set - pad_set)
            extra_pads = sorted(pad_set - pin_set)
            raise ValueError(
                f"Catalog part '{self.part_id}' pin/pad mismatch: "
                f"missing pads={missing_pads}, extra pads={extra_pads}"
            )

        half_w = self.courtyard_mm.width / 2.0
        half_h = self.courtyard_mm.height / 2.0
        for pad in self.pads:
            min_x = pad.x_mm - pad.width_mm / 2.0
            max_x = pad.x_mm + pad.width_mm / 2.0
            min_y = pad.y_mm - pad.height_mm / 2.0
            max_y = pad.y_mm + pad.height_mm / 2.0
            if (
                min_x < -half_w - _GEOM_EPS
                or max_x > half_w + _GEOM_EPS
                or min_y < -half_h - _GEOM_EPS
                or max_y > half_h + _GEOM_EPS
            ):
                raise ValueError(
                    f"Catalog part '{self.part_id}' pad '{pad.number}' "
                    f"extends outside courtyard_mm ({self.courtyard_mm.width}x{self.courtyard_mm.height})"
                )

        return self


class CatalogFile(StrictModel):
    """Root schema for parts_catalog.json."""

    schema_version: str = Field(default="1.0", min_length=1)
    parts: list[CatalogPart] = Field(..., min_length=1)

    @model_validator(mode="after")
    def validate_unique_part_ids(self) -> CatalogFile:
        counts = Counter(part.part_id for part in self.parts)
        duplicates = sorted(pid for pid, count in counts.items() if count > 1)
        if duplicates:
            dup_str = ", ".join(repr(pid) for pid in duplicates)
            raise ValueError(f"Duplicate part_id(s) in catalog: {dup_str}")
        return self


class PartCatalog:
    """In-memory access to validated built-in and optional custom catalog parts."""

    def __init__(
        self,
        catalog_path: Path | str | None = None,
        custom_catalog_path: Path | str | None = None,
        *,
        defer_custom_load: bool = False,
    ) -> None:
        self.catalog_path = (
            Path(catalog_path) if catalog_path is not None else DEFAULT_CATALOG_PATH
        )
        raw_json = self.catalog_path.read_text(encoding="utf-8")
        catalog_file = CatalogFile.model_validate_json(raw_json)
        self.schema_version = catalog_file.schema_version
        self._base_parts: dict[str, CatalogPart] = {
            part.part_id: part for part in catalog_file.parts
        }
        self.custom_catalog_path: Path | None = (
            Path(custom_catalog_path) if custom_catalog_path is not None else None
        )
        self._custom_signature: tuple[bool, int, int] | None = None
        self._parts: dict[str, CatalogPart] = dict(self._base_parts)

        if not defer_custom_load:
            self._refresh_if_needed()

    def _refresh_if_needed(self) -> None:
        if self.custom_catalog_path is None:
            return

        if not self.custom_catalog_path.exists():
            sig = (False, 0, 0)
            if sig != self._custom_signature:
                self._parts = dict(self._base_parts)
                self._custom_signature = sig
            return

        try:
            stat = self.custom_catalog_path.stat()
            sig = (True, stat.st_mtime_ns, stat.st_size)
        except OSError as exc:
            raise InvalidCatalogError(
                f"Invalid custom parts catalog '{self.custom_catalog_path}': {exc}"
            ) from exc

        if sig == self._custom_signature:
            return

        try:
            raw_custom = self.custom_catalog_path.read_text(encoding="utf-8")
            custom_file = CatalogFile.model_validate_json(raw_custom)
        except (ValidationError, ValueError, OSError) as exc:
            raise InvalidCatalogError(
                f"Invalid custom parts catalog '{self.custom_catalog_path}': {exc}"
            ) from exc

        merged = dict(self._base_parts)
        for part in custom_file.parts:
            merged[part.part_id] = part
        self._parts = merged
        self._custom_signature = sig

    def list_parts(self) -> list[CatalogPart]:
        """Return all catalog parts in definition order."""
        self._refresh_if_needed()
        return list(self._parts.values())

    def part_ids(self) -> list[str]:
        """Return all available part_id strings."""
        self._refresh_if_needed()
        return list(self._parts.keys())

    def get_part(self, part_id: str) -> CatalogPart:
        """Fetch a catalog part by ID or raise UnknownPartIdError."""
        self._refresh_if_needed()
        key = part_id.strip()
        if key not in self._parts:
            available = ", ".join(self._parts.keys())
            raise UnknownPartIdError(
                f"Unknown part_id '{key}'. Available part_ids: {available}"
            )
        return self._parts[key]

    def resolve_component_part(self, component: Component) -> CatalogPart:
        """Resolve physical catalog geometry for an IR Component."""
        self._refresh_if_needed()
        if component.part_id in self._parts:
            return self._parts[component.part_id]

        comp_pin_set = {pin.number for pin in component.pins}
        for part in self._parts.values():
            if (
                part.footprint == component.footprint
                and {pin.number for pin in part.pins} == comp_pin_set
            ):
                return part

        raise UnknownPartIdError(
            f"No physical footprint geometry in catalog for component '{component.ref}' "
            f"(part_id='{component.part_id}', footprint='{component.footprint}')"
        )

    def instantiate_component(
        self,
        part_id: str,
        ref: str,
        value: str | None = None,
    ) -> Component:
        """Expand a catalog entry into a validated IR Component instance."""
        part = self.get_part(part_id)
        resolved_value = part.default_value if value is None else value
        return Component(
            ref=ref,
            part_id=part.part_id,
            footprint=part.footprint,
            value=resolved_value,
            pins=[pin.model_copy(deep=True) for pin in part.pins],
            description=part.description or None,
        )


def list_catalog_parts(catalog: PartCatalog | None = None) -> list[dict[str, Any]]:
    """Return serializable summaries of all parts in the given or default catalog."""
    cat = catalog if catalog is not None else PartCatalog()
    return [part.model_dump() for part in cat.list_parts()]

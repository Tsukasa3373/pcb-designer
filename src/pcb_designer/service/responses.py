"""Structured JSON response models for high-level PCB design operations."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from pcb_designer.ir.schema import StrictModel


class ErrorDetail(StrictModel):
    """Structured error entry suitable for LLM self-correction."""

    code: str = Field(..., min_length=1)
    msg: str = Field(..., min_length=1)
    loc: str = Field(default="")


class ErcIssue(StrictModel):
    """Deterministic IR-level electrical rule check finding."""

    code: str = Field(..., min_length=1)
    severity: Literal["error", "warning"]
    msg: str = Field(..., min_length=1)
    net: str | None = None
    pins: list[str] = Field(default_factory=list)


class IRSummary(StrictModel):
    """Concise summary and lightweight check metrics for the current ProjectIR."""

    project_name: str
    board: dict[str, Any]
    component_count: int
    net_count: int
    constraint_count: int
    unconnected_pin_count: int
    unconnected_pins: list[str] = Field(default_factory=list)
    single_pin_net_count: int
    single_pin_nets: list[str] = Field(default_factory=list)
    empty_net_count: int
    empty_nets: list[str] = Field(default_factory=list)
    erc_error_count: int = 0
    erc_errors: list[ErcIssue] = Field(default_factory=list)
    erc_warning_count: int = 0
    erc_warnings: list[ErcIssue] = Field(default_factory=list)


class ToolResponse(StrictModel):
    """Unified response envelope returned by all service methods and MCP tools."""

    ok: bool
    data: dict[str, Any] | None = None
    summary: IRSummary | None = None
    warnings: list[str] = Field(default_factory=list)
    errors: list[ErrorDetail] = Field(default_factory=list)

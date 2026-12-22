"""Lightweight deterministic IR checks for immediate feedback."""

from __future__ import annotations

from pcb_designer.ir.schema import ProjectIR

from .responses import IRSummary

_MAX_UNCONNECTED_PREVIEW = 10


def analyze_ir(ir: ProjectIR) -> tuple[IRSummary, list[str]]:
    """Compute a concise project summary and lightweight connectivity warnings."""
    connected_pins = {
        (conn.ref, conn.pin) for net in ir.nets for conn in net.connections
    }

    unconnected_pins = [
        f"{comp.ref}.{pin.number}"
        for comp in ir.components
        for pin in comp.pins
        if (comp.ref, pin.number) not in connected_pins
    ]

    single_pin_net_objs = [net for net in ir.nets if len(net.connections) == 1]
    single_pin_nets = [net.name for net in single_pin_net_objs]
    empty_nets = [net.name for net in ir.nets if len(net.connections) == 0]

    warnings: list[str] = []
    if unconnected_pins:
        preview = ", ".join(unconnected_pins[:_MAX_UNCONNECTED_PREVIEW])
        suffix = ", ..." if len(unconnected_pins) > _MAX_UNCONNECTED_PREVIEW else ""
        warnings.append(
            f"{len(unconnected_pins)} unconnected pin(s): {preview}{suffix}"
        )

    for net in single_pin_net_objs:
        sole = net.connections[0]
        warnings.append(
            f"Floating net '{net.name}' has only 1 connected pin ({sole.ref}.{sole.pin})"
        )

    for net_name in empty_nets:
        warnings.append(f"Empty net '{net_name}' has 0 connected pins")

    summary = IRSummary(
        project_name=ir.project_name,
        board=ir.board.model_dump(),
        component_count=len(ir.components),
        net_count=len(ir.nets),
        constraint_count=len(ir.constraints),
        unconnected_pin_count=len(unconnected_pins),
        unconnected_pins=unconnected_pins,
        single_pin_net_count=len(single_pin_nets),
        single_pin_nets=single_pin_nets,
        empty_net_count=len(empty_nets),
        empty_nets=empty_nets,
    )
    return summary, warnings

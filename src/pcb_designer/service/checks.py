"""Lightweight deterministic IR checks for immediate feedback."""

from __future__ import annotations

from pcb_designer.ir.schema import PinSpec, ProjectIR

from .responses import ErcIssue, IRSummary

_MAX_UNCONNECTED_PREVIEW = 10


def analyze_ir(ir: ProjectIR) -> tuple[IRSummary, list[str]]:
    """Compute a concise project summary, connectivity warnings, and simple ERC checks."""
    connected_pins = {
        (conn.ref, conn.pin) for net in ir.nets for conn in net.connections
    }
    pin_lookup: dict[tuple[str, str], PinSpec] = {
        (comp.ref, pin.number): pin
        for comp in ir.components
        for pin in comp.pins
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

    erc_errors: list[ErcIssue] = []
    erc_warnings: list[ErcIssue] = []

    for net in ir.nets:
        power_out_pins = [
            f"{c.ref}.{c.pin}"
            for c in net.connections
            if pin_lookup[(c.ref, c.pin)].pin_type == "power_out"
        ]
        output_pins = [
            f"{c.ref}.{c.pin}"
            for c in net.connections
            if pin_lookup[(c.ref, c.pin)].pin_type == "output"
        ]
        power_in_pins = [
            f"{c.ref}.{c.pin}"
            for c in net.connections
            if pin_lookup[(c.ref, c.pin)].pin_type == "power_in"
        ]
        has_power_source = any(
            pin_lookup[(c.ref, c.pin)].pin_type in ("power_out", "passive")
            for c in net.connections
        )

        if len(power_out_pins) >= 2:
            erc_errors.append(
                ErcIssue(
                    code="ERC_POWER_OUTPUT_CONFLICT",
                    severity="error",
                    msg=(
                        f"Power output conflict on net '{net.name}': "
                        f"multiple power_out pins connected ({', '.join(power_out_pins)})"
                    ),
                    net=net.name,
                    pins=power_out_pins,
                )
            )

        if len(output_pins) >= 2:
            erc_errors.append(
                ErcIssue(
                    code="ERC_SIGNAL_OUTPUT_CONFLICT",
                    severity="error",
                    msg=(
                        f"Signal output conflict on net '{net.name}': "
                        f"multiple output pins connected ({', '.join(output_pins)})"
                    ),
                    net=net.name,
                    pins=output_pins,
                )
            )

        if power_in_pins and not has_power_source:
            erc_warnings.append(
                ErcIssue(
                    code="ERC_UNDRIVEN_POWER_IN",
                    severity="warning",
                    msg=(
                        f"Power input net '{net.name}' has no power_out or passive "
                        f"supply source (pins: {', '.join(power_in_pins)})"
                    ),
                    net=net.name,
                    pins=power_in_pins,
                )
            )

        if len(net.connections) == 1:
            sole = net.connections[0]
            if pin_lookup[(sole.ref, sole.pin)].pin_type == "input":
                erc_warnings.append(
                    ErcIssue(
                        code="ERC_FLOATING_INPUT",
                        severity="warning",
                        msg=(
                            f"Input pin {sole.ref}.{sole.pin} is on floating "
                            f"single-pin net '{net.name}'"
                        ),
                        net=net.name,
                        pins=[f"{sole.ref}.{sole.pin}"],
                    )
                )

    for comp in ir.components:
        for pin in comp.pins:
            if (comp.ref, pin.number) not in connected_pins and pin.pin_type == "input":
                erc_warnings.append(
                    ErcIssue(
                        code="ERC_FLOATING_INPUT",
                        severity="warning",
                        msg=(
                            f"Input pin {comp.ref}.{pin.number} "
                            f"({pin.name or 'unnamed'}) is unconnected"
                        ),
                        net=None,
                        pins=[f"{comp.ref}.{pin.number}"],
                    )
                )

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

    for issue in erc_errors:
        warnings.append(f"[ERC ERROR] {issue.msg}")

    for issue in erc_warnings:
        warnings.append(f"[ERC WARNING] {issue.msg}")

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
        erc_error_count=len(erc_errors),
        erc_errors=erc_errors,
        erc_warning_count=len(erc_warnings),
        erc_warnings=erc_warnings,
    )
    return summary, warnings

"""Deterministic relative placement solver respecting board bounds, keep-outs, and courtyards."""

from __future__ import annotations

import heapq
import math
from typing import Literal

from pydantic import Field

from pcb_designer.catalog.loader import CatalogPart, PartCatalog, UnknownPartIdError
from pcb_designer.ir.constraints import KeepOutConstraint, PlaceRelativeConstraint
from pcb_designer.ir.schema import Component, ProjectIR, StrictModel

_EPS = 1e-6


class PlacementError(Exception):
    """Structured error raised when placement constraints cannot be satisfied."""

    def __init__(
        self,
        code: str,
        msg: str,
        refs: list[str] | None = None,
    ) -> None:
        super().__init__(msg)
        self.code = code
        self.msg = msg
        self.refs = list(refs or [])


class BoundingBox(StrictModel):
    """Axis-aligned bounding box in board coordinates (mm)."""

    min_x: float
    min_y: float
    max_x: float
    max_y: float

    def overlaps(
        self,
        other: BoundingBox,
        clearance: float = 0.0,
        eps: float = _EPS,
    ) -> bool:
        """Return True if this box overlaps another box expanded by clearance."""
        return (
            self.min_x - clearance < other.max_x - eps
            and self.max_x + clearance > other.min_x + eps
            and self.min_y - clearance < other.max_y - eps
            and self.max_y + clearance > other.min_y + eps
        )

    def edge_distance(self, other: BoundingBox) -> float:
        """Return Euclidean distance between two AABBs (0.0 if touching or overlapping)."""
        dx = max(0.0, self.min_x - other.max_x, other.min_x - self.max_x)
        dy = max(0.0, self.min_y - other.max_y, other.min_y - self.max_y)
        return math.hypot(dx, dy)


class PlacedComponent(StrictModel):
    """Resolved physical placement of a component on the board."""

    ref: str = Field(..., min_length=1)
    x_mm: float
    y_mm: float
    rotation_deg: float = 0.0
    layer: Literal["F.Cu", "B.Cu"] = "F.Cu"
    courtyard_width_mm: float = Field(..., gt=0)
    courtyard_height_mm: float = Field(..., gt=0)

    def bbox(self) -> BoundingBox:
        """Return the world-axis courtyard bounding box centered at (x_mm, y_mm)."""
        half_w = self.courtyard_width_mm / 2.0
        half_h = self.courtyard_height_mm / 2.0
        return BoundingBox(
            min_x=self.x_mm - half_w,
            min_y=self.y_mm - half_h,
            max_x=self.x_mm + half_w,
            max_y=self.y_mm + half_h,
        )


class PlacementResult(StrictModel):
    """Complete deterministic placement solution for a ProjectIR."""

    placements: dict[str, PlacedComponent] = Field(default_factory=dict)
    board_margin_mm: float = Field(..., ge=0)
    component_clearance_mm: float = Field(..., ge=0)


def _find_cycle(adj: dict[str, list[str]], nodes: list[str]) -> list[str] | None:
    """Return a deterministic cycle node list if directed graph adj contains a cycle."""
    # 0 = unvisited, 1 = visiting, 2 = visited
    state: dict[str, int] = {node: 0 for node in nodes}
    stack: list[str] = []
    stack_pos: dict[str, int] = {}

    def dfs(u: str) -> list[str] | None:
        state[u] = 1
        stack_pos[u] = len(stack)
        stack.append(u)
        for v in adj[u]:
            if state[v] == 1:
                cycle = stack[stack_pos[v] :] + [v]
                return cycle
            if state[v] == 0:
                found = dfs(v)
                if found is not None:
                    return found
        stack.pop()
        del stack_pos[u]
        state[u] = 2
        return None

    for node in nodes:
        if state[node] == 0:
            found = dfs(node)
            if found is not None:
                return found
    return None


def _keep_out_bbox(constraint: KeepOutConstraint) -> BoundingBox:
    return BoundingBox(
        min_x=constraint.x_mm,
        min_y=constraint.y_mm,
        max_x=constraint.x_mm + constraint.width_mm,
        max_y=constraint.y_mm + constraint.height_mm,
    )


def _keep_out_applies(
    constraint: KeepOutConstraint,
    ref: str,
    layer: Literal["F.Cu", "B.Cu"],
) -> bool:
    if ref in constraint.allowed_refs:
        return False
    if constraint.layer == "all":
        return True
    if constraint.layer == "top" and layer == "F.Cu":
        return True
    if constraint.layer == "bottom" and layer == "B.Cu":
        return True
    return False


def _axis_points(lo: float, hi: float, step: float) -> list[float]:
    if hi < lo - _EPS:
        return []
    if hi - lo <= _EPS:
        return [round(lo, 3)]
    pts: list[float] = []
    count = int(math.floor((hi - lo) / step + _EPS))
    for idx in range(count + 1):
        val = lo + idx * step
        if val <= hi + _EPS:
            pts.append(round(min(val, hi), 3))
    end = round(hi, 3)
    if not pts or abs(pts[-1] - end) > _EPS:
        pts.append(end)
    return pts


class PlacementSolver:
    """Deterministic constraint-based placement solver using courtyard AABBs."""

    def __init__(
        self,
        catalog: PartCatalog | None = None,
        board_margin_mm: float = 0.5,
        component_clearance_mm: float = 0.25,
    ) -> None:
        self.catalog = catalog if catalog is not None else PartCatalog()
        self.board_margin_mm = board_margin_mm
        self.component_clearance_mm = component_clearance_mm

    def solve(self, ir: ProjectIR) -> PlacementResult:
        """Compute deterministic (x, y, rotation) coordinates for all IR components."""
        if not ir.components:
            return PlacementResult(
                placements={},
                board_margin_mm=self.board_margin_mm,
                component_clearance_mm=self.component_clearance_mm,
            )

        comp_by_ref: dict[str, Component] = {c.ref: c for c in ir.components}
        ordered_refs = [c.ref for c in ir.components]
        decl_idx = {ref: idx for idx, ref in enumerate(ordered_refs)}

        # 1. Resolve physical geometry from catalog
        parts: dict[str, CatalogPart] = {}
        for comp in ir.components:
            try:
                parts[comp.ref] = self.catalog.resolve_component_part(comp)
            except UnknownPartIdError as exc:
                raise PlacementError(
                    code="UNKNOWN_PART_GEOMETRY",
                    msg=str(exc),
                    refs=[comp.ref],
                ) from exc

        # 2. Board usable area and per-component fit validation
        board_w = ir.board.width_mm
        board_h = ir.board.height_mm
        margin = self.board_margin_mm
        clearance = self.component_clearance_mm

        usable_w = board_w - 2.0 * margin
        usable_h = board_h - 2.0 * margin
        if usable_w <= 0.0 or usable_h <= 0.0:
            raise PlacementError(
                code="BOARD_TOO_SMALL",
                msg=(
                    f"Board {board_w}x{board_h}mm has no usable area after "
                    f"{margin}mm margin on each side"
                ),
                refs=list(ordered_refs),
            )

        for ref in ordered_refs:
            cw = parts[ref].courtyard_mm.width
            ch = parts[ref].courtyard_mm.height
            fits_0 = cw <= usable_w + _EPS and ch <= usable_h + _EPS
            fits_90 = ch <= usable_w + _EPS and cw <= usable_h + _EPS
            if not (fits_0 or fits_90):
                raise PlacementError(
                    code="COMPONENT_TOO_LARGE",
                    msg=(
                        f"Component '{ref}' courtyard ({cw}x{ch}mm) does not fit "
                        f"within usable board area ({usable_w:.2f}x{usable_h:.2f}mm)"
                    ),
                    refs=[ref],
                )

        # 3. Collect constraints and check cycles / axis contradictions
        rel_constraints: list[PlaceRelativeConstraint] = [
            c for c in ir.constraints if isinstance(c, PlaceRelativeConstraint)
        ]
        keep_outs: list[KeepOutConstraint] = [
            c for c in ir.constraints if isinstance(c, KeepOutConstraint)
        ]

        dep_adj: dict[str, list[str]] = {ref: [] for ref in ordered_refs}
        x_lt_adj: dict[str, list[str]] = {ref: [] for ref in ordered_refs}
        y_lt_adj: dict[str, list[str]] = {ref: [] for ref in ordered_refs}
        incoming_rel: dict[str, list[PlaceRelativeConstraint]] = {
            ref: [] for ref in ordered_refs
        }
        outgoing_rel: dict[str, list[PlaceRelativeConstraint]] = {
            ref: [] for ref in ordered_refs
        }

        for con in rel_constraints:
            dep_adj[con.anchor_ref].append(con.target_ref)
            incoming_rel[con.target_ref].append(con)
            outgoing_rel[con.anchor_ref].append(con)
            if con.relation == "right_of":
                x_lt_adj[con.anchor_ref].append(con.target_ref)
            elif con.relation == "left_of":
                x_lt_adj[con.target_ref].append(con.anchor_ref)
            elif con.relation == "below":
                y_lt_adj[con.anchor_ref].append(con.target_ref)
            elif con.relation == "above":
                y_lt_adj[con.target_ref].append(con.anchor_ref)

        for adj in (dep_adj, x_lt_adj, y_lt_adj):
            for key in adj:
                adj[key].sort(key=lambda r: decl_idx[r])

        for label, adj in (
            ("dependency", dep_adj),
            ("horizontal ordering", x_lt_adj),
            ("vertical ordering", y_lt_adj),
        ):
            cycle = _find_cycle(adj, ordered_refs)
            if cycle is not None:
                unique_refs = list(dict.fromkeys(cycle))
                raise PlacementError(
                    code="PLACEMENT_CYCLE",
                    msg=(
                        f"Cyclic or contradictory place_relative {label} constraints "
                        f"involving: {' -> '.join(cycle)}"
                    ),
                    refs=unique_refs,
                )

        # 4. Deterministic topological order (dependents first, larger area first, declaration order)
        in_degree: dict[str, int] = {ref: 0 for ref in ordered_refs}
        for u in ordered_refs:
            for v in dep_adj[u]:
                in_degree[v] += 1

        def topo_key(ref: str) -> tuple[int, float, int]:
            area = parts[ref].courtyard_mm.width * parts[ref].courtyard_mm.height
            return (-len(dep_adj[ref]), -area, decl_idx[ref])

        heap: list[tuple[tuple[int, float, int], str]] = [
            (topo_key(ref), ref) for ref in ordered_refs if in_degree[ref] == 0
        ]
        heapq.heapify(heap)
        topo_order: list[str] = []
        while heap:
            _, u = heapq.heappop(heap)
            topo_order.append(u)
            for v in dep_adj[u]:
                in_degree[v] -= 1
                if in_degree[v] == 0:
                    heapq.heappush(heap, (topo_key(v), v))

        # 5. Reverse-topological downstream headroom calculation
        min_left: dict[str, float] = {ref: 0.0 for ref in ordered_refs}
        min_right: dict[str, float] = {ref: 0.0 for ref in ordered_refs}
        min_up: dict[str, float] = {ref: 0.0 for ref in ordered_refs}
        min_down: dict[str, float] = {ref: 0.0 for ref in ordered_refs}

        pref_left: dict[str, float] = {ref: 0.0 for ref in ordered_refs}
        pref_right: dict[str, float] = {ref: 0.0 for ref in ordered_refs}
        pref_up: dict[str, float] = {ref: 0.0 for ref in ordered_refs}
        pref_down: dict[str, float] = {ref: 0.0 for ref in ordered_refs}

        for ref in reversed(topo_order):
            for con in outgoing_rel[ref]:
                t = con.target_ref
                tcw = parts[t].courtyard_mm.width
                tch = parts[t].courtyard_mm.height
                tmin = min(tcw, tch)
                pref_gap = max(con.distance_mm, clearance)
                if con.relation == "right_of":
                    min_right[ref] = max(min_right[ref], clearance + tmin + min_right[t])
                    pref_right[ref] = max(pref_right[ref], pref_gap + tcw + pref_right[t])
                elif con.relation == "left_of":
                    min_left[ref] = max(min_left[ref], clearance + tmin + min_left[t])
                    pref_left[ref] = max(pref_left[ref], pref_gap + tcw + pref_left[t])
                elif con.relation == "below":
                    min_down[ref] = max(min_down[ref], clearance + tmin + min_down[t])
                    pref_down[ref] = max(pref_down[ref], pref_gap + tch + pref_down[t])
                elif con.relation == "above":
                    min_up[ref] = max(min_up[ref], clearance + tmin + min_up[t])
                    pref_up[ref] = max(pref_up[ref], pref_gap + tch + pref_up[t])

        # 6. Sequential deterministic lattice placement
        step = max(0.5, round(max(board_w, board_h) / 100.0, 2))
        placed: dict[str, PlacedComponent] = {}

        for ref in topo_order:
            cw = parts[ref].courtyard_mm.width
            ch = parts[ref].courtyard_mm.height
            layer: Literal["F.Cu", "B.Cu"] = "F.Cu"
            active_keep_outs = [
                _keep_out_bbox(ko)
                for ko in keep_outs
                if _keep_out_applies(ko, ref, layer)
            ]

            best_choice: tuple[tuple[float, float, float, float], PlacedComponent] | None = None

            for rotation_deg in (0.0, 90.0):
                w, h = (cw, ch) if rotation_deg == 0.0 else (ch, cw)
                if w > usable_w + _EPS or h > usable_h + _EPS:
                    continue

                lo_x = margin + w / 2.0 + min_left[ref]
                hi_x = board_w - margin - w / 2.0 - min_right[ref]
                lo_y = margin + h / 2.0 + min_up[ref]
                hi_y = board_h - margin - h / 2.0 - min_down[ref]

                desired_xs: list[float] = []
                desired_ys: list[float] = []
                near_constraints: list[tuple[PlacedComponent, float]] = []
                extra_points: list[tuple[float, float]] = []

                for con in incoming_rel[ref]:
                    anchor = placed[con.anchor_ref]
                    gap = max(con.distance_mm, clearance)
                    if con.relation == "right_of":
                        lo_x = max(
                            lo_x,
                            anchor.x_mm + anchor.courtyard_width_mm / 2.0 + w / 2.0 + clearance,
                        )
                        desired_xs.append(
                            anchor.x_mm + anchor.courtyard_width_mm / 2.0 + w / 2.0 + gap
                        )
                        desired_ys.append(anchor.y_mm)
                    elif con.relation == "left_of":
                        hi_x = min(
                            hi_x,
                            anchor.x_mm - anchor.courtyard_width_mm / 2.0 - w / 2.0 - clearance,
                        )
                        desired_xs.append(
                            anchor.x_mm - anchor.courtyard_width_mm / 2.0 - w / 2.0 - gap
                        )
                        desired_ys.append(anchor.y_mm)
                    elif con.relation == "below":
                        lo_y = max(
                            lo_y,
                            anchor.y_mm + anchor.courtyard_height_mm / 2.0 + h / 2.0 + clearance,
                        )
                        desired_ys.append(
                            anchor.y_mm + anchor.courtyard_height_mm / 2.0 + h / 2.0 + gap
                        )
                        desired_xs.append(anchor.x_mm)
                    elif con.relation == "above":
                        hi_y = min(
                            hi_y,
                            anchor.y_mm - anchor.courtyard_height_mm / 2.0 - h / 2.0 - clearance,
                        )
                        desired_ys.append(
                            anchor.y_mm - anchor.courtyard_height_mm / 2.0 - h / 2.0 - gap
                        )
                        desired_xs.append(anchor.x_mm)
                    elif con.relation == "near":
                        near_constraints.append((anchor, gap))
                        desired_xs.append(anchor.x_mm)
                        desired_ys.append(anchor.y_mm)
                        dx = anchor.courtyard_width_mm / 2.0 + w / 2.0 + gap
                        dy = anchor.courtyard_height_mm / 2.0 + h / 2.0 + gap
                        extra_points.extend(
                            [
                                (anchor.x_mm + dx, anchor.y_mm),
                                (anchor.x_mm - dx, anchor.y_mm),
                                (anchor.x_mm, anchor.y_mm + dy),
                                (anchor.x_mm, anchor.y_mm - dy),
                            ]
                        )

                if hi_x < lo_x - _EPS or hi_y < lo_y - _EPS:
                    continue

                if desired_xs:
                    ideal_x = sum(desired_xs) / len(desired_xs)
                else:
                    ideal_x = (board_w + pref_left[ref] - pref_right[ref]) / 2.0

                if desired_ys:
                    ideal_y = sum(desired_ys) / len(desired_ys)
                else:
                    ideal_y = (board_h + pref_up[ref] - pref_down[ref]) / 2.0

                ideal_x = min(max(ideal_x, lo_x), hi_x)
                ideal_y = min(max(ideal_y, lo_y), hi_y)

                xs = _axis_points(lo_x, hi_x, step)
                ys = _axis_points(lo_y, hi_y, step)

                candidate_set: set[tuple[float, float]] = {
                    (round(ideal_x, 3), round(ideal_y, 3)),
                    (round(lo_x, 3), round(lo_y, 3)),
                    (round(hi_x, 3), round(hi_y, 3)),
                }
                for px, py in extra_points:
                    if lo_x - _EPS <= px <= hi_x + _EPS and lo_y - _EPS <= py <= hi_y + _EPS:
                        candidate_set.add(
                            (round(min(max(px, lo_x), hi_x), 3), round(min(max(py, lo_y), hi_y), 3))
                        )
                for cx in xs:
                    for cy in ys:
                        candidate_set.add((cx, cy))

                rot_penalty = 0.0 if rotation_deg == 0.0 else 0.01

                for cx, cy in candidate_set:
                    candidate = PlacedComponent(
                        ref=ref,
                        x_mm=cx,
                        y_mm=cy,
                        rotation_deg=rotation_deg,
                        layer=layer,
                        courtyard_width_mm=w,
                        courtyard_height_mm=h,
                    )
                    bbox = candidate.bbox()

                    # Board margin containment after rounding
                    if (
                        bbox.min_x < margin - _EPS
                        or bbox.max_x > board_w - margin + _EPS
                        or bbox.min_y < margin - _EPS
                        or bbox.max_y > board_h - margin + _EPS
                    ):
                        continue

                    # Strict directional constraint check after rounding
                    dir_ok = True
                    for con in incoming_rel[ref]:
                        anchor = placed[con.anchor_ref]
                        if con.relation == "right_of" and not (cx > anchor.x_mm + _EPS):
                            dir_ok = False
                            break
                        if con.relation == "left_of" and not (cx < anchor.x_mm - _EPS):
                            dir_ok = False
                            break
                        if con.relation == "below" and not (cy > anchor.y_mm + _EPS):
                            dir_ok = False
                            break
                        if con.relation == "above" and not (cy < anchor.y_mm - _EPS):
                            dir_ok = False
                            break
                    if not dir_ok:
                        continue

                    # Keep-out exclusion check
                    if any(bbox.overlaps(ko_box) for ko_box in active_keep_outs):
                        continue

                    # Pairwise courtyard AABB collision check with clearance
                    if any(
                        bbox.overlaps(other.bbox(), clearance=clearance)
                        for other in placed.values()
                    ):
                        continue

                    near_cost = sum(
                        abs(bbox.edge_distance(anchor.bbox()) - target_gap)
                        for anchor, target_gap in near_constraints
                    )
                    dist_cost = (
                        math.hypot(cx - ideal_x, cy - ideal_y)
                        + 0.1 * (abs(cx - ideal_x) + abs(cy - ideal_y))
                    )
                    score = (
                        round(near_cost * 2.0 + dist_cost + rot_penalty, 6),
                        cy,
                        cx,
                        rotation_deg,
                    )
                    if best_choice is None or score < best_choice[0]:
                        best_choice = (score, candidate)

            if best_choice is None:
                raise PlacementError(
                    code="UNFEASIBLE_PLACEMENT",
                    msg=(
                        f"Unable to place component '{ref}' within "
                        f"{board_w}x{board_h}mm board satisfying courtyard, keep-out, "
                        f"and relative constraints"
                    ),
                    refs=[ref],
                )
            placed[ref] = best_choice[1]

        ordered_placements = {ref: placed[ref] for ref in ordered_refs}
        result = PlacementResult(
            placements=ordered_placements,
            board_margin_mm=margin,
            component_clearance_mm=clearance,
        )
        self._verify_result(ir, result, keep_outs, rel_constraints, comp_by_ref)
        return result

    def _verify_result(
        self,
        ir: ProjectIR,
        result: PlacementResult,
        keep_outs: list[KeepOutConstraint],
        rel_constraints: list[PlaceRelativeConstraint],
        comp_by_ref: dict[str, Component],
    ) -> None:
        board_w = ir.board.width_mm
        board_h = ir.board.height_mm
        margin = result.board_margin_mm
        clearance = result.component_clearance_mm

        for ref in comp_by_ref:
            if ref not in result.placements:
                raise PlacementError(
                    code="UNFEASIBLE_PLACEMENT",
                    msg=f"Component '{ref}' was not placed",
                    refs=[ref],
                )

        items = list(result.placements.values())
        for comp in items:
            bbox = comp.bbox()
            if (
                bbox.min_x < margin - _EPS
                or bbox.max_x > board_w - margin + _EPS
                or bbox.min_y < margin - _EPS
                or bbox.max_y > board_h - margin + _EPS
            ):
                raise PlacementError(
                    code="UNFEASIBLE_PLACEMENT",
                    msg=f"Component '{comp.ref}' extends outside board margin",
                    refs=[comp.ref],
                )
            for ko in keep_outs:
                if _keep_out_applies(ko, comp.ref, comp.layer) and bbox.overlaps(
                    _keep_out_bbox(ko)
                ):
                    raise PlacementError(
                        code="UNFEASIBLE_PLACEMENT",
                        msg=f"Component '{comp.ref}' violates keep_out region",
                        refs=[comp.ref],
                    )

        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                if items[i].bbox().overlaps(items[j].bbox(), clearance=clearance):
                    raise PlacementError(
                        code="UNFEASIBLE_PLACEMENT",
                        msg=(
                            f"Components '{items[i].ref}' and '{items[j].ref}' "
                            f"courtyards overlap within clearance {clearance}mm"
                        ),
                        refs=[items[i].ref, items[j].ref],
                    )

        for con in rel_constraints:
            t = result.placements[con.target_ref]
            a = result.placements[con.anchor_ref]
            violated = (
                (con.relation == "right_of" and not (t.x_mm > a.x_mm + _EPS))
                or (con.relation == "left_of" and not (t.x_mm < a.x_mm - _EPS))
                or (con.relation == "below" and not (t.y_mm > a.y_mm + _EPS))
                or (con.relation == "above" and not (t.y_mm < a.y_mm - _EPS))
            )
            if violated:
                raise PlacementError(
                    code="UNFEASIBLE_PLACEMENT",
                    msg=(
                        f"Relative constraint '{con.target_ref} {con.relation} "
                        f"{con.anchor_ref}' was violated"
                    ),
                    refs=[con.target_ref, con.anchor_ref],
                )

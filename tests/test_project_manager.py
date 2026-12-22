"""Unit tests for ProjectManager persistence, checkpoints, and rollback."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from pcb_designer.ir import (
    Component,
    NetConnection,
    PinSpec,
    PlaceRelativeConstraint,
)
from pcb_designer.state import (
    CheckpointNotFoundError,
    ProjectManager,
    ProjectNotLoadedError,
)
from tests.test_ir_schema import make_led_power_ir


def test_save_and_reload_minimal_ir(tmp_path: Path) -> None:
    original = make_led_power_ir()
    pm = ProjectManager(tmp_path)

    saved_path = pm.save(original)
    assert saved_path == tmp_path / "project_ir.json"
    assert saved_path.exists()

    fresh_pm = ProjectManager(tmp_path)
    reloaded = fresh_pm.load()
    assert reloaded == original
    assert fresh_pm.ir == original


def test_checkpoint_modify_and_rollback_lifecycle(tmp_path: Path) -> None:
    initial_ir = make_led_power_ir()
    pm = ProjectManager(tmp_path)
    pm.save(initial_ir)

    cp1 = pm.save_checkpoint("initial_led_circuit")
    assert cp1.checkpoint_id == "cp_0001"
    assert cp1.label == "initial_led_circuit"

    # Modify IR: add decoupling capacitor C1 across VCC/GND and a relative constraint
    modified_ir = initial_ir.model_copy(deep=True)
    modified_ir.components.append(
        Component(
            ref="C1",
            part_id="CAP_0603_100N",
            footprint="Capacitor_SMD:C_0603_1608Metric",
            value="100nF",
            pins=[
                PinSpec(number="1", name="1", pin_type="passive"),
                PinSpec(number="2", name="2", pin_type="passive"),
            ],
        )
    )
    modified_ir.nets[0].connections.append(NetConnection(ref="C1", pin="1"))
    modified_ir.nets[2].connections.append(NetConnection(ref="C1", pin="2"))
    modified_ir.constraints.append(
        PlaceRelativeConstraint(
            target_ref="C1",
            anchor_ref="J1",
            relation="below",
            distance_mm=2.5,
        )
    )
    pm.save(modified_ir)
    cp2 = pm.save_checkpoint("with_capacitor")
    assert cp2.checkpoint_id == "cp_0002"

    assert pm.list_checkpoints() == [cp1, cp2]
    assert ProjectManager(tmp_path).load() == modified_ir
    assert len(ProjectManager(tmp_path).load().components) == 4

    # Roll back to initial checkpoint
    restored = pm.rollback_checkpoint(cp1.checkpoint_id)
    assert restored == initial_ir
    assert pm.ir == initial_ir
    assert ProjectManager(tmp_path).load() == initial_ir

    # Roll back to cp2 (C1 added) using CheckpointMeta
    restored_cp2 = pm.rollback_checkpoint(cp2)
    assert restored_cp2 == modified_ir
    assert ProjectManager(tmp_path).load() == modified_ir


def test_in_place_mutation_rejected_on_save_without_corrupting_disk(tmp_path: Path) -> None:
    initial_ir = make_led_power_ir()
    pm = ProjectManager(tmp_path)
    pm.save(initial_ir)
    cp1 = pm.save_checkpoint("clean_state")

    original_disk_content = pm.ir_path.read_text(encoding="utf-8")

    # Mutate in-place to introduce a duplicate component ref
    pm.ir.components.append(pm.ir.components[0].model_copy(deep=True))

    with pytest.raises(ValidationError) as exc_info:
        pm.save()
    assert "Duplicate component ref(s): 'J1'" in str(exc_info.value)

    # Disk project_ir.json and saved checkpoint remain intact
    assert pm.ir_path.read_text(encoding="utf-8") == original_disk_content
    assert ProjectManager(tmp_path).load() == initial_ir
    assert pm.rollback_checkpoint(cp1.checkpoint_id) == initial_ir


def test_error_handling_missing_project_and_checkpoint(tmp_path: Path) -> None:
    pm = ProjectManager(tmp_path)

    with pytest.raises(ProjectNotLoadedError):
        _ = pm.ir

    with pytest.raises(FileNotFoundError):
        pm.load()

    with pytest.raises(CheckpointNotFoundError):
        pm.rollback_checkpoint("cp_9999")

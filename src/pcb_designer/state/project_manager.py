"""Project IR persistence and checkpoint/rollback state management."""

from __future__ import annotations

import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from pydantic import Field

from pcb_designer.ir.schema import ProjectIR, StrictModel


class ProjectStateError(Exception):
    """Base error for ProjectManager state operations."""


class ProjectNotLoadedError(ProjectStateError):
    """Raised when accessing or snapshotting an IR that has not been loaded or saved."""


class CheckpointNotFoundError(ProjectStateError):
    """Raised when a requested checkpoint ID does not exist."""


class CheckpointMeta(StrictModel):
    """Metadata describing a saved IR checkpoint snapshot."""

    checkpoint_id: str = Field(..., min_length=1)
    label: str = Field(default="")
    created_at: str = Field(..., min_length=1)


class _CheckpointIndex(StrictModel):
    """Internal index persisted at .checkpoints/index.json."""

    next_seq: int = Field(default=1, ge=1)
    checkpoints: list[CheckpointMeta] = Field(default_factory=list)


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text via a temporary file in the target directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


class ProjectManager:
    """Manage loading, atomic saving, checkpointing, and rollback of project_ir.json."""

    def __init__(
        self,
        project_dir: Path | str,
        ir_filename: str = "project_ir.json",
    ) -> None:
        target = Path(project_dir)
        if target.suffix == ".json":
            self.project_dir = target.parent
            self.ir_path = target
        else:
            self.project_dir = target
            self.ir_path = self.project_dir / ir_filename

        self.checkpoints_dir = self.project_dir / ".checkpoints"
        self.index_path = self.checkpoints_dir / "index.json"
        self._ir: ProjectIR | None = None

    @property
    def ir(self) -> ProjectIR:
        """Return the active ProjectIR, loading from disk if present."""
        if self._ir is None:
            if self.ir_path.exists():
                return self.load()
            raise ProjectNotLoadedError(
                f"No ProjectIR loaded and '{self.ir_path}' does not exist"
            )
        return self._ir

    def save(self, ir: ProjectIR | None = None) -> Path:
        """Re-validate and atomically save the IR to project_ir.json."""
        target = ir if ir is not None else self.ir
        validated = ProjectIR.model_validate(target.model_dump())
        _atomic_write_text(self.ir_path, validated.model_dump_json(indent=2) + "\n")
        self._ir = validated
        return self.ir_path

    def load(self) -> ProjectIR:
        """Load and strictly validate project_ir.json from disk."""
        raw_json = self.ir_path.read_text(encoding="utf-8")
        loaded = ProjectIR.model_validate_json(raw_json)
        self._ir = loaded
        return loaded

    def _load_index(self) -> _CheckpointIndex:
        if not self.index_path.exists():
            return _CheckpointIndex()
        raw_json = self.index_path.read_text(encoding="utf-8")
        return _CheckpointIndex.model_validate_json(raw_json)

    def _save_index(self, index: _CheckpointIndex) -> None:
        _atomic_write_text(self.index_path, index.model_dump_json(indent=2) + "\n")

    def save_checkpoint(self, label: str = "") -> CheckpointMeta:
        """Persist a validated snapshot of the current IR and return its metadata."""
        current = self.ir
        validated = ProjectIR.model_validate(current.model_dump())

        index = self._load_index()
        checkpoint_id = f"cp_{index.next_seq:04d}"
        index.next_seq += 1

        meta = CheckpointMeta(
            checkpoint_id=checkpoint_id,
            label=label,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        snapshot_path = self.checkpoints_dir / f"{checkpoint_id}.json"
        _atomic_write_text(snapshot_path, validated.model_dump_json(indent=2) + "\n")
        index.checkpoints.append(meta)
        self._save_index(index)
        return meta

    def list_checkpoints(self) -> list[CheckpointMeta]:
        """Return metadata for all saved checkpoints in creation order."""
        return list(self._load_index().checkpoints)

    def rollback_checkpoint(self, checkpoint_id: str | CheckpointMeta) -> ProjectIR:
        """Restore the active IR and project_ir.json from the specified checkpoint."""
        cp_id = (
            checkpoint_id.checkpoint_id
            if isinstance(checkpoint_id, CheckpointMeta)
            else checkpoint_id
        )
        index = self._load_index()
        if not any(meta.checkpoint_id == cp_id for meta in index.checkpoints):
            raise CheckpointNotFoundError(f"Checkpoint '{cp_id}' not found")

        snapshot_path = self.checkpoints_dir / f"{cp_id}.json"
        if not snapshot_path.exists():
            raise CheckpointNotFoundError(f"Checkpoint '{cp_id}' not found")

        restored = ProjectIR.model_validate_json(
            snapshot_path.read_text(encoding="utf-8")
        )
        _atomic_write_text(self.ir_path, restored.model_dump_json(indent=2) + "\n")
        self._ir = restored
        return restored

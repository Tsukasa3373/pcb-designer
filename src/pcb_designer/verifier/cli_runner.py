"""Safe subprocess wrapper and lazy environment discovery for kicad-cli."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from pcb_designer.ir.schema import StrictModel

_MAX_DIAGNOSTIC_CHARS = 240


class VerifierError(Exception):
    """Structured error raised by kicad-cli verification operations."""

    def __init__(self, code: str, msg: str, loc: str = "") -> None:
        super().__init__(msg)
        self.code = code
        self.msg = msg
        self.loc = loc


class CliRunResult(StrictModel):
    """Captured result of a successful kicad-cli invocation."""

    args: list[str]
    returncode: int
    stdout: str
    stderr: str


class KiCadCliRunner:
    """Resolve and execute kicad-cli safely with timeout and concise errors."""

    def __init__(
        self,
        cli_path: str | Path | None = None,
        timeout_sec: float = 30.0,
    ) -> None:
        self._cli_path = Path(cli_path) if cli_path is not None else None
        self.timeout_sec = timeout_sec

    def resolve_cli_path(self) -> Path:
        """Lazily resolve the kicad-cli executable path."""
        raw: str | None = None
        if self._cli_path is not None:
            raw = str(self._cli_path)
        else:
            env_val = os.environ.get("KICAD_CLI_PATH", "").strip()
            if env_val:
                raw = env_val

        if raw is not None:
            candidate = Path(raw)
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate
            found = shutil.which(raw)
            if found:
                return Path(found)
            raise VerifierError(
                code="KICAD_CLI_NOT_FOUND",
                msg=f"kicad-cli executable not found or not executable at '{raw}'",
                loc="kicad_cli",
            )

        found = shutil.which("kicad-cli")
        if found:
            return Path(found)
        raise VerifierError(
            code="KICAD_CLI_NOT_FOUND",
            msg=(
                "kicad-cli executable not found on PATH "
                "(install KiCad 8+ or set KICAD_CLI_PATH)"
            ),
            loc="kicad_cli",
        )

    def is_available(self) -> bool:
        """Return True if a usable kicad-cli executable can be resolved."""
        try:
            self.resolve_cli_path()
            return True
        except VerifierError:
            return False

    def run(
        self,
        args: list[str],
        timeout_sec: float | None = None,
    ) -> CliRunResult:
        """Execute kicad-cli with the given arguments and raise VerifierError on failure."""
        binary = self.resolve_cli_path()
        effective_timeout = self.timeout_sec if timeout_sec is None else timeout_sec
        cmd = [str(binary), *args]

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=effective_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise VerifierError(
                code="KICAD_CLI_TIMEOUT",
                msg=(
                    f"kicad-cli timed out after {effective_timeout}s while running "
                    f"{' '.join(args[:3])}"
                ),
                loc="kicad_cli",
            ) from exc
        except OSError as exc:
            raise VerifierError(
                code="KICAD_CLI_NOT_FOUND",
                msg=f"Failed to execute kicad-cli: {exc}",
                loc="kicad_cli",
            ) from exc

        if proc.returncode != 0:
            raw_diag = proc.stderr or proc.stdout or ""
            snippet = " ".join(raw_diag.split())[:_MAX_DIAGNOSTIC_CHARS]
            if not snippet:
                snippet = "no diagnostic output"
            raise VerifierError(
                code="KICAD_CLI_FAILED",
                msg=f"kicad-cli exited with code {proc.returncode}: {snippet}",
                loc="kicad_cli",
            )

        return CliRunResult(
            args=cmd,
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )

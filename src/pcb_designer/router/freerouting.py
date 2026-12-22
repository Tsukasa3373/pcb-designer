"""Headless Freerouting execution wrapper with lazy command discovery."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

_MAX_DIAGNOSTIC_CHARS = 240


class RouterError(Exception):
    """Structured error raised by DSN/SES conversion or Freerouting execution."""

    def __init__(self, code: str, msg: str, loc: str = "") -> None:
        super().__init__(msg)
        self.code = code
        self.msg = msg
        self.loc = loc


class FreeroutingRunner:
    """Resolve and run Freerouting in headless mode (-de input.dsn -do output.ses)."""

    def __init__(
        self,
        freerouting_cmd: str | Path | None = None,
        freerouting_jar: str | Path | None = None,
        java_path: str | Path | None = None,
        timeout_sec: float = 120.0,
    ) -> None:
        self._freerouting_cmd = (
            str(freerouting_cmd) if freerouting_cmd is not None else None
        )
        self._freerouting_jar = (
            str(freerouting_jar) if freerouting_jar is not None else None
        )
        self._java_path = str(java_path) if java_path is not None else None
        self.timeout_sec = timeout_sec

    def _resolve_java(self) -> str:
        if self._java_path is not None:
            candidate = Path(self._java_path)
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
            found = shutil.which(self._java_path)
            if found:
                return found
            raise RouterError(
                code="FREEROUTING_NOT_FOUND",
                msg=f"Java runtime not found to execute Freerouting JAR ('{self._java_path}')",
                loc="java",
            )
        found = shutil.which("java")
        if found:
            return found
        raise RouterError(
            code="FREEROUTING_NOT_FOUND",
            msg="Java runtime not found to execute Freerouting JAR",
            loc="java",
        )

    def _wrap_cmd_or_jar(self, raw: str) -> list[str]:
        candidate = Path(raw)
        if candidate.suffix.lower() == ".jar":
            if candidate.is_file():
                return [
                    self._resolve_java(),
                    "-Djava.awt.headless=true",
                    "-jar",
                    str(candidate),
                ]
            raise RouterError(
                code="FREEROUTING_NOT_FOUND",
                msg=f"Freerouting JAR not found at '{raw}'",
                loc="freerouting",
            )

        if candidate.is_file() and os.access(candidate, os.X_OK):
            return [str(candidate)]
        found = shutil.which(raw)
        if found:
            return [found]
        raise RouterError(
            code="FREEROUTING_NOT_FOUND",
            msg=f"Freerouting executable not found or not executable at '{raw}'",
            loc="freerouting",
        )

    def resolve_command(self) -> list[str]:
        """Lazily resolve the command vector used to invoke Freerouting."""
        if self._freerouting_jar is not None:
            jar = Path(self._freerouting_jar)
            if jar.is_file():
                return [
                    self._resolve_java(),
                    "-Djava.awt.headless=true",
                    "-jar",
                    str(jar),
                ]
            raise RouterError(
                code="FREEROUTING_NOT_FOUND",
                msg=f"Freerouting JAR not found at '{self._freerouting_jar}'",
                loc="freerouting",
            )

        if self._freerouting_cmd is not None:
            return self._wrap_cmd_or_jar(self._freerouting_cmd)

        env_jar = os.environ.get("FREEROUTING_JAR", "").strip()
        if env_jar:
            return self._wrap_cmd_or_jar(env_jar)

        env_cmd = os.environ.get("FREEROUTING_CMD", "").strip()
        if env_cmd:
            return self._wrap_cmd_or_jar(env_cmd)

        found = shutil.which("freerouting")
        if found:
            return [found]

        raise RouterError(
            code="FREEROUTING_NOT_FOUND",
            msg=(
                "Freerouting not found "
                "(set FREEROUTING_JAR, FREEROUTING_CMD, or install freerouting on PATH)"
            ),
            loc="freerouting",
        )

    def is_available(self) -> bool:
        """Return True if Freerouting can be resolved and invoked."""
        try:
            self.resolve_command()
            return True
        except RouterError:
            return False

    def route(
        self,
        dsn_path: Path | str,
        ses_path: Path | str,
        max_passes: int | None = None,
        timeout_sec: float | None = None,
    ) -> Path:
        """Run Freerouting headlessly on dsn_path and write routed output to ses_path."""
        dsn_file = Path(dsn_path)
        if not dsn_file.is_file():
            raise RouterError(
                code="DSN_FILE_NOT_FOUND",
                msg=f"Specctra DSN file '{dsn_file}' does not exist",
                loc="dsn_path",
            )

        ses_file = Path(ses_path)
        ses_file.parent.mkdir(parents=True, exist_ok=True)

        cmd = [*self.resolve_command(), "-de", str(dsn_file), "-do", str(ses_file)]
        if max_passes is not None:
            cmd.extend(["-mp", str(max_passes)])

        effective_timeout = self.timeout_sec if timeout_sec is None else timeout_sec
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=effective_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RouterError(
                code="FREEROUTING_TIMEOUT",
                msg=f"Freerouting timed out after {effective_timeout}s",
                loc="freerouting",
            ) from exc
        except OSError as exc:
            raise RouterError(
                code="FREEROUTING_NOT_FOUND",
                msg=f"Failed to execute Freerouting: {exc}",
                loc="freerouting",
            ) from exc

        if proc.returncode != 0:
            raw_diag = proc.stderr or proc.stdout or ""
            snippet = " ".join(raw_diag.split())[:_MAX_DIAGNOSTIC_CHARS]
            if not snippet:
                snippet = "no diagnostic output"
            raise RouterError(
                code="FREEROUTING_FAILED",
                msg=f"Freerouting exited with code {proc.returncode}: {snippet}",
                loc="freerouting",
            )

        if not ses_file.is_file() or ses_file.stat().st_size <= 0:
            raise RouterError(
                code="SES_OUTPUT_MISSING",
                msg=f"Freerouting did not generate non-empty SES file at '{ses_file}'",
                loc="ses_path",
            )

        return ses_file

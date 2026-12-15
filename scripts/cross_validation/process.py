"""Discover cgt-tool and retain complete subprocess execution evidence."""

import os
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .models import ValidationError

REPO = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class ProcessResult:
    argv: tuple[str, ...]
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool
    error: str | None
    stdout_bytes: bytes = b""
    stderr_bytes: bytes = b""

    def require_success(self) -> str:
        """Return stdout or raise with the command and all captured diagnostics."""
        if self.returncode == 0 and not self.timed_out and self.error is None:
            return self.stdout
        status = (
            f"exited {self.returncode}"
            if self.returncode is not None
            else "did not complete"
        )
        details = [f"Command {self.argv!r} {status}"]
        if self.timed_out:
            details.append("timed_out: true")
        if self.error is not None:
            details.append(f"error: {self.error}")
        details.extend((f"stdout:\n{self.stdout}", f"stderr:\n{self.stderr}"))
        raise ValidationError("\n".join(details))


def _decode(output: bytes | None) -> str:
    # A timeout can interrupt a UTF-8 code point. Keep all complete diagnostics
    # and mark incomplete/invalid bytes rather than hiding the process failure.
    return output.decode("utf-8", errors="replace") if output is not None else ""


def run_process(
    argv: Sequence[str],
    *,
    input_text: str | None = None,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = 120,
) -> ProcessResult:
    """Execute argv without a shell, capturing UTF-8 output even on failure."""
    command = tuple(argv)
    if not command:
        raise ValidationError("Cannot execute an empty command")
    try:
        result = subprocess.run(
            command,
            input=input_text.encode("utf-8") if input_text is not None else None,
            capture_output=True,
            cwd=cwd,
            env=env,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return ProcessResult(
            command,
            None,
            _decode(exc.stdout),
            _decode(exc.stderr),
            True,
            f"Timed out after {timeout} seconds",
            exc.stdout or b"",
            exc.stderr or b"",
        )
    except OSError as exc:
        return ProcessResult(command, None, "", "", False, str(exc))
    return ProcessResult(
        command,
        result.returncode,
        _decode(result.stdout),
        _decode(result.stderr),
        False,
        None,
        result.stdout,
        result.stderr,
    )


def find_cgt_tool() -> list[str]:
    """Return an override, the newest repository build, or Cargo fallback argv."""
    if binary := os.environ.get("CGT_TOOL_BIN"):
        return [binary]
    name = "cgt-tool.exe" if os.name == "nt" else "cgt-tool"
    candidates = [REPO / "target" / profile / name for profile in ("debug", "release")]
    builds = [path for path in candidates if path.is_file()]
    if builds:
        return [str(max(builds, key=lambda path: path.stat().st_mtime_ns))]
    return [
        "cargo",
        "run",
        "--quiet",
        "--manifest-path",
        str(REPO / "Cargo.toml"),
        "--",
    ]


def _resolve_executable(executable: str) -> str:
    resolved = shutil.which(executable)
    if resolved is None:
        raise ValidationError(
            f"Required executable not found or not executable: {executable!r}"
        )
    return str(Path(resolved).resolve())


def resolve_cgt_tool() -> list[str]:
    """Resolve/build once before a caller isolates child HOME and working paths."""
    command = find_cgt_tool()
    if len(command) == 1:
        return [_resolve_executable(command[0])]
    # Build in the caller's original environment. In particular, Cargo must not
    # inherit the temporary HOME used for isolated tax calculations.
    cargo = _resolve_executable(command[0])
    target = REPO / "target"
    run_process(
        [
            cargo,
            "build",
            "--quiet",
            "--locked",
            "--manifest-path",
            str(REPO / "Cargo.toml"),
            "--package",
            "cgt-cli",
            "--bin",
            "cgt-tool",
            "--target-dir",
            str(target),
        ],
        cwd=REPO,
        timeout=3600,
    ).require_success()
    name = "cgt-tool.exe" if os.name == "nt" else "cgt-tool"
    return [_resolve_executable(str(target / "debug" / name))]

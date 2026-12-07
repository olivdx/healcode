"""Execute case tests only in a fresh, bounded Docker sandbox by default."""

from __future__ import annotations

import os
import signal
import shutil
import subprocess
import tempfile
import uuid
import warnings
from dataclasses import dataclass
from pathlib import Path

from evaluation.schema import Case


_LOCAL_POSIX = os.name == "posix"


class SandboxError(RuntimeError):
    pass


@dataclass(frozen=True)
class TestOutput:
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool
    junit_xml: str | None


def docker_info() -> None:
    if shutil.which("docker") is None:
        raise SandboxError("Docker is not installed; no automatic local fallback")
    try:
        result = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SandboxError(f"Docker daemon unavailable: {type(exc).__name__}") from exc
    if result.returncode:
        detail = result.stderr.strip().splitlines()[-1:] or ["docker info failed"]
        raise SandboxError(f"Docker daemon unavailable: {detail[0]}")


def image_exists(image: str) -> bool:
    result = subprocess.run(
        ["docker", "image", "inspect", image],
        capture_output=True, timeout=15,
    )
    return result.returncode == 0


def _sandbox_flags(name: str) -> list[str]:
    return [
        "--rm", "--name", name,
        "--network", "none",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", "256", "--memory", "2g", "--cpus", "2",
        "--user", "1000:1000", "--tmpfs", "/tmp",
    ]


def _run_bounded(argv: list[str], timeout_s: float, *, cwd: Path | None = None,
                 env: dict[str, str] | None = None, container: str | None = None) -> subprocess.CompletedProcess[str] | None:
    process = subprocess.Popen(
        argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        try:
            if container is not None:
                for command in (["docker", "kill", container], ["docker", "rm", "-f", container]):
                    try:
                        subprocess.run(command, capture_output=True, timeout=10)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
        return None
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def run_throwaway(image: str) -> None:
    """Prove the daemon can start a networkless container, without case code."""
    name = f"emend-eval-doctor-{uuid.uuid4().hex[:12]}"
    command = ["docker", "run", *_sandbox_flags(name), image, "python", "-c", "print('ok')"]
    result = _run_bounded(command, 30, container=name)
    if result is None or result.returncode:
        raise SandboxError("Docker could not run a throwaway --network none container")


class SandboxRunner:
    def __init__(self, case: Case, image: str, *, mode: str = "docker", trusted: bool = False):
        if mode not in {"docker", "local"}:
            raise SandboxError("sandbox must be docker or local")
        if mode == "local":
            if not trusted or not case.is_bundled:
                raise SandboxError("local mode requires bundled fixtures and --i-trust-these-cases")
            if not _LOCAL_POSIX:
                raise SandboxError("local sandbox requires POSIX; use the docker sandbox")
            warnings.warn(
                "LOCAL SANDBOX DISABLED: trusted fixture code will execute on this host",
                RuntimeWarning, stacklevel=2,
            )
        else:
            docker_info()
        self.case, self.image, self.mode = case, image, mode

    def run(self, source: Path, command: tuple[str, ...], *, target: str | None = None,
            timeout_s: float = 120, junit: bool = True) -> TestOutput:
        """Copy source for every invocation; never execute tests in the source tree."""
        if timeout_s <= 0:
            raise SandboxError("timeout must be positive")
        with tempfile.TemporaryDirectory(prefix="emend-eval-run-") as temporary:
            copy = Path(temporary) / "case"
            shutil.copytree(
                source, copy, symlinks=True,
                ignore=shutil.ignore_patterns(".git", ".evaluation-junit.xml"),
            )
            argv = [arg.replace("{target}", target or "") for arg in command]
            if junit:
                argv += ["--tb=native", "--junitxml=/case/.evaluation-junit.xml"
                         if self.mode == "docker" else "--junitxml=.evaluation-junit.xml"]
            if self.mode == "docker":
                name = f"emend-eval-{uuid.uuid4().hex[:12]}"
                full = [
                    "docker", "run", *_sandbox_flags(name),
                    "--mount", f"type=bind,src={copy},dst=/case",
                    "--workdir", "/case", "--env", "PYTHONPATH=/case",
                    self.image, *argv,
                ]
                result = _run_bounded(full, timeout_s, container=name)
            else:
                environment = dict(os.environ)
                environment["PYTHONPATH"] = str(copy)
                result = _run_bounded(argv, timeout_s, cwd=copy, env=environment)
            xml_path = copy / ".evaluation-junit.xml"
            xml = xml_path.read_text(encoding="utf-8") if xml_path.is_file() else None
            if xml is not None and self.mode == "local":
                # Present the same container paths to the frame resolver in both modes.
                xml = xml.replace(str(copy), "/case")
            if result is None:
                return TestOutput(None, "", "", True, xml)
            return TestOutput(result.returncode, result.stdout, result.stderr, False, xml)

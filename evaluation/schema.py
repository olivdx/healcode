"""JSON case manifest and artifact validation; no repository code is imported."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from emend.domain.error_event import ErrorEvent


class CaseError(ValueError):
    """A case is incomplete or would be ambiguous to execute."""


_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
_IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:@-]{0,199}\Z")


def _strings(value: Any, label: str, *, nonempty: bool = True) -> tuple[str, ...]:
    if not isinstance(value, list) or (nonempty and not value) or not all(
        isinstance(item, str) and item and "\x00" not in item for item in value
    ):
        raise CaseError(f"{label} must be a list of nonempty strings")
    return tuple(value)


def _command(value: Any, label: str) -> tuple[str, ...]:
    command = _strings(value, label)
    if command[0] not in {"python", "python3", "pytest"}:
        raise CaseError(f"{label} must start with python, python3 or pytest")
    return command


@dataclass(frozen=True)
class Case:
    directory: Path
    id: str
    language: str
    source: str
    contamination_risk: str
    tags: tuple[str, ...]
    repo: str
    commit: str | None
    image: str
    target_tests: tuple[str, ...]
    test_cmd: tuple[str, ...]
    regression_cmd: tuple[str, ...]
    path_mappings: tuple[dict[str, str], ...]
    install_cmds: tuple[tuple[str, ...], ...]

    @property
    def repo_path(self) -> Path | None:
        if "://" in self.repo or self.repo.startswith("git@"):
            return None
        path = (self.directory / self.repo).resolve()
        return path

    @property
    def is_bundled(self) -> bool:
        return self.directory.is_relative_to((Path(__file__).parent / "fixtures").resolve())


def load_case(directory: Path, *, ready: bool = False) -> Case:
    directory = Path(directory).resolve()
    manifest = directory / "case.json"
    try:
        raw = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CaseError(f"cannot read case.json: {type(exc).__name__}") from exc
    if not isinstance(raw, dict):
        raise CaseError("case.json must be an object")

    case_id = raw.get("id")
    if not isinstance(case_id, str) or not _ID.fullmatch(case_id):
        raise CaseError("id must be a safe lowercase slug")
    if raw.get("language") != "python":
        raise CaseError("B1 supports language=python only")
    if raw.get("source") not in {"commit-pair", "mutation", "manual"}:
        raise CaseError("source must be commit-pair, mutation or manual")
    if raw.get("contamination_risk") not in {"high", "low"}:
        raise CaseError("contamination_risk must be high or low")
    repo = raw.get("repo")
    if not isinstance(repo, str) or not repo or "\x00" in repo:
        raise CaseError("repo must be a local path or Git URL")
    commit = raw.get("commit")
    if commit is not None and (not isinstance(commit, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", commit)):
        raise CaseError("commit must be a full 40-character Git SHA")
    if ("://" in repo or repo.startswith("git@")) and commit is None:
        raise CaseError("URL repositories require a pinned commit")
    image = raw.get("image")
    if not isinstance(image, str) or not _IMAGE.fullmatch(image):
        raise CaseError("image must be a Docker image reference")
    tags = _strings(raw.get("tags", []), "tags", nonempty=False)
    targets = _strings(raw.get("target_tests"), "target_tests")
    test_cmd = _command(raw.get("test_cmd"), "test_cmd")
    regression_cmd = _command(raw.get("regression_cmd"), "regression_cmd")
    if not any("{target}" in arg for arg in test_cmd):
        raise CaseError("test_cmd must contain {target}")
    mappings = raw.get("path_mappings")
    if not isinstance(mappings, list) or not mappings or not all(
        isinstance(item, dict)
        and isinstance(item.get("from"), str)
        and item["from"].startswith("/")
        and item["from"].endswith("/")
        and isinstance(item.get("to"), str)
        for item in mappings
    ):
        raise CaseError("path_mappings must have absolute directory prefixes")
    install = raw.get("install_cmds", [])
    if not isinstance(install, list):
        raise CaseError("install_cmds must be a list")
    install_cmds = tuple(_command(cmd, "install_cmds entry") for cmd in install)
    case = Case(
        directory, case_id, "python", raw["source"], raw["contamination_risk"],
        tags, repo, commit, image, targets, test_cmd, regression_cmd,
        tuple({"from": item["from"], "to": item["to"]} for item in mappings),
        install_cmds,
    )
    if ready:
        validate_artifacts(case)
    return case


def validate_artifacts(case: Case) -> None:
    try:
        payload = json.loads((case.directory / "error.json").read_text(encoding="utf-8"))
        baseline = json.loads((case.directory / "baseline_passing.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CaseError(f"missing or invalid built artifact: {type(exc).__name__}") from exc
    try:
        ErrorEvent.model_validate(payload)
    except ValidationError as exc:
        raise CaseError("error.json is not an ErrorEvent") from exc
    if not isinstance(baseline, dict) or not isinstance(baseline.get("passed"), list) or not all(
        isinstance(name, str) for name in baseline["passed"]
    ):
        raise CaseError("baseline_passing.json must contain a passed string list")


"""Pin a case's buggy commit in a local bare remote and build its test image."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from evaluation.sandbox import SandboxError, docker_info, image_exists
from evaluation.schema import Case, CaseError


CACHE_ROOT = Path(__file__).resolve().parent / ".cache"


@dataclass(frozen=True)
class PreparedCase:
    bare: Path
    sha: str
    image: str

    @property
    def remote_url(self) -> str:
        return self.bare.as_uri()


def _git(*args: str, cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    try:
        result = subprocess.run(
            ["git", *args], cwd=cwd, env=env, capture_output=True,
            text=True, check=True, timeout=120,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise CaseError(f"Git preparation failed: {type(exc).__name__}") from exc
    return result.stdout.strip()


def _source(case: Case, temporary: Path) -> Path | str:
    path = case.repo_path
    if path is None:
        parsed = urlsplit(case.repo)
        if parsed.username or parsed.password:
            raise CaseError("repository URL must not contain credentials")
        return case.repo
    if not path.is_dir():
        raise CaseError("local repo path does not exist")
    if (path / ".git").exists() or (path / "HEAD").exists():
        return path
    if not case.is_bundled or case.source != "manual":
        raise CaseError("local repo must be a Git repository (snapshot mode is bundled-only)")
    # Bundled fixtures cannot contain a nested tracked .git directory. Seed a
    # deterministic repository in temporary storage; real cases must use Git.
    seed = temporary / "seed"
    shutil.copytree(path, seed, ignore=shutil.ignore_patterns(
        ".git", ".pytest_cache", "__pycache__", "*.pyc", ".evaluation-junit.xml"))
    _git("init", "-b", "base", cwd=seed)
    _git("add", "-A", cwd=seed)
    environment = dict(os.environ)
    environment.update({
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+00:00",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+00:00",
    })
    _git("-c", "user.name=Emend Eval", "-c", "user.email=eval@example.invalid",
         "-c", "commit.gpgsign=false", "commit", "-m", "buggy fixture", cwd=seed,
         env=environment)
    return seed


def _build_image(case: Case, source: Path, image: str) -> None:
    docker_info()
    with tempfile.TemporaryDirectory(prefix="emend-eval-build-") as temporary:
        root = Path(temporary)
        shutil.copytree(source, root / "repo", ignore=shutil.ignore_patterns(".git"))
        lines = [
            f"FROM {case.image}",
            "USER root",
            "WORKDIR /opt/eval-case",
            "COPY repo/ /opt/eval-case/",
            'RUN ["python", "-m", "pip", "install", "pytest"]',
        ]
        lines += ["RUN " + json.dumps(list(cmd)) for cmd in case.install_cmds]
        lines += ["RUN chmod -R a+rX /opt/eval-case"]
        (root / "Dockerfile").write_text("\n".join(lines) + "\n", encoding="utf-8")
        try:
            result = subprocess.run(
                ["docker", "build", "--tag", image, str(root)],
                capture_output=True, text=True, timeout=1800,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxError(f"Docker image build failed: {type(exc).__name__}") from exc
        if result.returncode:
            raise SandboxError("Docker image build failed; inspect docker build output locally")


def load_prepared(case: Case, cache_root: Path = CACHE_ROOT) -> PreparedCase:
    root = Path(cache_root) / case.id
    try:
        data = json.loads((root / "prepared.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CaseError("case is not prepared") from exc
    bare = root / "repo.git"
    if not bare.is_dir() or not isinstance(data.get("sha"), str) or not isinstance(data.get("image"), str):
        raise CaseError("prepared cache is incomplete")
    if case.commit is not None and data["sha"] != case.commit.lower():
        raise CaseError("prepared cache does not match case commit")
    pinned = _git("--git-dir", str(bare), "rev-parse", "refs/heads/base").lower()
    if pinned != data["sha"]:
        raise CaseError("prepared base branch does not match case SHA")
    return PreparedCase(bare, data["sha"], data["image"])


def _export_pinned(bare: Path, sha: str, destination: Path) -> Path:
    _git("clone", "--no-checkout", str(bare), str(destination))
    _git("-C", str(destination), "checkout", "--detach", sha)
    return destination


def prepare_case(case: Case, *, cache_root: Path = CACHE_ROOT,
                 build_image: bool = True) -> PreparedCase:
    root = Path(cache_root)
    root.mkdir(parents=True, exist_ok=True)
    target = root / case.id
    if target.exists() or target.is_symlink():
        prepared = load_prepared(case, root)
        if build_image and not image_exists(prepared.image):
            with tempfile.TemporaryDirectory(prefix="emend-eval-export-") as temporary:
                _build_image(case, _export_pinned(prepared.bare, prepared.sha,
                                                  Path(temporary) / "export"), prepared.image)
        return prepared
    with tempfile.TemporaryDirectory(prefix=".prepare-", dir=root) as temporary:
        staging = Path(temporary)
        source = _source(case, staging)
        bare = staging / "repo.git"
        _git("clone", "--bare", "--no-hardlinks", str(source), str(bare))
        sha = (case.commit or _git("-C", str(source), "rev-parse", "HEAD")).lower()
        _git("--git-dir", str(bare), "cat-file", "-e", f"{sha}^{{commit}}")
        _git("--git-dir", str(bare), "update-ref", "refs/heads/base", sha)
        image = f"emend-eval-{case.id}:{sha[:12]}"
        if build_image:
            # Image contents must match the pinned commit, including local repos.
            _build_image(case, _export_pinned(bare, sha, staging / "export"), image)
            shutil.rmtree(staging / "export")
        (staging / "prepared.json").write_text(
            json.dumps({"sha": sha, "image": image}, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        # Move only our own staging artifacts; never overwrite another cache.
        if target.exists():
            raise CaseError("another process prepared this case concurrently")
        staging.rename(target)
    return PreparedCase(target / "repo.git", sha, image)

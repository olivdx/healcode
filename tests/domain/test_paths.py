import os

import pytest

from healcode.domain.paths import (
    DeniedPathError,
    UnsafePathError,
    apply_path_mappings,
    guarded_path,
    is_denied,
    normalize_frame_path,
    safe_join,
)


def test_normalize_frame_path_windows_and_dot_prefix():
    assert normalize_frame_path("src\\api\\user.py") == "src/api/user.py"
    assert normalize_frame_path("./src/x.py") == "src/x.py"
    assert normalize_frame_path("src//x.py") == "src/x.py"


def test_apply_path_mappings_strips_prefix():
    assert apply_path_mappings("/app/src/x.py", [{"from": "/app/", "to": ""}]) == "src/x.py"


def test_apply_path_mappings_no_match_unchanged():
    assert apply_path_mappings("src/x.py", [{"from": "/app/", "to": ""}]) == "src/x.py"


@pytest.mark.parametrize(
    "rel",
    [
        "../x",
        "a/../../x",
        "/etc/passwd",
        "\\etc\\passwd",
        "C:\\x",
        "C:x",
        "C:/x",
        "\\\\srv\\share\\x",
    ],
)
def test_safe_join_rejects_traversal_absolute_and_drive(tmp_path, rel):
    with pytest.raises(UnsafePathError):
        safe_join(tmp_path, rel)


def test_safe_join_accepts_either_separator(tmp_path):
    expected = (tmp_path / "src" / "x.py").resolve()
    assert safe_join(tmp_path, "src/x.py") == expected
    assert safe_join(tmp_path, "src\\x.py") == expected


def test_safe_join_rejects_symlink_escape(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    try:
        os.symlink(outside, root / "link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlink")
    with pytest.raises(UnsafePathError):
        safe_join(root, "link/x.py")


@pytest.mark.parametrize(
    "rel",
    [
        ".env",
        "config/.env.prod",
        ".github/workflows/ci.yml",
        ".git/config",
        "keys/id_rsa",
        "a.pem",
        "x/a.key",
        "k.p12",
        "secrets.yaml",
        "credentials.json",
        "config\\.env.prod",
        ".github/./workflows/ci.yml",
        ".github/x/../workflows/ci.yml",
        ".GIT/config",
        ".GitHub/Workflows/ci.yml",
        ".git /config",
        ".git./config",
        ".env ",
        ".env::$DATA",
        "KEYS/ID_RSA",
    ],
)
def test_is_denied(rel):
    assert is_denied(rel)


@pytest.mark.parametrize(
    "rel", ["src/app.py", "environment.py", "docs/github/x.md", "src/poetry_lock.py", "lock/yarn.py"]
)
def test_is_not_denied(rel):
    assert not is_denied(rel)


def test_guarded_path_happy_path(tmp_path):
    assert guarded_path(tmp_path, "src/app.py") == (tmp_path / "src" / "app.py").resolve()


def test_guarded_path_rejects_denied_and_escape(tmp_path):
    with pytest.raises(DeniedPathError):
        guarded_path(tmp_path, ".github/workflows/ci.yml")
    with pytest.raises(UnsafePathError):
        guarded_path(tmp_path, "../x")


def test_guarded_path_rejects_symlink_alias_to_denied_dir(tmp_path):
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    try:
        os.symlink(tmp_path / ".github" / "workflows", tmp_path / "ci", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlink")
    with pytest.raises(DeniedPathError):
        guarded_path(tmp_path, "ci/x.yml")


@pytest.mark.parametrize(
    "rel",
    [
        ".github/CODEOWNERS",
        ".github/dependabot.yml",
        ".github/actions/setup/action.yml",
        "sub/.github/workflows/x.yml",
        ".GITHUB/x",
        "poetry.lock",
        "web/package-lock.json",
        "web/yarn.lock",
        "pnpm-lock.yaml",
        "Pipfile.lock",
        "rust/Cargo.lock",
        "go.sum",
        "php/composer.lock",
        "Gemfile.lock",
        "POETRY.LOCK",
    ],
)
def test_is_denied_github_tree_and_lockfiles(rel):
    assert is_denied(rel)


@pytest.mark.parametrize("rel", ["a\x00b.py", "src/app.py\x00", "\x00", "x/\x00/../y.py"])
def test_safe_join_and_guarded_path_reject_nul_byte(tmp_path, rel):
    # OS-independent: on POSIX Path.resolve would raise a bare ValueError.
    with pytest.raises(UnsafePathError):
        safe_join(tmp_path, rel)
    with pytest.raises(UnsafePathError):
        guarded_path(tmp_path, rel)


def test_safe_join_converts_resolve_value_error(tmp_path, monkeypatch):
    from pathlib import Path

    def boom(self, strict=False):
        raise ValueError("embedded null byte")

    monkeypatch.setattr(Path, "resolve", boom)
    with pytest.raises(UnsafePathError):
        safe_join(tmp_path, "src/app.py")


def test_guarded_path_denies_lockfile_and_github(tmp_path):
    with pytest.raises(DeniedPathError):
        guarded_path(tmp_path, "poetry.lock")
    with pytest.raises(DeniedPathError):
        guarded_path(tmp_path, ".github/CODEOWNERS")

import os

import pytest

from healcode.domain.paths import (
    UnsafePathError,
    apply_path_mappings,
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
    ],
)
def test_is_denied(rel):
    assert is_denied(rel)


@pytest.mark.parametrize("rel", ["src/app.py", ".github/CODEOWNERS", "environment.py"])
def test_is_not_denied(rel):
    assert not is_denied(rel)

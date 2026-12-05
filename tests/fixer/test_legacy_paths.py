from emend.fixer.legacy_paths import make_path_resolver


def test_make_path_resolver_maps_existing_file(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x = 1\n")
    resolver = make_path_resolver(tmp_path, [{"from": "/srv/app/", "to": ""}])

    assert resolver("/srv/app/src/app.py") == "src/app.py"


def test_make_path_resolver_rejects_denied_file(tmp_path):
    (tmp_path / ".env").write_text("SECRET=value\n")
    resolver = make_path_resolver(tmp_path, [])

    assert resolver(".env") is None


def test_make_path_resolver_rejects_parent_and_absolute_paths(tmp_path):
    (tmp_path / "ok.txt").write_text("ok\n")
    resolver = make_path_resolver(tmp_path, [])

    assert resolver("../ok.txt") is None
    assert resolver(str(tmp_path / "ok.txt")) is None


def test_make_path_resolver_rejects_symlink_escape(tmp_path):
    outside = tmp_path.parent / "outside-secret.txt"
    outside.write_text("secret\n")
    try:
        (tmp_path / "link.txt").symlink_to(outside)
    except OSError:
        return
    resolver = make_path_resolver(tmp_path, [])

    assert resolver("link.txt") is None

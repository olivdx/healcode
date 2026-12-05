import pytest

from ai.core.error_context_collector import ErrorContextCollector, ErrorInfo


class FakeZoekt:
    def __init__(self):
        self.calls = []

    async def search_by_filename(self, filename):
        self.calls.append(filename)
        return [{"FileName": "main.py"}]


class RaisingZoekt:
    async def search_by_filename(self, filename):
        raise AssertionError("Zoekt must not be called in repo_root mode")


def _collector(zoekt):
    return ErrorContextCollector(
        zoekt,
        function_analyzer=None,
        context_summarizer=None,
        cache_manager=None,
        zoekt_search_manager=None,
    )


@pytest.mark.asyncio
async def test_legacy_parse_error_input_keeps_codebase_prefix(tmp_path, monkeypatch):
    (tmp_path / "codebase").mkdir()
    (tmp_path / "codebase" / "main.py").write_text("x = 1\nraise ValueError\n")
    monkeypatch.chdir(tmp_path)
    zoekt = FakeZoekt()

    errors = await _collector(zoekt).parse_error_input(
        'File "/srv/demo/main.py", line 2\nValueError:', "/srv/demo"
    )

    assert [error.file_path for error in errors] == ["./codebase/main.py"]
    assert zoekt.calls == ["main.py"]


@pytest.mark.asyncio
async def test_legacy_pattern_five_keeps_codebase_prefix(tmp_path, monkeypatch):
    (tmp_path / "codebase").mkdir()
    (tmp_path / "codebase" / "main.py").write_text("x = 1\n")
    monkeypatch.chdir(tmp_path)
    zoekt = FakeZoekt()

    errors = await _collector(zoekt).parse_error_input(
        "main.py:1: E: invalid value ^", "/srv/demo"
    )

    assert [error.file_path for error in errors] == ["./codebase/main.py"]
    assert zoekt.calls == ["main.py"]


@pytest.mark.asyncio
async def test_legacy_get_file_content_reads_codebase_relative_file(tmp_path, monkeypatch):
    (tmp_path / "codebase").mkdir()
    expected = "print('legacy')\n"
    (tmp_path / "codebase" / "main.py").write_text(expected)
    monkeypatch.chdir(tmp_path)

    content = await _collector(FakeZoekt())._get_file_content("main.py")

    assert content == expected


@pytest.mark.asyncio
async def test_repo_root_pattern_four_uses_resolved_repo_relative_path(tmp_path):
    (tmp_path / "main.py").write_text("x = 1\nraise ValueError\n")
    raw_paths = []

    def resolve(raw_path):
        raw_paths.append(raw_path)
        return "main.py"

    errors = await _collector(RaisingZoekt()).parse_error_input(
        'File "/srv/demo/main.py", line 2\nValueError:',
        "/srv/demo",
        repo_root=tmp_path,
        path_resolver=resolve,
    )

    assert [error.file_path for error in errors] == ["main.py"]
    assert raw_paths == ["/srv/demo/main.py"]


@pytest.mark.asyncio
async def test_repo_root_pattern_five_uses_resolved_repo_relative_path(tmp_path):
    (tmp_path / "main.py").write_text("x = 1\n")
    errors = await _collector(RaisingZoekt()).parse_error_input(
        "main.py:1: E: invalid value ^",
        "/srv/demo",
        repo_root=tmp_path,
        path_resolver=lambda raw_path: "main.py",
    )

    assert [error.file_path for error in errors] == ["main.py"]


@pytest.mark.asyncio
async def test_repo_root_uses_fallback_parser_when_patterns_do_not_match(tmp_path):
    (tmp_path / "main.py").write_text("x = 1\n")
    errors = await _collector(RaisingZoekt()).parse_error_input(
        "unstructured failure at main.py:1",
        "/srv/demo",
        repo_root=tmp_path,
    )

    assert [(error.file_path, error.line_number) for error in errors] == [("main.py", 1)]


@pytest.mark.asyncio
async def test_repo_root_unresolvable_path_is_skipped(tmp_path):
    errors = await _collector(RaisingZoekt()).parse_error_input(
        'File "/srv/demo/missing.py", line 2\nValueError:',
        "/srv/demo",
        repo_root=tmp_path,
        path_resolver=lambda raw_path: None,
    )

    assert errors == []


@pytest.mark.asyncio
async def test_legacy_unmatched_patterns_keep_iterator_behavior():
    errors = await _collector(FakeZoekt()).parse_error_input(
        "not a structured error", "/srv/demo"
    )

    assert errors == []


@pytest.mark.asyncio
async def test_repo_root_file_reads_reject_escape_large_and_non_utf8(tmp_path):
    collector = _collector(RaisingZoekt())
    (tmp_path / "ok.txt").write_text("ok\n")
    (tmp_path / "large.txt").write_bytes(b"x" * (1024 * 1024 + 1))
    (tmp_path / "binary.txt").write_bytes(b"\xff\xfe")

    assert await collector._get_file_content("ok.txt", tmp_path) == "ok\n"
    for path in ("../outside.txt", "large.txt", "binary.txt"):
        with pytest.raises(FileNotFoundError):
            await collector._get_file_content(path, tmp_path)


def test_cache_scope_changes_only_scoped_cache_keys():
    collector = _collector(FakeZoekt())
    error = ErrorInfo(
        error_type="ValueError",
        variable_or_symbol="",
        file_path="main.py",
        line_number=1,
    )

    legacy = collector.generate_cache_key(error, "hash")
    assert legacy == collector.generate_cache_key(error, "hash", None)
    assert legacy != collector.generate_cache_key(error, "hash", "project-a")
    assert collector.generate_cache_key(error, "hash", "project-a") != collector.generate_cache_key(
        error, "hash", "project-b"
    )


@pytest.mark.asyncio
async def test_repo_root_collection_requires_cache_scope(tmp_path):
    with pytest.raises(ValueError, match="cache_scope"):
        await _collector(RaisingZoekt()).collect_enhanced_context(
            "main.py:1: E: invalid value ^",
            "/srv/demo",
            repo_root=tmp_path,
        )

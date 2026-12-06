# Offline evaluation: B1 case preparation

Run from the repository root with the project environment (`poetry run python -m evaluation`).
This package is an offline research tool; Emend's worker does not import it.

## Case directory

`case.json` contains a safe lowercase `id`, `language: "python"`, `source`
(`commit-pair`, `mutation`, or `manual`), `contamination_risk` (`high` or `low`),
string `tags`, `repo` (local Git path or URL), optional full 40-character buggy
`commit`, base `image`, `target_tests`, and argument arrays `test_cmd` and
`regression_cmd`. The failing command contains `{target}`. `path_mappings`
maps absolute container prefixes such as `/case/` to repo-relative paths.
Optional `install_cmds` lists argument arrays executed while building the case
image. URL repositories require a pinned commit. Bundled manual fixtures may
use a plain source directory because Git does not track nested repositories.

`build-case` writes `error.json` (Emend `ErrorEvent`) and
`baseline_passing.json` (JUnit test names that pass on the buggy commit).
It requires one deterministic non-assertion failure in a source frame. The
`--allow-assertion` option explicitly permits assertion failures. Every listed
target is checked twice; the first failing target supplies `error.json`.

## Commands

```sh
poetry run python -m evaluation doctor evaluation/fixtures/zero_division
poetry run python -m evaluation prepare evaluation/fixtures/zero_division
poetry run python -m evaluation build-case evaluation/fixtures/zero_division
```

`prepare` creates `evaluation/.cache/<case-id>/repo.git` with `base` pinned to
the buggy SHA, then builds a case image. Network access is allowed while
preparing the image. `doctor` checks the daemon, image, and a disposable
networkless container. `build-case` uses `GitWorkspace` with a fresh temporary
workspace and executes tests twice in fresh copies, with no network, no
capabilities, limited CPU/memory/processes and a hard timeout.

Only bundled trusted fixtures may run locally:

```sh
poetry run python -m evaluation build-case evaluation/fixtures/zero_division \
  --sandbox local --i-trust-these-cases
```

This mode executes fixture code on the host and prints a warning. It never
activates automatically. B2 will add fix runs, scoring, results, and reporting.

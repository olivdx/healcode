# Offline evaluation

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
activates automatically.

## Add a case from a commit pair

Create a directory with `case.json`. Set `source` to `commit-pair`, `repo` to a
Git URL or local Git checkout, and `commit` to the full SHA of the buggy commit.
Set `image` to a Python base image and `install_cmds` to argument arrays for
dependencies needed by the test suite. `prepare` clones the repository into
an ignored local bare repo, pins `base` to that SHA, exports that exact tree,
and builds a per-case image. Build the case to capture a deterministic failing
test and passing baseline. Put an optional known fix in `fix.diff` to score
normalized diff equality; it is not used as a prompt or as a test oracle.

```sh
poetry run python -m evaluation prepare path/to/case
poetry run python -m evaluation build-case path/to/case
```

The run step fetches only from the prepared local `file://` bare repo. It does
not fetch from the original remote. Re-run `prepare` after changing a case's
buggy commit; a mismatched pinned SHA is rejected.

## Add a mutation case

Set `source` to `mutation` and point `repo` at a Git repository whose HEAD is
the buggy mutation (or pin its full SHA). Keep the original behavior in one or
more regression tests that pass on that buggy commit. The failing target should
raise an exception in source code. `build-case` rejects assertion-only errors
unless `--allow-assertion` is explicitly supplied. Record how the mutation was
made and its contamination risk in `tags` and `contamination_risk`.

## Run an experiment

The default plan interleaves three configurations per case, three repeats, a
single worker, and a fixed seed of 0. Case order is shuffled once; execution
uses repeats outer, cases middle, configurations inner. Dry runs read manifests
but call no LLM, Docker, or case tests. Its cost estimate assumes one quarter
of the primary context character budget as input tokens and the full output
token cap for every possible call. The call bound multiplies the patch-attempt
bound by the deferral cap because transient failures do not consume attempts.
Treat that estimate as an upper planning figure, not a bill.

```sh
poetry run python -m evaluation run evaluation/fixtures \
  --llm fake:evaluation/scripts/demo.json --dry-run --price-in 1 --price-out 2
poetry run python -m evaluation run evaluation/fixtures \
  --llm fake:evaluation/scripts/demo.json \
  --sandbox local --i-trust-these-cases \
  --output /tmp/emend-eval/results.jsonl --timeout-s 1
poetry run python -m evaluation report /tmp/emend-eval/results.jsonl \
  --output-dir /tmp/emend-eval
```

For real cases, use the default Docker sandbox and explicitly pass `--llm env`.
The harness reads `LLM_MODEL`, `LLM_TIMEOUT_S`, `LLM_MAX_OUTPUT_TOKENS`, and
`LLM_MAX_CONTEXT_CHARS` from the process environment; provider keys remain in
the provider integration. The CLI does not load `.env` by itself. No test or
scripted fake contacts a real provider. Runs use no network. Dependency setup
happens in `prepare`, where network access may be needed.

`--max-runs` and `--max-cost-usd` stop after a completed row. The latter needs
`--price-in` and `--price-out` per million tokens and stops if usage is unknown.
`--resume` appends only missing `(case, config, repeat, seed)` triples; existing
JSON lines are never rewritten. A circuit breaker stops after five consecutive
LLM unavailable, LLM timeout, or harness error outcomes by default. It can be
set with `--max-consecutive-failures`. Diff text is stored for manual review
unless `--no-store-diffs` is passed. Prompts and raw model replies are never
stored. `--keep-workdir` preserves temporary worktrees for debugging.

Fake scripts have a `cases` object mapping case id to response arrays and an
optional `overrides` object keyed `case|config|repeat`. Responses contain
`proposal` (JSON object) or `text`, optional metadata fields, or `error` set
to `timeout` or `unavailable`. See `evaluation/scripts/demo.json`.

## Read the report

`report.md` has pass rates, outcome counts, tag and contamination breakdowns,
and paired case-level comparisons against `window`; `summary.csv` is suitable
for further analysis. The paired bootstrap resamples cases, not individual
runs. The report prints a small-sample caveat below 20 cases and marks
intervals that include zero. A scripted demo deliberately assigns different
outcomes to configurations to exercise the machinery; its pass-rate gaps are
not evidence that one context mode performs better.

## Known limitations

Python only; cases must have an exception with a non-test source frame by
default, so assertion-only failures need an explicit override. LLM responses
can vary across repeats despite a fixed case order and seed. Benchmark cases
may be contaminated by training or public fixes. Small case sets give wide
uncertainty. `--workers` currently supports 1 so ordering and circuit breakers
are exact. The normalized ground-truth comparison ignores Git indices and
hunk offsets; passing tests remain the correctness oracle. The deliberate
stale-frame fixture has a built artifact with a removed source path, to
exercise the production `no_context` behavior.

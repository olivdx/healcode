# Offline evaluation

`evaluation/` compares context configurations on prepared error cases without opening a PR. It is a separate offline tool; nothing under `emend/` imports it. Its runner mirrors the production frame mapping, context construction, prompt, attempt feedback, patch guardrails and syntax check. It records outcomes and test results instead of writing `JobAttempt` rows or pushing branches. See [evaluation/README.md](../evaluation/README.md) for the case schema, commands and safety options.

The mirror uses production building blocks, including `build_context_ex`, `find_call_sites`, `build_dependency_context`, `build_prompt`, `apply_edits` and `check_syntax`. A test compares prompt sequences with production. A source hash stored in `evaluation/loop.py` is checked against `_JobRun._patch_loop`; if that method changes, the tripwire fails until the mirror has been reviewed and the hash deliberately updated. The evaluation does not mirror the later GitHub PR or impact-note step.

## Configurations

| Name | Primary context | Optional layers |
|---|---|---|
| `window` | Line windows | None |
| `function` | Enclosing function, with window fallback | None |
| `function+usage` | Function | Call sites |
| `function+deps` | Function | Dependencies |
| `function+deps+class` | Function | Dependencies, enclosing class |
| `function+usage+deps+class` | Function | Call sites, dependencies, enclosing class |

The default run selects the first three configurations, three repeats, one worker and seed 0. Runs interleave configurations within each case and repeat. The registry also accepts the three dependency configurations when selected explicitly.

## Outcomes and reports

| Category | Outcomes |
|---|---|
| Tests | `passed`, `tests_failed`, `regression` |
| Patch loop | `guardrail_rejected`, `invalid_proposal`, `syntax_error`, `edit_failed`, `llm_empty`, `no_context` |
| Availability | `llm_unavailable`, `llm_timeout`, `sandbox_timeout`, `harness_error` |

The runner writes one JSONL row per case/configuration/repeat, including attempt and call counts, LLM usage metadata, context and diff statistics, test summary, and the proposed diff unless `--no-store-diffs` is used. It does not store prompts or raw model replies. The report includes per-configuration outcomes and pass rates, paired per-case comparisons against `window`, and a small-sample caveat below 20 cases. `--resume` skips completed triples. A circuit breaker stops repeated availability or harness failures.

## Running and limits

Start with a dry run or a scripted fake; pass `--llm env` explicitly for a real provider. Case tests run in a fresh Docker container with networking disabled by default. The local sandbox option is an explicit exception for bundled trusted fixtures and executes tests on the host. `prepare` may need network access to fetch a pinned repository and build its image. The harness currently accepts Python cases only; assertion-only failures need an explicit override. LLM variation, contaminated public fixes and small case sets limit conclusions, even with repeated runs. The current runner supports one worker.

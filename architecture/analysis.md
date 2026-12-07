# Context and analysis layers

The fixer maps in-app stack frames to existing, allowed files in a per-job worktree. Each patch attempt builds primary context, then optional reference sections, before calling the LLM. The patch is still applied through the normal path and diff guardrails and checked for syntax; the repository's code is not executed. See [flows.md](flows.md#3-error--draft-pull-request) for the job sequence.

## Switches

| Process setting | Default | Effect |
|---|---|---|
| `CONTEXT_MODE` | `window` | `function` enables the function locator. If loading the locator fails, the worker logs the fallback and uses windows. |
| `RELATED_CONTEXT` | `off` | Comma-separated set of `usage`, `deps`, `class`; `off` must be alone. Every enabled layer needs function mode and a loaded locator. |
| `IMPACT_NOTE` | `off` | `on` requests an extra note only after a successful patch in PR mode. Other values fail worker startup. |
| `IMPACT_NOTE_TIMEOUT_S` | `60` | Limits the optional impact step to 10–300 seconds; invalid values fail worker startup. |

These are module constants read from the process environment. Docker Compose passes `.env` through `env_file`; outside Compose, export them before starting the worker. The startup INFO line reports effective settings, the impact timeout and the locator's loaded languages.

## Primary context

`build_context_ex` visits in-app frames deepest first and reads regular UTF-8 files of at most 1 MiB through `guarded_path`. A frame with a line number gets a window of 40 lines on either side. A frame without a line number gets up to the first 80 lines. In function mode, the locator selects the enclosing named function; the range must contain the frame line and be at most 150 lines. A missing, invalid or longer function range falls back to the line window. Overlapping ranges in a file are merged for rendering. The default primary budget is `LLM_MAX_CONTEXT_CHARS=60,000`; a block that will not fit is omitted. The result records each piece's path, range, kind and function name for optional layers.

Python function location uses `ast`; JavaScript, TypeScript, TSX and C++ use tree-sitter grammars when available. C++ function location covers named function definitions in `.cpp`, `.cc`, `.cxx`, `.hpp`, `.hh`, `.hxx` and `.h` files. A C++ parse error or an unrecognized declarator falls back to the line window. Java and Rust have no function locator here and use windows. Parsing source text does not import or execute repository modules.

## Optional reference context

| Layer | How it works | Limit |
|---|---|---|
| `usage` | `GitWorkspace.grep` searches tracked text for calls to the function name, then guarded reads select short windows. Definition and comment lines are dropped; a fixed blacklist excludes ambiguous names. Name matching can still find an unrelated function. | At most five sites, two per file, five lines on each side; `min(15,000, remaining after primary)` characters; 20 s. No remaining budget means no grep. |
| `deps` | Static parsing finds definitions referenced by a function piece in the same file or one resolved repository-local import. It renders signatures and short outlines as reference material. | At most eight definitions; shared budget with `class`; 20 s. |
| `class` | Static parsing finds the enclosing class of a function piece and renders a bounded skeleton, including method headers and selected fields. | Shared budget with `deps`; 20 s. |

The shared dependency/class budget is `min(10,000, max_context_chars // 5, remaining after primary and usage)` characters. Source reads use the same path guard and a 1 MiB file cap. Python dependency parsing uses `ast`; JavaScript, TypeScript and TSX use tree-sitter. C++ has function and optional usage context, but no dependency or class reference extraction. These layers require function pieces. Exceptions or timeouts in optional usage or dependency analysis omit that layer and do not defer or fail the job. Primary-context construction is outside those isolation blocks.

The prompt puts primary code in `<code_context>`, call sites in `<related_context>`, and definitions and class outlines in `<dependency_context>`. The optional sections are described as reference material. Delimiter names inside untrusted text are escaped; the patch guardrails and retry path do not change.

## Impact note

With `IMPACT_NOTE=on`, PR mode requests a second model reply after the patch succeeds, using the final successful attempt's diff. The diff paths are checked against guarded edit paths. The reply must satisfy the bounded JSON contract for summary, risk, behavior changes and review hints. The renderer sanitizes model text, uses fixed risk labels and adds a fixed unverified footer. The whole step uses `IMPACT_NOTE_TIMEOUT_S` (default 60 seconds); errors omit the note and the normal draft PR proceeds. Branch-only mode skips it. The note is model-generated and not verified by running code.

## Limits and exclusions

Import resolution handles a bounded set of repository-local Python and relative JavaScript/TypeScript imports. It does not resolve path aliases or dynamic imports, follow more than one dependency level, or trace inheritance chains beyond the shown enclosing class. Call-site matching is name-based and can select unrelated functions. See [operations.md](operations.md#limits-and-timeouts) for all budgets.

C++ syntax checks use tree-sitter without a preprocessor or compiler. Macros and conditional compilation can produce parse errors in valid source, while a successful parse cannot detect missing includes, type errors or build failures. A `.h` file is parsed as C++ even if a repository also uses C headers. The worker never builds or runs the repository.

The v2 fixer does not use the legacy Zoekt index, so call-site search stays within the job's worktree. It does not run the legacy workflow graph, because the worker owns attempts and transient deferral. It does not use broader legacy class-schema extraction, because this layer renders only bounded definitions needed as reference context. It does not use the legacy LLM or file-editing path, so the v2 prompt, patch guardrails and per-job worktree remain the execution path. The legacy packages remain for reference and [the import-boundary test](../tests/test_no_legacy_imports.py) checks that `emend/` does not import them.

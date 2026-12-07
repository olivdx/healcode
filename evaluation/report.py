"""Deterministic summaries and case-paired comparisons from results.jsonl."""

from __future__ import annotations

import csv
import json
import random
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from evaluation.configurations import CONFIGURATIONS
from evaluation.runner import OUTCOMES


def _mean(values: list[float | int]) -> float | None:
    return statistics.mean(values) if values else None


def _fmt(value: float | None, digits: int = 3) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}"


def _usage(rows: list[dict[str, Any]], key: str) -> float | None:
    values = []
    for row in rows:
        calls = row.get("attempts", [])
        if not calls or any(call.get(key) is None for call in calls):
            continue
        values.append(sum(call[key] for call in calls))
    return _mean(values)


def _case_rates(rows: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    grouped: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
        grouped[row["config"]][row["case_id"]].append(row)
    return {config: {case: sum(r["outcome"] == "passed" for r in repeats) / len(repeats)
                     for case, repeats in cases.items()} for config, cases in grouped.items()}


def _bootstrap(differences: list[float], seed: int) -> tuple[float, float]:
    rng = random.Random(seed)
    n = len(differences)
    means = sorted(sum(rng.choice(differences) for _ in range(n)) / n for _ in range(2000))
    return means[int(0.025 * len(means))], means[int(0.975 * len(means)) - 1]


def render_report(rows: list[dict[str, Any]], seed: int = 0) -> tuple[str, str]:
    if not rows:
        raise ValueError("results.jsonl is empty")
    configs = [name for name in CONFIGURATIONS if any(r["config"] == name for r in rows)]
    configs += sorted({r["config"] for r in rows} - set(configs))
    cases = sorted({r["case_id"] for r in rows})
    lines = ["# Emend offline evaluation", ""]
    if len(cases) < 20:
        lines += [f"**SMALL SAMPLE: {len(cases)} cases. Treat all differences as exploratory.**", ""]
    lines += [f"Cases: {len(cases)}. Runs: {len(rows)}. Bootstrap seed: {seed}.", "",
              "## Results by configuration", "",
              "| Config | Cases | Runs | Pass@1 | Pass@final | Mean attempts | Mean in | Mean out | Mean reasoning | Mean LLM ms | Cost USD |",
              "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    summary_rows = []
    for name in configs:
        subset = [row for row in rows if row["config"] == name]
        n = len(subset)
        n_cases = len({row["case_id"] for row in subset})
        p1 = sum(bool(row.get("first_attempt_pass")) for row in subset) / n
        final = sum(row["outcome"] == "passed" for row in subset) / n
        attempts = _mean([row.get("attempts_recorded", 0) for row in subset])
        latency = _usage(subset, "latency_ms")
        costs = [row.get("estimated_cost_usd") for row in subset]
        cost = sum(costs) if all(value is not None for value in costs) else None
        data = {
            "config": name, "cases": n_cases, "runs": n,
            "pass_at_1": p1, "pass_at_final": final,
            "mean_attempts": attempts,
            "mean_tokens_in": _usage(subset, "tokens_in"),
            "mean_tokens_out": _usage(subset, "tokens_out"),
            "mean_tokens_reasoning": _usage(subset, "tokens_reasoning"),
            "mean_llm_ms": latency, "estimated_cost_usd": cost,
        }
        summary_rows.append(data)
        lines.append(
            f"| {name} | {n_cases} | {n} | {_fmt(p1)} | {_fmt(final)} | "
            f"{_fmt(attempts)} | {_fmt(data['mean_tokens_in'])} | "
            f"{_fmt(data['mean_tokens_out'])} | {_fmt(data['mean_tokens_reasoning'])} | "
            f"{_fmt(latency)} | {_fmt(cost, 4)} |"
        )
    lines += ["", "Pass rates use runs as the denominator; each row shows its case and run count.", "",
              "## Outcome counts", ""]
    used_outcomes = [name for name in sorted(OUTCOMES) if any(r["outcome"] == name for r in rows)]
    lines += ["| Config | " + " | ".join(used_outcomes) + " |",
              "|---|" + "---:|" * len(used_outcomes)]
    for name in configs:
        counts = Counter(row["outcome"] for row in rows if row["config"] == name)
        lines.append("| " + name + " | " + " | ".join(str(counts[outcome]) for outcome in used_outcomes) + " |")
    lines += ["", "## Paired comparison with window", "",
              "Per-case pass rates average repeats before comparing configurations. "
              "The interval resamples cases, not runs.", "",
              "| Config | Paired cases | Wins | Losses | Ties | Mean Δ pass rate | 95% CI |",
              "|---|---:|---:|---:|---:|---:|---:|"]
    rates = _case_rates(rows)
    baseline = rates.get("window", {})
    for name in configs:
        if name == "window":
            continue
        shared = sorted(set(baseline) & set(rates[name]))
        diffs = [rates[name][case] - baseline[case] for case in shared]
        wins, losses, ties = (sum(d > 0 for d in diffs), sum(d < 0 for d in diffs),
                              sum(d == 0 for d in diffs))
        ci = _bootstrap(diffs, seed) if diffs else None
        label = f"[{_fmt(ci[0])}, {_fmt(ci[1])}]" if ci else "n/a"
        if ci and ci[0] <= 0 <= ci[1]:
            label += " (includes 0)"
        lines.append(f"| {name} | {len(shared)} | {wins} | {losses} | {ties} | "
                     f"{_fmt(_mean(diffs))} | {label} |")
    disagree = [case for case in cases if len({rates[name].get(case) for name in configs
                                               if case in rates.get(name, {})}) > 1]
    lines += ["", "## Cases where configurations disagree", "",
              ", ".join(disagree) if disagree else "None.", "",
              "## Breakdown by tag", ""]
    def breakdown(field: str) -> list[str]:
        groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            values = row.get(field, []) if field == "tags" else [row.get(field, "unknown")]
            for value in set(values):
                groups[(str(value), row["config"])].append(row)
        out = ["| Group | Config | Cases | Runs | Pass@final |", "|---|---|---:|---:|---:|"]
        for (group, name), subset in sorted(groups.items()):
            out.append(f"| {group} | {name} | {len({r['case_id'] for r in subset})} | "
                       f"{len(subset)} | {_fmt(sum(r['outcome'] == 'passed' for r in subset) / len(subset))} |")
        return out
    lines += breakdown("tags")
    lines += ["", "## Breakdown by contamination risk", ""] + breakdown("contamination_risk")
    lines += ["", "Missing token usage leaves cost as n/a; output tokens already include reasoning "
              "for providers where that relationship is known.", ""]

    import io

    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=list(summary_rows[0]))
    writer.writeheader()
    writer.writerows(summary_rows)
    return "\n".join(lines), buffer.getvalue()


def write_report(results: Path, destination: Path, seed: int = 0) -> tuple[Path, Path]:
    rows = [json.loads(line) for line in results.read_text(encoding="utf-8").splitlines() if line]
    report, csv_text = render_report(rows, seed)
    destination.mkdir(parents=True, exist_ok=True)
    md = destination / "report.md"
    csv_path = destination / "summary.csv"
    md.write_text(report, encoding="utf-8")
    csv_path.write_text(csv_text, encoding="utf-8")
    return md, csv_path

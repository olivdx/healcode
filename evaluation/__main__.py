"""B1 case preparation and capture CLI: python -m evaluation ..."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from evaluation.build_case import build_case
from evaluation.configurations import CONFIGURATIONS
from evaluation.prepare import load_prepared, prepare_case
from evaluation.loop import LoopOptions
from evaluation.report import write_report
from evaluation.runner import RunOptions, discover_cases, run_experiment
from evaluation.sandbox import SandboxError, docker_info, image_exists, run_throwaway
from evaluation.schema import CaseError, load_case


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evaluation")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("doctor", "prepare", "build-case"):
        command = sub.add_parser(name)
        command.add_argument("case", type=Path)
        if name == "build-case":
            command.add_argument("--sandbox", choices=("docker", "local"), default="docker")
            command.add_argument("--i-trust-these-cases", action="store_true")
            command.add_argument("--allow-assertion", action="store_true")
            command.add_argument("--timeout-s", type=float, default=120)
    run = sub.add_parser("run")
    guardrail_defaults = LoopOptions()
    run.add_argument("cases", nargs="+", type=Path)
    run.add_argument("--output", type=Path, default=Path("results.jsonl"))
    run.add_argument("--llm", help="env, or fake:<JSON file>")
    run.add_argument("--configs", default="window,function,function+usage",
                     help="comma-separated configurations: " + ", ".join(CONFIGURATIONS))
    run.add_argument("--repeats", type=int, default=3)
    run.add_argument("--workers", type=int, default=1)
    run.add_argument("--seed", type=int, default=0)
    run.add_argument("--max-attempts", type=int, default=guardrail_defaults.max_attempts)
    run.add_argument("--max-files", type=int, default=guardrail_defaults.max_files)
    run.add_argument("--max-diff-lines", type=int, default=guardrail_defaults.max_diff_lines)
    run.add_argument("--max-context-chars", type=int)
    run.add_argument("--max-deferrals", type=int, default=5)
    run.add_argument("--max-consecutive-failures", type=int, default=5)
    run.add_argument("--max-runs", type=int)
    run.add_argument("--max-cost-usd", type=float)
    run.add_argument("--price-in", type=float)
    run.add_argument("--price-out", type=float)
    run.add_argument("--max-output-tokens", type=int)
    run.add_argument("--llm-timeout-s", type=float)
    run.add_argument("--timeout-s", type=float, default=120)
    run.add_argument("--sandbox", choices=("docker", "local"), default="docker")
    run.add_argument("--i-trust-these-cases", action="store_true")
    run.add_argument("--no-store-diffs", action="store_true")
    run.add_argument("--keep-workdir", action="store_true")
    run.add_argument("--resume", action="store_true")
    run.add_argument("--dry-run", action="store_true")
    report = sub.add_parser("report")
    report.add_argument("results", type=Path)
    report.add_argument("--output-dir", type=Path, default=Path("."))
    report.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            max_output_tokens = args.max_output_tokens if args.max_output_tokens is not None else int(
                os.environ.get("LLM_MAX_OUTPUT_TOKENS", "4096"))
            llm_timeout_s = args.llm_timeout_s if args.llm_timeout_s is not None else float(
                os.environ.get("LLM_TIMEOUT_S", "300"))
            max_context_chars = args.max_context_chars if args.max_context_chars is not None else int(
                os.environ.get("LLM_MAX_CONTEXT_CHARS", "60000"))
            options = RunOptions(
                repeats=args.repeats, workers=args.workers,
                configs=tuple(part.strip() for part in args.configs.split(",")),
                seed=args.seed, llm=args.llm, sandbox=args.sandbox,
                trusted=args.i_trust_these_cases, max_runs=args.max_runs,
                max_cost_usd=args.max_cost_usd, price_in=args.price_in,
                price_out=args.price_out,
                max_consecutive_failures=args.max_consecutive_failures,
                timeout_s=args.timeout_s, max_output_tokens=max_output_tokens,
                llm_timeout_s=llm_timeout_s, no_store_diffs=args.no_store_diffs,
                keep_workdir=args.keep_workdir, dry_run=args.dry_run, resume=args.resume,
                loop=LoopOptions(args.max_attempts, args.max_files, args.max_diff_lines,
                                 max_context_chars, args.max_deferrals),
            )
            written, reason = asyncio.run(run_experiment(
                discover_cases(args.cases), options, args.output))
            if not options.dry_run:
                print(f"wrote {written} runs to {args.output}")
                if reason:
                    print(f"stopped: {reason}")
            return 0
        if args.command == "report":
            md, csv_path = write_report(args.results, args.output_dir, args.seed)
            print(f"report: {md}\nsummary: {csv_path}")
            return 0
        case = load_case(args.case)
        if args.command == "doctor":
            docker_info()
            prepared = prepare_case(case)
            if not image_exists(prepared.image):
                raise SandboxError("prepared Docker image is missing")
            run_throwaway(prepared.image)
            print(f"docker ready: {prepared.image}")
        elif args.command == "prepare":
            prepared = prepare_case(case)
            print(f"prepared {case.id} base={prepared.sha} image={prepared.image}")
        else:
            if args.sandbox == "local" and not args.i_trust_these_cases:
                raise SandboxError("local mode requires --i-trust-these-cases")
            if args.sandbox == "local":
                print("WARNING: executing trusted bundled fixture code on this host", file=sys.stderr)
                prepared = prepare_case(case, build_image=False)
            else:
                prepared = load_prepared(case)
            event = build_case(case, prepared, sandbox=args.sandbox,
                               trusted=args.i_trust_these_cases,
                               allow_assertion=args.allow_assertion,
                               timeout_s=args.timeout_s)
            print(f"built {case.id}: {event.exception_type}; frames={len(event.frames)}")
        return 0
    except (CaseError, SandboxError, ValueError, OSError) as exc:
        print(f"evaluation: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

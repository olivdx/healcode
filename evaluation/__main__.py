"""B1 case preparation and capture CLI: python -m evaluation ..."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from evaluation.build_case import build_case
from evaluation.prepare import load_prepared, prepare_case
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
    args = parser.parse_args(argv)
    try:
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
    except (CaseError, SandboxError) as exc:
        print(f"evaluation: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

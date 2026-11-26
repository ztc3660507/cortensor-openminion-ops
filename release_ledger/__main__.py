"""Run Release Ledger against the demo history or two commits in a repository."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from .git_evidence import EvidenceError, GitEvidence
from .sample import create_sample
from .settings import MODES, ConfigError, load_settings
from .workflow import EXIT_CODES, Attempt, Audit, audit_release


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(EXIT_CODES["INCONCLUSIVE"], f"{self.prog}: {message}\n")


def parser() -> ArgumentParser:
    cli = ArgumentParser(prog="python -m release_ledger", description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="audit a reproducible two-commit sample")
    demo.add_argument("--exercise-retry", action="store_true", help="inject one wrong verdict in local replay")
    audit = commands.add_parser("audit", help="audit changed workflows in a local repository")
    audit.add_argument("--repo", type=Path, default=Path.cwd(), help="repository root (default: current directory)")
    audit.add_argument("--base", required=True, help="base commit or ref")
    audit.add_argument("--head", default="HEAD", help="head commit or ref (default: HEAD)")
    for command in (demo, audit):
        command.add_argument("--mode", choices=MODES, help="override LEDGER_MODE")
        command.add_argument("--env-file", type=Path, help="configuration file (default: .env in this directory)")
        command.add_argument("--output", type=Path, help="write the report here (default: stdout)")
    return cli


def _progress(attempt: Attempt) -> None:
    print(
        f"[{attempt.stage} #{attempt.number}] {attempt.status.upper()} "
        f"{attempt.detail} ({attempt.elapsed_ms} ms)",
        file=sys.stderr,
        flush=True,
    )


def _write_report(report: Audit, target: Path | None) -> None:
    data = json.dumps(report.payload(), ensure_ascii=True, indent=2) + "\n"
    if target is None:
        sys.stdout.write(data)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = None
    try:
        with NamedTemporaryFile(
            mode="w", dir=target.parent, encoding="utf-8", newline="\n", prefix=".ledger-", delete=False,
        ) as handle:
            staged = Path(handle.name)
            handle.write(data)
        staged.replace(target)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
    print(f"Report written to {target}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    diagnose = getattr(args, "exercise_retry", False)
    try:
        if args.mode != "local" and args.env_file is not None and not args.env_file.is_file():
            raise ConfigError("The selected configuration file does not exist.")
        settings = load_settings(args.env_file or Path(".env"), args.mode)
        if diagnose and not settings.is_replay:
            raise ConfigError("Use --exercise-retry with --mode local.")
        print(f"Release Ledger | {settings.mode} | {settings.model}", file=sys.stderr, flush=True)
        if args.command == "demo":
            with TemporaryDirectory(prefix="release-ledger-demo-") as scratch:
                root, base, head = create_sample(Path(scratch) / "release-ledger-demo")
                report = audit_release(
                    GitEvidence(root), base, head, settings, exercise_retry=diagnose, on_attempt=_progress,
                )
        else:
            report = audit_release(GitEvidence(args.repo), args.base, args.head, settings, on_attempt=_progress)
        _write_report(report, args.output)
    except (ConfigError, EvidenceError) as exc:
        print(f"INCONCLUSIVE | {exc}", file=sys.stderr)
        return EXIT_CODES["INCONCLUSIVE"]
    except (OSError, UnicodeError):
        print("INCONCLUSIVE | Could not read configuration, prepare the workspace, or write the report.", file=sys.stderr)
        return EXIT_CODES["INCONCLUSIVE"]
    code = EXIT_CODES[report.decision]
    print(f"{report.decision} (exit {code}) | {report.reason}", file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())

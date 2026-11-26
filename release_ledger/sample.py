"""Create a small synthetic Git history for the reproducible demo."""

from __future__ import annotations

import subprocess
from pathlib import Path

from .git_evidence import EvidenceError, git_env, git_executable

BASE_WORKFLOW = """name: Publish handbook
on: workflow_dispatch
permissions:
  contents: read
jobs:
  package:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683
      - run: echo Packaging the handbook
"""

CHANGED_WORKFLOW = """name: Publish handbook
on: workflow_dispatch
permissions: write-all
jobs:
  package:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: echo Packaging the handbook
"""


def create_sample(root: Path, git: str | None = None) -> tuple[Path, str, str]:
    executable = git_executable(git)
    root.mkdir(parents=True)

    def run(*args: str, date: str = "2026-11-20T10:00:00Z") -> None:
        env = git_env()
        env.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
        try:
            subprocess.run(
                [
                    executable, "-C", str(root), "-c", "user.name=Release Ledger Sample",
                    "-c", "user.email=demo@example.invalid", "-c", "core.autocrlf=false",
                    "-c", "commit.gpgsign=false", *args,
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise EvidenceError("Could not create the sample Git history.") from exc

    run("init", "-q", "-b", "main", "--object-format=sha1", "--template=")
    workflow = root / ".github" / "workflows" / "publish.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(BASE_WORKFLOW, encoding="utf-8", newline="\n")
    run("add", "--", ".github/workflows/publish.yml")
    run("commit", "-qm", "Add the pinned publish workflow")
    workflow.write_text(CHANGED_WORKFLOW, encoding="utf-8", newline="\n")
    run("add", "--", ".github/workflows/publish.yml")
    run("commit", "-qm", "Update the publish workflow", date="2026-11-20T11:00:00Z")
    return root, "HEAD^", "HEAD"

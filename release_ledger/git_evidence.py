"""Read workflow changes directly from two immutable Git commits."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

WORKFLOW_ROOT = ".github/workflows/"
MAX_WORKFLOWS = 32
MAX_BLOB_BYTES = 64 * 1024
OBJECT_ID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")


class EvidenceError(Exception):
    """The requested scope could not be verified."""


@dataclass(frozen=True)
class Change:
    path: str
    status: str
    blob: str | None


@dataclass(frozen=True)
class Snapshot:
    base: str
    head: str
    changes: tuple[Change, ...]


def git_executable(path: str | None = None) -> str:
    configured = path or os.environ.get("RELEASE_LEDGER_GIT") or "git"
    executable = shutil.which(configured)
    if executable is None:
        raise EvidenceError("Git is required. Put git on PATH or set RELEASE_LEDGER_GIT.")
    return str(Path(executable).resolve())


def git_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_ATTR_NOSYSTEM="1",
    )
    return env


class GitEvidence:
    def __init__(self, root: Path, git: str | None = None):
        self.root = root.resolve(strict=True)
        self.git = git_executable(git)
        if not self.root.is_dir():
            raise EvidenceError("The repository path must be a directory.")

    def _read(self, *args: str, failure: str) -> bytes:
        try:
            result = subprocess.run(
                [self.git, "-C", str(self.root), "--literal-pathspecs", *args],
                env=git_env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=10,
                check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise EvidenceError(failure) from exc
        return result.stdout

    def _commit(self, ref: str, label: str) -> str:
        if not ref or ref.startswith("-") or len(ref) > 256 or any(ord(c) < 32 for c in ref):
            raise EvidenceError(f"The {label} ref is invalid.")
        raw = self._read(
            "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}",
            failure=f"Could not resolve the {label} ref to a local commit.",
        )
        oid = raw.decode("ascii").strip()
        if not OBJECT_ID.fullmatch(oid):
            raise EvidenceError(f"Git returned an invalid {label} commit ID.")
        return oid

    def snapshot(self, base_ref: str, head_ref: str) -> Snapshot:
        prefix = self._read("rev-parse", "--show-prefix", failure="Could not open the local Git repository.")
        if prefix.strip():
            raise EvidenceError("Use the repository root as --repo so the workflow scope is complete.")
        base, head = self._commit(base_ref, "base"), self._commit(head_ref, "head")
        raw = self._read(
            "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
            "--name-status", "-z", base, head, "--", WORKFLOW_ROOT,
            failure="Could not compare the two commits.",
        )
        try:
            fields = raw.decode("utf-8").split("\x00")[:-1]
        except UnicodeDecodeError as exc:
            raise EvidenceError("The workflow diff contains a path that is not UTF-8.") from exc
        changes = []
        for kind, path in zip(fields[::2], fields[1::2], strict=True):
            relative = path.removeprefix(WORKFLOW_ROOT)
            if not path.startswith(WORKFLOW_ROOT) or "/" in relative or not relative.endswith((".yml", ".yaml")):
                continue
            if any(ord(c) < 32 or ord(c) == 127 for c in path):
                raise EvidenceError("A changed workflow path contains control characters.")
            if len(changes) >= MAX_WORKFLOWS:
                raise EvidenceError(f"The comparison exceeds {MAX_WORKFLOWS} changed workflows.")
            if kind == "D":
                changes.append(Change(path, "deleted", None))
                continue
            if kind not in {"A", "M", "T"}:
                raise EvidenceError("Git returned an unsupported workflow change type.")
            status = "added" if kind == "A" else "modified"
            changes.append(Change(path, status, self._workflow_blob(head, path)))
        return Snapshot(base, head, tuple(sorted(changes, key=lambda c: c.path)))

    def _workflow_blob(self, commit: str, path: str) -> str:
        raw = self._read(
            "ls-tree", "-z", commit, "--", path,
            failure="Could not read a committed workflow tree entry.",
        )
        header, separator, actual = raw.rstrip(b"\x00").partition(b"\t")
        fields = header.split()
        if not separator or actual != path.encode("utf-8") or len(fields) != 3:
            raise EvidenceError("Could not identify a committed workflow blob.")
        mode, kind, sha = fields
        if mode not in {b"100644", b"100755"} or kind != b"blob":
            raise EvidenceError("A changed workflow is not a regular committed file.")
        oid = sha.decode("ascii")
        if not OBJECT_ID.fullmatch(oid):
            raise EvidenceError("Git returned an invalid workflow blob ID.")
        return oid

    def contents(self, blob: str) -> str:
        if not OBJECT_ID.fullmatch(blob):
            raise EvidenceError("Invalid workflow blob ID.")
        size = self._read("cat-file", "-s", blob, failure="Could not read workflow blob size.")
        if int(size) > MAX_BLOB_BYTES:
            raise EvidenceError(f"A changed workflow exceeds {MAX_BLOB_BYTES // 1024} KiB.")
        raw = self._read("cat-file", "blob", blob, failure="Could not read a committed workflow.")
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise EvidenceError("A changed workflow is not UTF-8.") from exc

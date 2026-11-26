import re

import pytest

from release_ledger.git_evidence import MAX_BLOB_BYTES, MAX_WORKFLOWS, EvidenceError, GitEvidence
from release_ledger.sample import BASE_WORKFLOW, CHANGED_WORKFLOW

PATH = ".github/workflows/publish.yml"


def test_snapshot_uses_immutable_objects_even_if_worktree_and_index_differ(sample_repo, git, monkeypatch):
    repo, base, head = sample_repo
    (repo.root / PATH).write_text(BASE_WORKFLOW, encoding="utf-8")
    git("add", "--", PATH)
    (repo.root / PATH).write_text("not YAML", encoding="utf-8")
    monkeypatch.setenv("GIT_DIR", "not-this-repository")

    snapshot = repo.snapshot(base, head)

    assert snapshot.base == git("rev-parse", base)
    assert snapshot.head == git("rev-parse", head)
    assert snapshot.base != snapshot.head
    change, = snapshot.changes
    assert (change.path, change.status) == (PATH, "modified")
    assert re.fullmatch(r"[a-f0-9]{40}", change.blob)
    assert repo.contents(change.blob) == CHANGED_WORKFLOW


def test_snapshot_inventories_added_and_deleted_workflows_only(sample_repo, git):
    repo, _, _ = sample_repo
    added = ".github/workflows/部署 job.yaml"
    git("rm", "--", PATH)
    (repo.root / added).parent.mkdir(parents=True, exist_ok=True)
    (repo.root / added).write_text(BASE_WORKFLOW, encoding="utf-8", newline="\n")
    (repo.root / "notes.yml").write_text(CHANGED_WORKFLOW, encoding="utf-8")
    (repo.root / ".github/workflows/archive").mkdir()
    (repo.root / ".github/workflows/archive/old.yaml").write_text(CHANGED_WORKFLOW, encoding="utf-8")
    git("add", "--", ".")
    git("commit", "-qm", "Replace publish workflow")

    deleted, new = repo.snapshot("HEAD^", "HEAD").changes

    assert (deleted.path, deleted.status, deleted.blob) == (PATH, "deleted", None)
    assert (new.path, new.status) == (added, "added")
    assert repo.contents(new.blob) == BASE_WORKFLOW
    assert repo.snapshot("HEAD", "HEAD").changes == ()


@pytest.mark.parametrize("ref", ["-HEAD", "", "HEAD\n", "x" * 257, "no-such-ref"])
def test_invalid_base_is_an_evidence_failure(sample_repo, ref):
    repo, _, head = sample_repo
    with pytest.raises(EvidenceError, match="base ref"):
        repo.snapshot(ref, head)


def test_subdirectory_cannot_turn_a_workflow_change_into_an_empty_scope(sample_repo):
    repo, base, head = sample_repo
    with pytest.raises(EvidenceError, match="repository root"):
        GitEvidence(repo.root / ".github").snapshot(base, head)


def test_git_symlink_workflow_cannot_read_a_worktree_target(sample_repo, git):
    repo, _, _ = sample_repo
    blob = git("hash-object", "-w", "--stdin", input_text="../elsewhere\n")
    git("update-index", "--cacheinfo", f"120000,{blob},{PATH}")
    git("commit", "-qm", "Change file type")
    with pytest.raises(EvidenceError, match="regular committed file"):
        repo.snapshot("HEAD^", "HEAD")


@pytest.mark.parametrize(("contents", "failure"), [(b"\xff", "not UTF-8"), (b"x" * (MAX_BLOB_BYTES + 1), "64 KiB")])
def test_invalid_workflow_blob_is_rejected(sample_repo, git, contents, failure):
    repo, _, _ = sample_repo
    (repo.root / PATH).write_bytes(contents)
    git("add", "--", PATH)
    git("commit", "-qm", "Commit unsupported bytes")
    change, = repo.snapshot("HEAD^", "HEAD").changes
    with pytest.raises(EvidenceError, match=failure):
        repo.contents(change.blob)


def test_workflow_count_is_bounded(sample_repo, git):
    repo, _, _ = sample_repo
    for index in range(MAX_WORKFLOWS + 1):
        (repo.root / f".github/workflows/fixture{index}.yml").write_text(BASE_WORKFLOW, encoding="utf-8")
    git("add", "--", ".github/workflows")
    git("commit", "-qm", "Add many workflows")
    with pytest.raises(EvidenceError, match=f"exceeds {MAX_WORKFLOWS}"):
        repo.snapshot("HEAD^", "HEAD")

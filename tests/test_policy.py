import pytest

from release_ledger.git_evidence import EvidenceError, GitEvidence
from release_ledger.policy import MAX_FINDINGS, check_workflow, run_checks
from release_ledger.sample import BASE_WORKFLOW, CHANGED_WORKFLOW, create_sample


def test_regressions_have_exact_rules_lines_and_priorities(sample_repo):
    repo, base, head = sample_repo
    evidence = run_checks(repo, repo.snapshot(base, head))

    assert evidence.decision == "HOLD"
    assert [(f.id, f.rule, f.severity, f.line) for f in evidence.findings] == [
        ("F01", "RL01", "blocker", 3),
        ("F02", "RL03", "warning", 6),
        ("F03", "RL02", "blocker", 8),
    ]
    assert all(f.path == ".github/workflows/publish.yml" for f in evidence.findings)
    assert all(f.remediation for f in evidence.findings)


def test_evidence_digest_stable_across_sample_checkouts(sample_repo, tmp_path):
    repo, base, head = sample_repo
    second_root, _, _ = create_sample(tmp_path / "different-location")
    second_repo = GitEvidence(second_root)

    assert run_checks(repo, repo.snapshot(base, head)).digest == run_checks(
        second_repo, second_repo.snapshot(base, head)
    ).digest


@pytest.mark.parametrize("permissions", ["read-all", "{}", "{contents: read}"])
def test_pins_and_explicit_timeouts_are_accepted(permissions):
    source = BASE_WORKFLOW.replace("permissions:\n  contents: read", f"permissions: {permissions}")
    assert check_workflow(source) == []


def test_reusable_workflows_job_permissions_and_local_action_handling():
    workflows = """jobs:
  reusable:
    uses: org/project/.github/workflows/build.yml@main
    permissions: write-all
  local:
    timeout-minutes: 10
    steps:
      - uses: ./own/action
      - uses: docker://alpine:latest
"""
    assert [(rule.id, line) for rule, line in check_workflow(workflows)] == [("RL02", 3), ("RL01", 4)]


@pytest.mark.parametrize(("source", "message"), [
    ("jobs: [\n", "could not be parsed"),
    ("jobs: {}\n", "at least one job"),
    ("jobs: {build: {steps: []}}", "nonempty YAML sequence"),
    ("jobs: {build: {steps: [{uses: []}]}}", "nonempty scalar"),
    ("jobs: {build: {steps: [{}], permissions: null}}", "permissions field"),
    ("jobs: {build: {steps: [{}], steps: [{}]}}", "duplicate key"),
    ("jobs: {build: {steps: [], <<: {steps: [{}]}}}", "unsupported key or merge"),
    ("job: &job {steps: [{}]}\njobs: {build: *job}", "aliases require manual review"),
])
def test_ambiguous_workflows_are_evidence_failures(source, message):
    with pytest.raises(EvidenceError, match=message):
        check_workflow(source)


def test_excess_findings_fail_without_returning_a_partial_pass(sample_repo, git):
    repo, _, _ = sample_repo
    path = repo.root / ".github/workflows/publish.yml"
    content = CHANGED_WORKFLOW + "      - uses: org/action@main\n" * MAX_FINDINGS
    path.write_text(content, encoding="utf-8")
    git("add", "--", ".github/workflows")
    git("commit", "-qm", "Many floating references")
    with pytest.raises(EvidenceError, match=f"exceeds {MAX_FINDINGS} findings"):
        run_checks(repo, repo.snapshot("HEAD^", "HEAD"))

import hashlib
import json
from pathlib import Path

from release_ledger.__main__ import main
from release_ledger.policy import run_checks
from release_ledger.workflow import Verdict

SAMPLE_REPORT = Path(__file__).resolve().parents[1] / "examples" / "sample-report.json"


def test_exported_sample_is_valid_json_and_bound_to_commit_evidence(sample_repo):
    report = json.loads(SAMPLE_REPORT.read_text(encoding="utf-8"))
    repo, base, head = sample_repo
    expected = run_checks(repo, repo.snapshot(base, head))

    assert set(report) == {
        "schema_version", "repository", "mode", "model", "openminion_version", "decision", "reason",
        "exit_code", "elapsed_ms", "first_fix", "policy", "evidence", "attempts",
    }
    assert (report["schema_version"], report["mode"], report["openminion_version"]) == (1, "local", "0.1.24")
    assert (report["decision"], report["exit_code"], report["first_fix"]) == ("HOLD", 2, "F01")
    assert report["elapsed_ms"] > 0
    evidence = report["evidence"]
    assert evidence["snapshot"]["base"] == expected.snapshot.base
    assert evidence["snapshot"]["head"] == expected.snapshot.head
    assert evidence["policy_floor"] == expected.decision
    hash_input = {"snapshot": evidence["snapshot"], "findings": evidence["findings"]}
    canonical = json.dumps(hash_input, sort_keys=True, separators=(",", ":")).encode("utf-8")
    assert evidence["sha256"] == hashlib.sha256(canonical).hexdigest() == expected.digest
    attempts = report["attempts"]
    assert [(a["stage"], a["number"], a["status"]) for a in attempts] == [
        ("inspect", 1, "accepted"), ("scan", 1, "accepted"), ("triage", 1, "accepted"),
        ("review", 1, "rejected"), ("review", 2, "accepted"),
    ]
    assert all(a["sdk_run_id"] and a["sdk_thread_id"] for a in attempts)
    accepted = [Verdict.model_validate(a["verdict"]) for a in attempts[2:] if a["status"] == "accepted"]
    assert all(v.decision == "HOLD" and set(v.finding_ids) == {"F01", "F02", "F03"} for v in accepted)


def test_cli_audit_writes_clean_json_to_stdout(sample_repo, capsys):
    repo, _, head = sample_repo
    code = main(["audit", "--mode", "local", "--repo", str(repo.root), "--base", head, "--head", head])
    capture = capsys.readouterr()
    report = json.loads(capture.out)
    assert (code, report["decision"], report["first_fix"], report["evidence"]["findings"]) == (0, "PASS", None, [])
    assert "[inspect #1] ACCEPTED" in capture.err
    assert "PASS (exit 0)" in capture.err


def test_cli_writes_inconclusive_report_when_git_range_cannot_be_verified(sample_repo, tmp_path, capsys):
    repo, _, head = sample_repo
    target = tmp_path / "nested" / "report.json"
    target.parent.mkdir()
    target.write_text("old contents", encoding="utf-8")
    code = main([
        "audit", "--mode", "local", "--repo", str(repo.root), "--base=--help", "--head", head, "--output", str(target),
    ])
    capture = capsys.readouterr()
    report = json.loads(target.read_text(encoding="utf-8"))
    assert capture.out == ""
    assert "INCONCLUSIVE (exit 3)" in capture.err
    assert (code, report["decision"], report["evidence"]) == (3, "INCONCLUSIVE", None)
    assert list(target.parent.iterdir()) == [target]

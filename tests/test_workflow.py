import json

import pytest
from openminion import TurnTimeoutError
from pydantic import ValidationError

from release_ledger import workflow
from release_ledger.policy import run_checks
from release_ledger.replay import chat_response, last_stage, replay_exchange, serve_json
from release_ledger.settings import LOCAL_MODEL, Settings, load_settings
from release_ledger.workflow import EXIT_CODES, Verdict, adjudicate, audit_release, create_runtime, deliberate

LOCAL = Settings("local", LOCAL_MODEL, timeout=10)


@pytest.fixture
def evidence(sample_repo):
    repo, base, head = sample_repo
    return run_checks(repo, repo.snapshot(base, head))


@pytest.mark.parametrize("invalid", [
    {"decision": "APPROVE", "finding_ids": [], "first_fix": None},
    {"decision": "PASS", "finding_ids": "F01", "first_fix": None},
    {"decision": "PASS", "finding_ids": [1], "first_fix": None},
    {"decision": "PASS", "finding_ids": []},
    {"decision": "PASS", "finding_ids": [], "first_fix": None, "other": "data"},
])
def test_pydantic_verdict_schema_is_strict(invalid):
    with pytest.raises(ValidationError):
        Verdict.model_validate(invalid)


@pytest.mark.parametrize(("verdict", "reason"), [
    (Verdict(decision="PASS", finding_ids=[], first_fix=None), "policy floor"),
    (Verdict(decision="HOLD", finding_ids=["F01", "F03"], first_fix="F01"), "complete evidence set"),
    (Verdict(decision="HOLD", finding_ids=["F01", "F02", "F03", "F03"], first_fix="F01"), "exactly once"),
    (Verdict(decision="HOLD", finding_ids=["F01", "F02", "untrusted"], first_fix="F01"), "exactly once"),
    (Verdict(decision="HOLD", finding_ids=["F01", "F02", "F03"], first_fix="F02"), "highest severity"),
    (Verdict(decision="HOLD", finding_ids=["F01", "F02", "F03"], first_fix=None), "highest severity"),
    (Verdict(decision="HOLD", finding_ids=["F03", "F02", "F01"], first_fix="F03"), None),
])
def test_well_typed_verdict_must_also_match_policy(evidence, verdict, reason):
    rejected = adjudicate(verdict, evidence)
    if reason is None:
        assert rejected is None
    else:
        assert reason in rejected


def test_openminion_tool_turns_and_review_retry_over_real_loopback(sample_repo, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "example.invalid")
    repo, base, head = sample_repo

    audit = audit_release(repo, base, head, LOCAL, exercise_retry=True)

    assert audit.sdk_version == "0.1.24"
    assert (audit.decision, audit.first_fix) == ("HOLD", "F01")
    assert [(a.stage, a.number, a.status) for a in audit.attempts] == [
        ("inspect", 1, "accepted"), ("scan", 1, "accepted"), ("triage", 1, "accepted"),
        ("review", 1, "rejected"), ("review", 2, "accepted"),
    ]
    assert [a.tool for a in audit.attempts[:2]] == ["inspect_commit_range", "scan_changed_workflows"]
    assert [a.sdk_tool_executions for a in audit.attempts[:2]] == [1, 1]
    assert all(a.sdk_run_id and a.sdk_session_id and a.sdk_thread_id for a in audit.attempts)
    assert len({a.sdk_run_id for a in audit.attempts}) == 5
    assert audit.attempts[2].sdk_session_id != audit.attempts[3].sdk_session_id
    assert audit.attempts[3].sdk_session_id == audit.attempts[4].sdk_session_id
    assert audit.attempts[3].verdict["decision"] == "PASS"
    assert audit.attempts[4].verdict["finding_ids"] == ["F01", "F02", "F03"]


@pytest.mark.parametrize(("warning_only", "decision"), [(False, "PASS"), (True, "REVIEW")])
def test_openminion_accepts_clean_or_warning_runs(sample_repo, git, warning_only, decision):
    repo, _, _ = sample_repo
    if warning_only:
        from release_ledger.sample import BASE_WORKFLOW

        path = repo.root / ".github/workflows/publish.yml"
        path.write_text(BASE_WORKFLOW.replace("    timeout-minutes: 10\n", ""), encoding="utf-8")
        git("add", "--", ".github/workflows")
        git("commit", "-qm", "Remove only the timeout")
    audit = audit_release(repo, "HEAD^" if warning_only else "HEAD", "HEAD", LOCAL)
    assert audit.decision == decision
    assert audit.first_fix == ("F01" if warning_only else None)
    assert audit.payload()["exit_code"] == EXIT_CODES[decision]


def test_bad_json_is_retried_and_raw_text_is_never_exported(sample_repo, monkeypatch):
    fallback = replay_exchange()

    def exchange(path, body, auth):
        try:
            stage = last_stage(body.get("messages", []))
        except ValueError:
            return fallback(path, body, auth)
        if stage["stage"] == "triage" and stage["attempt"] == 1:
            return 200, chat_response(body["model"], "refused with internal-secret-example")
        return fallback(path, body, auth)

    monkeypatch.setattr(workflow, "replay_exchange", lambda *args: exchange)
    audit = audit_release(*sample_repo, LOCAL)

    reject = audit.attempts[2]
    assert (reject.stage, reject.status, reject.verdict) == ("triage", "rejected", None)
    assert "verdict schema" in reject.detail
    assert (audit.attempts[3].number, audit.attempts[3].status, audit.decision) == (2, "accepted", "HOLD")
    assert "internal-secret-example" not in json.dumps(audit.payload())


def test_repeated_provider_failure_stops_before_verifier(sample_repo, monkeypatch):
    fallback = replay_exchange()

    def exchange(path, body, auth):
        try:
            stage = last_stage(body.get("messages", []))
        except ValueError:
            return fallback(path, body, auth)
        if stage["stage"] == "triage":
            return 503, {"error": {"message": "sensitive provider body"}}
        return fallback(path, body, auth)

    monkeypatch.setattr(workflow, "replay_exchange", lambda *args: exchange)
    audit = audit_release(*sample_repo, LOCAL)

    assert (audit.decision, audit.first_fix, audit.payload()["exit_code"]) == ("INCONCLUSIVE", None, 3)
    assert [(a.stage, a.status) for a in audit.attempts] == [
        ("inspect", "accepted"), ("scan", "accepted"), ("triage", "rejected"), ("triage", "rejected"),
    ]
    assert all("provider" in a.detail for a in audit.attempts[2:])
    assert "sensitive provider body" not in json.dumps(audit.payload())
    assert audit.evidence.decision == "HOLD"


def test_verifier_exhaustion_does_not_publish_triage_verdict(sample_repo, monkeypatch):
    fallback = replay_exchange(exercise_retry=True)

    def exchange(path, body, auth):
        try:
            stage = last_stage(body.get("messages", []))
        except ValueError:
            return fallback(path, body, auth)
        if stage["stage"] == "review":
            wrong = {"decision": "PASS", "finding_ids": [], "first_fix": None}
            return 200, chat_response(body["model"], json.dumps(wrong))
        return fallback(path, body, auth)

    monkeypatch.setattr(workflow, "replay_exchange", lambda *args: exchange)
    audit = audit_release(*sample_repo, LOCAL)

    assert audit.attempts[2].status == "accepted"
    assert [(a.stage, a.number, a.status) for a in audit.attempts[3:]] == [
        ("review", 1, "rejected"), ("review", 2, "rejected"),
    ]
    assert audit.decision == "INCONCLUSIVE" and audit.first_fix is None
    assert "Verification exhausted" in audit.reason


def test_missing_evidence_stops_before_deliberation(sample_repo):
    repo, _, head = sample_repo
    audit = audit_release(repo, "missing", head, LOCAL)
    assert (audit.decision, audit.evidence) == ("INCONCLUSIVE", None)
    failed, = audit.attempts
    assert (failed.stage, failed.status, failed.tool) == ("inspect", "failed", "inspect_commit_range")
    assert "base ref" in audit.reason


def test_deadline_is_bounded_without_exposing_timeout_exception(evidence, monkeypatch):
    def deadline(self, *args, **kwargs):
        assert kwargs["timeout_seconds"] == 7
        raise TurnTimeoutError("internal deadline info")

    monkeypatch.setattr(workflow.Agent, "run", deadline)
    attempts = []
    assert deliberate("review", None, evidence, 7, attempts.append) is None
    assert [(a.number, a.status, a.detail) for a in attempts] == [
        (1, "rejected", "The model turn reached its deadline."),
        (2, "rejected", "The model turn reached its deadline."),
    ]


@pytest.mark.parametrize(("mode", "route"), [
    ("openai", "/v1/chat/completions"), ("portal", "/v1/chat/completions"),
    ("ollama", "/api/chat"), ("cortensor", "/api/v2/completions"), ("cortensor", "/api/v3/completions"),
])
def test_dotenv_modes_hit_real_sdk_adapters_over_http(tmp_path, evidence, monkeypatch, mode, route):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    requests = []
    body_text = json.dumps({"decision": "HOLD", "finding_ids": ["F01", "F02", "F03"], "first_fix": "F03"})

    def exchange(path, body, authorization):
        requests.append((path, body, authorization))
        if mode == "ollama":
            return 200, {"model": body["model"], "message": {"role": "assistant", "content": body_text}, "done": True}
        if mode == "cortensor":
            return 200, {"model": body["model"], "choices": [{"text": body_text, "finish_reason": "stop"}]}
        return 200, chat_response(body["model"], body_text)

    with serve_json(exchange) as root:
        suffix = {"openai": "/v1", "portal": "/v1", "ollama": "", "cortensor": route}[mode]
        config = tmp_path / ".env"
        config.write_text(
            f"LEDGER_MODE={mode}\nLEDGER_BASE_URL={root}{suffix}\nLEDGER_MODEL=fixture-model\n"
            "LEDGER_API_KEY=fixture-key\nLEDGER_ROUTER_SESSION_ID=71\nLEDGER_ROUTER_PRECOMMIT_SECONDS=45\n",
            encoding="utf-8",
        )
        settings = load_settings(config)
        runtime = create_runtime(tmp_path / "sdk", settings, root + "/v1")
        attempts = []
        try:
            verdict = deliberate("triage", runtime, evidence, 15, attempts.append)
        finally:
            runtime.close()

    assert verdict is not None and verdict.first_fix == "F03"
    assert len(attempts) == 1 and attempts[0].status == "accepted"
    assert requests
    for path, body, authorization in requests:
        assert path == route and body["model"] == "fixture-model"
        assert authorization == "Bearer fixture-key"
        assert ".github/workflows" not in json.dumps(body)
        assert "write-all" not in json.dumps(body)
        if mode == "cortensor":
            assert (body["session_id"], body["precommit_timeout"], body["stream"]) == (71, 45, False)
            assert '"finding' in body["prompt"]

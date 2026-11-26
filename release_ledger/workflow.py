"""Orchestrate the evidence, triage, and independent verification agents."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from time import perf_counter
from typing import Literal

from openminion import APIRuntime, Agent, AgentOutputValidationError, AgentRunResult
from openminion import OpenMinionConfig, ProviderError, TurnTimeoutError, __version__, tool
from pydantic import BaseModel, ConfigDict

from .git_evidence import EvidenceError, GitEvidence, Snapshot
from .policy import Evidence, MAX_FINDINGS, RULES, run_checks
from .replay import TOOLS, replay_exchange, serve_json
from .settings import Settings, replay_profile

EXIT_CODES = {"PASS": 0, "REVIEW": 1, "HOLD": 2, "INCONCLUSIVE": 3}
ATTEMPTS = 2
SCHEMA_INSTRUCTIONS = (
    'Return exactly one JSON object with keys "decision", "finding_ids", and "first_fix". '
    'Copy the entire "all_finding_ids" list into "finding_ids", including warnings on a HOLD. '
    'This list is the inventory of all findings, including findings that do not determine the decision. '
    'The decision is "HOLD" if any finding has severity "blocker", "REVIEW" for warnings only, '
    'or "PASS" for an empty list. '
    'Choose first_fix from the blocker IDs when blockers exist, otherwise from warning IDs. '
    'Use null for first_fix with no findings. Use the IDs as given. '
    'Return JSON only, without code fences or commentary.'
)
ROLE_INSTRUCTIONS = {
    "triage": "You are the release triage agent. Apply the rule and prioritize the first remediation.",
    "review": "You are an independent release verifier. Decide from the findings in this turn.",
}


class Verdict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    decision: Literal["PASS", "REVIEW", "HOLD"]
    finding_ids: list[str]
    first_fix: str | None


@dataclass(frozen=True)
class Attempt:
    stage: str
    number: int
    status: str
    detail: str
    elapsed_ms: int
    sdk_run_id: str | None = None
    sdk_session_id: str | None = None
    sdk_thread_id: str | None = None
    tool: str | None = None
    sdk_tool_executions: int | None = None
    verdict: dict | None = None


@dataclass
class Audit:
    repository: str
    mode: str
    model: str
    sdk_version: str = __version__
    evidence: Evidence | None = None
    attempts: list[Attempt] = field(default_factory=list)
    elapsed_ms: int = 0
    decision: str = "INCONCLUSIVE"
    reason: str = "The audit stopped before all checks completed."
    first_fix: str | None = None

    def payload(self) -> dict:
        evidence = self.evidence
        return {
            "schema_version": 1,
            "repository": self.repository,
            "mode": self.mode,
            "model": self.model,
            "openminion_version": self.sdk_version,
            "decision": self.decision,
            "reason": self.reason,
            "exit_code": EXIT_CODES[self.decision],
            "elapsed_ms": self.elapsed_ms,
            "first_fix": self.first_fix,
            "policy": {"id": "workflow-release-v1", "rules": [asdict(rule) for rule in RULES]},
            "evidence": {
                **asdict(evidence), "sha256": evidence.digest, "policy_floor": evidence.decision,
            } if evidence else None,
            "attempts": [asdict(attempt) for attempt in self.attempts],
        }


def create_runtime(root: Path, settings: Settings, local_url: str) -> APIRuntime:
    model_profile = settings.profile(local_url)
    config = OpenMinionConfig.from_dict({
        "default_agent": "collector",
        "agents": {
            "collector": {"name": "collector", "default_channel": "console", **replay_profile(local_url)},
            "triage": {"name": "triage", "default_channel": "console", **model_profile},
            "review": {"name": "review", "default_channel": "console", **model_profile},
        },
        "runtime": {
            "log_level": "ERROR",
            "process_mode": "single-process",
            "daemon_auto_start": False,
            "memory_enabled": False,
            "session_summary_enrichment_enabled": False,
            "session_archive_enabled": False,
            "tool_workspace_root": str(root),
            "tool_schema_shortlisting_enabled": False,
            "agent_loop_max_steps": 5,
            "provider_retry_max_attempts": 1,
            "brain_turn_timeout_seconds": settings.timeout + 10,
            "telemetry_enabled": False,
        },
        "enabled_plugins": [],
    })
    return APIRuntime.from_config(config=config, home_root=root, data_root=root / "state")


def _elapsed(start: float) -> int:
    return round((perf_counter() - start) * 1000)


def _record(
    stage: str, number: int, status: str, detail: str, start: float,
    result: AgentRunResult | None = None, tool_name: str | None = None,
    verdict: dict | None = None,
) -> Attempt:
    executions = result.metadata.get("tool_execution_count") if result else None
    return Attempt(
        stage=stage, number=number, status=status, detail=detail, elapsed_ms=_elapsed(start),
        sdk_run_id=result.run_id if result else None,
        sdk_session_id=result.session_id if result else None,
        sdk_thread_id=result.thread_id if result else None,
        tool=tool_name,
        sdk_tool_executions=int(executions) if str(executions).isdecimal() else None,
        verdict=verdict,
    )


def _safe_provider_code(exc: ProviderError) -> str:
    code = str(exc.code)
    return code if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", code) else "provider_error"


def _deny_approval(_tool: str, _args: dict, _approval_id: str) -> bool:
    return False


def collect_evidence(
    runtime: APIRuntime, repo: GitEvidence, base: str, head: str,
    record: Callable[[Attempt], None],
) -> Evidence:
    snapshot: Snapshot | None = None
    evidence: Evidence | None = None
    problem: str | None = None
    invocations: list[str] = []

    @tool(min_scope="READ_ONLY", idempotent=True)
    def inspect_commit_range() -> str:
        """Resolve the selected commits and inventory changed workflow blobs."""
        nonlocal snapshot, problem
        invocations.append("inspect_commit_range")
        try:
            snapshot = repo.snapshot(base, head)
        except EvidenceError as exc:
            problem = str(exc)
            return '{"complete": false}'
        return json.dumps({"complete": True, "workflow_changes": len(snapshot.changes)})

    @tool(min_scope="READ_ONLY", idempotent=True)
    def scan_changed_workflows() -> str:
        """Run the release rules against the committed workflow blobs."""
        nonlocal evidence, problem
        invocations.append("scan_changed_workflows")
        if snapshot is None:
            problem = "The workflow scan requires a verified commit snapshot."
            return '{"complete": false}'
        try:
            evidence = run_checks(repo, snapshot)
        except EvidenceError as exc:
            problem = str(exc)
            return '{"complete": false}'
        return json.dumps({"complete": True, "findings": len(evidence.findings), "sha256": evidence.digest})

    for stage, function in (("inspect", inspect_commit_range), ("scan", scan_changed_workflows)):
        tool_name = TOOLS[stage]
        start = perf_counter()
        try:
            with Agent(
                runtime=runtime, agent_id="collector", session_id="ledger-collector",
                tools=[function], forced_tools=[tool_name],
                instructions=f"Call {tool_name} once with no arguments. Confirm the tool outcome.",
            ) as agent:
                result = agent.run({"stage": stage}, timeout_seconds=20, approval_callback=_deny_approval)
        except (ProviderError, TurnTimeoutError) as exc:
            reason = "The loopback evidence turn failed to complete."
            record(_record(stage, 1, "failed", reason, start, tool_name=tool_name))
            raise EvidenceError(reason) from exc
        if problem or invocations.count(tool_name) != 1:
            reason = problem or "OpenMinion did not execute the required evidence tool exactly once."
            record(_record(stage, 1, "failed", reason, start, result, tool_name))
            raise EvidenceError(reason)
        if stage == "inspect":
            detail = f"Resolved two commits and inventoried {len(snapshot.changes)} changed workflow file(s)."
        else:
            detail = f"Recorded {len(evidence.findings)} line-numbered finding(s)."
        record(_record(stage, 1, "accepted", detail, start, result, tool_name))

    if evidence is None:
        raise EvidenceError("The collector returned no evidence packet.")
    return evidence


def adjudicate(verdict: Verdict, evidence: Evidence) -> str | None:
    expected_ids = {finding.id for finding in evidence.findings}
    if verdict.decision != evidence.decision:
        return f"{verdict.decision} conflicts with the {evidence.decision} policy floor."
    if set(verdict.finding_ids) != expected_ids or len(verdict.finding_ids) != len(expected_ids):
        return "Finding IDs must cover the complete evidence set exactly once."
    allowed = {
        finding.id for finding in evidence.findings
        if verdict.decision != "HOLD" or finding.severity == "blocker"
    }
    if (allowed and verdict.first_fix not in allowed) or (not allowed and verdict.first_fix is not None):
        return "The first fix must identify a finding at the highest severity, or be null for PASS."
    return None


def deliberate(
    stage: str, runtime: APIRuntime, evidence: Evidence, timeout: int,
    record: Callable[[Attempt], None],
) -> Verdict | None:
    problem = ""
    facts = evidence.model_facts()
    ids = [fact["id"] for fact in facts]
    with Agent[dict[str, object], Verdict](
        runtime=runtime, agent_id=stage, session_id=f"ledger-{stage}",
        tools=[], output_type=Verdict,
        instructions=f"{ROLE_INSTRUCTIONS[stage]} {SCHEMA_INSTRUCTIONS}",
    ) as agent:
        for number in range(1, ATTEMPTS + 1):
            start = perf_counter()
            result = None
            safe_verdict = None
            request: dict[str, object] = {
                "stage": stage, "attempt": number, "all_finding_ids": ids, "findings": facts,
            }
            if problem:
                request["correction"] = f"{problem} Copy {json.dumps(ids)} into finding_ids and use the three JSON keys."
            try:
                result = agent.run(request, timeout_seconds=timeout, approval_callback=_deny_approval)
                verdict = result.output
                problem = adjudicate(verdict, evidence)
                if problem is None:
                    record(_record(
                        stage, number, "accepted", f"Confirmed {verdict.decision} against all evidence.",
                        start, result, verdict=verdict.model_dump(mode="json"),
                    ))
                    return verdict
                known = {finding.id for finding in evidence.findings}
                safe_verdict = {
                    "decision": verdict.decision,
                    "finding_ids": [fid for fid in verdict.finding_ids[:MAX_FINDINGS] if fid in known],
                    "first_fix": verdict.first_fix if verdict.first_fix in known else None,
                }
            except AgentOutputValidationError:
                problem = "OpenMinion rejected the reply because it failed the verdict schema."
            except TurnTimeoutError:
                problem = "The model turn reached its deadline."
            except ProviderError as exc:
                problem = f"The model provider returned {_safe_provider_code(exc)}."
            record(_record(stage, number, "rejected", problem, start, result, verdict=safe_verdict))
    return None


def audit_release(
    repo: GitEvidence, base: str, head: str, settings: Settings, *,
    exercise_retry: bool = False, on_attempt: Callable[[Attempt], None] | None = None,
) -> Audit:
    start = perf_counter()
    audit = Audit(repo.root.name, settings.mode, settings.model)
    # The SDK uses the process's proxy settings for both hosted and loopback requests.
    bypass_var = "no_proxy" if "no_proxy" in os.environ else "NO_PROXY"
    bypass = [host.strip() for host in os.environ.get(bypass_var, "").split(",") if host.strip()]
    os.environ[bypass_var] = ",".join(dict.fromkeys([*bypass, "127.0.0.1", "localhost", "::1"]))

    def record(attempt: Attempt) -> None:
        audit.attempts.append(attempt)
        if on_attempt is not None:
            on_attempt(attempt)

    try:
        with tempfile.TemporaryDirectory(prefix="release-ledger-sdk-") as scratch:
            with serve_json(replay_exchange(exercise_retry)) as local_url:
                runtime = create_runtime(Path(scratch), settings, local_url + "/v1")
                try:
                    audit.evidence = collect_evidence(runtime, repo, base, head, record)
                    triage = deliberate("triage", runtime, audit.evidence, settings.timeout, record)
                    if triage is None:
                        audit.reason = "Triage exhausted its two attempts. The gate could not be verified."
                        return audit
                    review = deliberate("review", runtime, audit.evidence, settings.timeout, record)
                    if review is None:
                        audit.reason = "Verification exhausted its two attempts. The gate could not be verified."
                        return audit
                    audit.decision = review.decision
                    audit.reason = {
                        "HOLD": "Both agents confirmed a blocking finding in the checked workflows.",
                        "REVIEW": "Both agents confirmed warnings that need a release review.",
                        "PASS": "Both agents confirmed that the checked scope has no policy findings.",
                    }[review.decision]
                    audit.first_fix = triage.first_fix
                finally:
                    runtime.close()
    except EvidenceError as exc:
        audit.reason = str(exc)
    finally:
        audit.elapsed_ms = _elapsed(start)
    return audit

"""A small, explicit policy for changed GitHub Actions workflows."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass

import yaml
from yaml.events import AliasEvent
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from .git_evidence import EvidenceError, GitEvidence, Snapshot

MAX_FINDINGS = 24
ACTION_SHA = re.compile(r"[0-9a-fA-F]{40}\Z")


@dataclass(frozen=True)
class Rule:
    id: str
    severity: str
    title: str
    remediation: str


BROAD_PERMISSIONS = Rule(
    "RL01", "blocker", "Broad token permissions",
    "Replace write-all with the minimum named permissions the job needs.",
)
FLOATING_ACTION = Rule(
    "RL02", "blocker", "Action ref can move",
    "Pin the remote action or reusable workflow to a verified full commit SHA.",
)
MISSING_TIMEOUT = Rule(
    "RL03", "warning", "Job timeout is implicit",
    "Set timeout-minutes to the longest expected runtime for this job.",
)
RULES = (BROAD_PERMISSIONS, FLOATING_ACTION, MISSING_TIMEOUT)


@dataclass(frozen=True)
class Finding:
    id: str
    rule: str
    severity: str
    title: str
    remediation: str
    path: str
    line: int


@dataclass(frozen=True)
class Evidence:
    snapshot: Snapshot
    findings: tuple[Finding, ...]

    @property
    def decision(self) -> str:
        if any(f.severity == "blocker" for f in self.findings):
            return "HOLD"
        return "REVIEW" if self.findings else "PASS"

    @property
    def digest(self) -> str:
        stable = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(stable.encode("utf-8")).hexdigest()

    def model_facts(self) -> list[dict[str, str]]:
        return [
            {"id": f.id, "severity": f.severity, "title": f.title}
            for f in self.findings
        ]


class WorkflowLoader(yaml.BaseLoader):
    """Compose line-marked nodes without expanding aliases."""

    def compose_node(self, parent: Node | None, index: Node | int | None) -> Node:
        if self.check_event(AliasEvent):
            raise EvidenceError("YAML aliases require manual review.")
        return super().compose_node(parent, index)


def _mapping(node: Node | None, label: str) -> dict[str, Node]:
    if not isinstance(node, MappingNode):
        raise EvidenceError(f"{label} must be a YAML mapping.")
    result = {}
    for key, value in node.value:
        if not isinstance(key, ScalarNode) or key.value == "<<":
            raise EvidenceError(f"{label} contains an unsupported key or merge.")
        if key.value in result:
            raise EvidenceError(f"{label} contains a duplicate key on line {key.start_mark.line + 1}.")
        result[key.value] = value
    return result


def _location(rule: Rule, node: Node) -> tuple[Rule, int]:
    return rule, node.start_mark.line + 1


def _permissions(node: Node | None) -> list[tuple[Rule, int]]:
    if node is None or isinstance(node, MappingNode):
        return []
    if not isinstance(node, ScalarNode) or node.value not in {"read-all", "write-all"}:
        raise EvidenceError("A permissions field must be a mapping, read-all, or write-all.")
    return [_location(BROAD_PERMISSIONS, node)] if node.value == "write-all" else []


def _action(node: Node | None) -> list[tuple[Rule, int]]:
    if node is None:
        return []
    if not isinstance(node, ScalarNode) or not node.value.strip():
        raise EvidenceError("A uses field must be a nonempty scalar.")
    reference = node.value.strip()
    if reference.startswith(("./", "docker://")):
        return []
    target, separator, revision = reference.rpartition("@")
    if separator and "/" in target and ACTION_SHA.fullmatch(revision):
        return []
    return [_location(FLOATING_ACTION, node)]


def check_workflow(contents: str) -> list[tuple[Rule, int]]:
    try:
        document = yaml.compose(contents, Loader=WorkflowLoader)
    except (yaml.YAMLError, RecursionError) as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f" near line {mark.line + 1}" if mark is not None else ""
        raise EvidenceError(f"Workflow YAML could not be parsed{location}.") from exc

    workflow = _mapping(document, "Workflow document")
    jobs = _mapping(workflow.get("jobs"), "Workflow jobs")
    if not jobs:
        raise EvidenceError("Workflow jobs must contain at least one job.")
    findings = _permissions(workflow.get("permissions"))
    for job_node in jobs.values():
        job = _mapping(job_node, "Job")
        findings.extend(_permissions(job.get("permissions")))
        findings.extend(_action(job.get("uses")))
        steps = job.get("steps")
        if steps is None:
            if "uses" not in job:
                raise EvidenceError("A job must have steps or call a reusable workflow.")
            continue
        if not isinstance(steps, SequenceNode) or not steps.value:
            raise EvidenceError("Job steps must be a nonempty YAML sequence.")
        if "timeout-minutes" not in job:
            findings.append(_location(MISSING_TIMEOUT, job_node))
        for step in steps.value:
            findings.extend(_action(_mapping(step, "Job step").get("uses")))
    return sorted(findings, key=lambda result: (result[1], result[0].id))


def run_checks(repo: GitEvidence, snapshot: Snapshot) -> Evidence:
    findings = []
    for change in snapshot.changes:
        if change.blob is None:
            continue
        try:
            locations = check_workflow(repo.contents(change.blob))
        except EvidenceError as exc:
            raise EvidenceError(f"{change.path}: {exc}") from exc
        for rule, line in locations:
            findings.append(
                Finding(
                    id=f"F{len(findings) + 1:02d}",
                    rule=rule.id,
                    severity=rule.severity,
                    title=rule.title,
                    remediation=rule.remediation,
                    path=change.path,
                    line=line,
                )
            )
        if len(findings) > MAX_FINDINGS:
            raise EvidenceError(f"The review exceeds {MAX_FINDINGS} findings. Review a smaller commit range.")
    return Evidence(snapshot, tuple(findings))

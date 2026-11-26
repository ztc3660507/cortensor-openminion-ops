# OpenMinion 0.1 SDK Feedback Report

**Release Ledger · Cortensor Hackathon #5**

We built a release gate for changed GitHub Actions workflows using `openminion==0.1.24` on Windows with Python 3.14.7. Two SDK tool turns collect evidence from committed Git objects. Separate triage and verifier sessions return typed verdicts. The application checks both verdicts against the evidence before emitting a gate decision.

## Building blocks tested

| Building block | How we exercised it | Observed result |
| --- | --- | --- |
| Embedded runtime and agent profiles | `OpenMinionConfig.from_dict` and `APIRuntime.from_config` with an isolated workspace, separate profiles, and explicit runtime cleanup | The same four-stage workflow ran with replay, real Ollama inference, and an OpenAI-compatible llama.cpp server. |
| Native callable tools | `@tool(min_scope="READ_ONLY", idempotent=True)` with a per-turn allowlist and a forced tool name | The SDK executed `inspect_commit_range` and `scan_changed_workflows` once each. The sample has both run IDs and the execution counts. |
| Typed output and permissions | `Agent[dict[str, object], Verdict]`, `output_type=Verdict`, `tools=[]`, and an approval callback returning `False` | The SDK parsed structured replies. The application rejected verdicts with missing IDs and kept both review agents free of repository tools. |
| Sessions and diagnostics | Separate collector, triage, and verifier session IDs. Kept the SDK run and thread IDs on each returned result. | In the injected verifier retry, two run IDs and two thread IDs appeared under the same session ID. |
| Provider adapters | Configured via `.env` and exercised the real SDK HTTP clients | Ollama used `/api/chat`. Loopback fixtures checked Portal-compatible `/v1/chat/completions` and direct Router `/api/v2/completions` and `/api/v3/completions`, including the authorization header and Router session parameters. Hosted Cortensor verification is pending service access. |

The captured replay report in `examples/sample-report.json` records both commits, one workflow blob, findings `F01`–`F03`, and evidence digest `5e82dc35fc09d202f64b8b183b0ebc10245cde1cacca162f875fa5093b9cc15b`. The first verifier reply was deliberately set to `PASS`. The app rejected the reply and the second verifier attempt confirmed `HOLD`.

## What we learned

### Typed output needs a separate check for facts

`output_type=Verdict` made the happy path ergonomic and gave us a clear `AgentOutputValidationError` path for malformed output. In 0.1.24, the agent builds a normal runtime turn and coerces the returned text into the requested type. The SDK can recover a JSON object from surrounding prose. We supplied our JSON instructions explicitly and used strict Pydantic fields for types and keys. [Versioned structured-output example](https://github.com/OpenMinion/openminion/blob/v0.1.24/examples/sdk/structured_output.py)

The first real Ollama run produced this well-typed triage reply on both attempts.

```json
{"decision":"HOLD","finding_ids":["F01","F03"],"first_fix":"F01"}
```

`F02` was a warning and still belonged in the report. The app rejected both replies and returned `INCONCLUSIVE` with exit `3` before starting verification. We then supplied a separate full ID list and clarified that warnings belong in the inventory on a `HOLD`. With the same model and evidence, triage and verification each returned all three IDs on their first attempts. The first fix remained `F01`. An OpenAI-compatible llama.cpp run also confirmed `HOLD` after the same prompt change.

The recorded Ollama run used Ollama 0.40.18 and Qwen3-4B-Instruct-2507 Q4_K_M. It took 46.274 s within the workflow, with 20.025 s in triage and 18.403 s in verification. The corresponding SDK run IDs were `13eadc7e7d1143c6a1140a74a98b5c52` and `9ee005d09f56478b95c7253c557760fa`. These are timings from one run. [Model source](https://huggingface.co/bartowski/Qwen_Qwen3-4B-Instruct-2507-GGUF)

**SDK request.** Document the point where `output_type` takes effect. Expose an opt-in provider schema request when the adapter supports one, and let applications attach semantic validators with safe, bounded retry feedback. A provider schema can enforce field shape, while application validation can check that the returned IDs match the current evidence.

### A tool turn spans multiple provider requests

Our first loopback implementation looked for a `tool` message in the final position. A trace showed the SDK appending a continuation `user` message after the tool receipt. The server then asked for the same native tool again and the turn entered duplicate-batch recovery. An auxiliary freshness classifier also made `submit_output` requests in the collector turn. Our constrained replay could answer the main turn after we matched the prior receipt by its tool-call ID. Both collectors then reported one real tool execution each. See `release_ledger/replay.py` and `tests/test_workflow.py`.

The Ollama server logged four successful `/api/chat` requests across the two accepted review turns. It took two model requests per `Agent.run()` in that run, even with a one-attempt SDK provider retry setting.

**SDK request.** Add a pinned-version replay example with an injected transport or an HTTP fixture that shows a tool call, its receipt, continuation, and any auxiliary requests. Expose an inference-purpose field in public diagnostics so applications can attribute latency and count retries by phase. A call budget expressed in application turns alone hid the extra provider work here.

### Run, session, thread, and tool metrics deserve one typed surface

`Agent[InputT, OutputT]` and `AgentRunResult[OutputT]` made the parsed verdict easy to use. We could reuse the runtime while giving each role its own session. The same verifier session ID in the replay still produced distinct thread IDs across attempts, so the app sends the full evidence on every retry. `Agent.run(thread_id=...)` gives callers explicit thread selection. [Versioned sessions example](https://github.com/OpenMinion/openminion/blob/v0.1.24/examples/sdk/sessions.py)

We read `tool_execution_count` from the result's general-purpose `metadata` mapping and normalized the observed string value `"1"` to an integer. On `AgentOutputValidationError`, `raw_text` and `validation_error` were available, and the exception did not carry the returned result's run and thread IDs. The report records a safe local reason for these failures and includes SDK identifiers when it has a result.

**SDK request.** Publish a typed diagnostics structure with the session, thread, run state, tool receipts, and inference counts. Carry its safe identifiers on exceptions too. A short table of when a new run or thread is allocated would help callers choose how to implement retries and resume.

### Provider setup is portable at the agent layer and specific at the transport layer

Profile switching let the two review roles keep the same typed interface. The working configuration still depended on the adapter's URL shape. Ollama took a server root, Portal used an API base with `api_mode="openai_chat"`, and the direct Router used the full completion URL with `api_mode="cortensor_completion"` and a session ID. The replay adapter used a loopback-only placeholder for the OpenAI client's key field. We kept remote proxy settings and appended loopback hosts to `NO_PROXY` because SDK HTTP clients read the process proxy environment. The tests demonstrate that replay succeeds even with an unreachable HTTP proxy. [Versioned provider-switching example](https://github.com/OpenMinion/openminion/blob/v0.1.24/examples/sdk/provider_switching.py)

**SDK request.** Add a versioned provider matrix for accepted URL shapes, auth, session parameters, and turn versus provider timeouts. Include a typed constructor or validation errors for unknown provider override fields. For Router mode, document that this SDK version floors the completion payload timeout at the precommit timeout plus at least 60 seconds. [Cortensor Router API and flow](https://docs-v2.cortensor.network/stack/router-api-and-flow/)

## Reproduce the observations

```powershell
.\.venv\Scripts\python.exe -m release_ledger demo --mode local --exercise-retry --output out/replay.json
.\.venv\Scripts\pytest.exe -v
```

The demo exits `2`. Inspect `attempts`, `evidence.policy_floor`, and `evidence.sha256` in `out/replay.json`. The test suite also exercises invalid JSON, repeated provider failures, a timed-out turn, exhausted verification, and both Cortensor wire formats. Use the provider configuration in `README.md` to repeat the model-backed run.

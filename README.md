# Release Ledger

Release Ledger is a read-only release check for GitHub Actions, built with the **OpenMinion 0.1.24 Python SDK** for Cortensor Hackathon #5. Give it two local Git refs. It checks the changed workflow files in the head commit, asks two OpenMinion agents to review the findings, and writes a JSON report that links the verdict to the exact commits, file lines, and SDK runs.

```mermaid
flowchart LR
    Git["Local Git refs"] --> Inspect["Collector · inspect commit range"]
    Inspect --> Scan["Collector · scan committed YAML"]
    Scan --> Evidence["Commit IDs, findings and evidence SHA-256"]
    Evidence --> Triage["Triage agent · verdict and first fix"]
    Evidence --> Verify["Verifier agent · independent verdict"]
    Triage --> CheckT["Validate triage against policy"]
    CheckT -->|Accepted| Verify
    Verify --> CheckV["Validate verifier against policy"]
    CheckT -->|Attempts exhausted| Report["JSON report and release gate exit code"]
    CheckV --> Report
```

The two collector turns use SDK `@tool` functions scoped to `READ_ONLY`. Triage and verification run in separate SDK sessions with typed `Verdict` output and empty tool allowlists. In live mode, the configured model receives finding IDs, severities, and rule titles. Git contents and paths stay local. The app checks each verdict against the deterministic evidence and allows two attempts per review stage.

## Quickstart

Use Git on `PATH` and Python 3.14, the version verified for this submission. From the repository root in PowerShell, create the environment if needed and install the dependencies.

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

To reuse an existing `.venv`, start with the second command. On POSIX shells, use `python3 -m venv .venv` and `./.venv/bin/python` with the same arguments.

### Run the reproducible demo

```powershell
.\.venv\Scripts\python.exe -m release_ledger demo --mode local --exercise-retry --output out/demo-report.json
$LASTEXITCODE
```

The demo creates two synthetic commits in a temporary repo. A loopback OpenAI-compatible server replays deterministic completions while the real SDK executes both Git tools and validates model outputs. `--exercise-retry` makes the first verifier reply claim `PASS`. The app rejects it against the evidence and accepts the corrected `HOLD` on the second attempt. **Exit `2` is the expected demo result.** Replay uses zero keys and no remote service.

The [captured sample report](examples/sample-report.json) includes these findings from `.github/workflows/publish.yml`.

| ID | Line | Rule | Result |
| --- | ---: | --- | --- |
| `F01` | 3 | `RL01` Broad `write-all` token permissions | Blocker and first fix |
| `F02` | 6 | `RL03` Missing `timeout-minutes` on a step-based job | Warning |
| `F03` | 8 | `RL02` Remote action uses a ref other than a full commit SHA | Blocker |

The report includes base and head commit IDs, the head blob ID, each finding and remediation, the evidence SHA-256, and the stage attempts. Replays reproduce the commits, evidence digest, and verdict. SDK run and thread IDs and timings are generated for each run.

### Check your own commits

```powershell
.\.venv\Scripts\python.exe -m release_ledger audit --mode local --repo D:\path\to\repo --base main --head HEAD --output out/audit.json
```

The audit reads committed `.yml` and `.yaml` files directly under `.github/workflows/`. It records deleted files in the inventory and checks the contents of added and modified files at the head ref. The policy covers `write-all`, unpinned remote actions and reusable workflows, and missing timeouts on jobs with steps. It skips local and Docker action references for the pin rule. Use the report alongside your other release checks for the rest of the repository.

| Exit | Decision | Meaning |
| ---: | --- | --- |
| `0` | `PASS` | No findings in the checked scope and both reviews passed |
| `1` | `REVIEW` | Warnings require a release review |
| `2` | `HOLD` | One or more confirmed blockers |
| `3` | `INCONCLUSIVE` | The input, evidence, provider run, or report could not be verified |

Progress goes to stderr. Omit `--output` to stream JSON to stdout. With `--output`, the app replaces the report atomically after serialization.

## Live model configuration

Copy `.env.example` to `.env` and use one of the following configurations. `LEDGER_*` process environment variables override values in the file. Use `--env-file path/to/.env` to choose a different file. `--mode local` selects replay even when a live `.env` exists.

### Ollama

Start Ollama and load a local model that can follow JSON instructions. For example, run `ollama pull qwen3:4b` and use the name returned by `ollama list`.

```dotenv
LEDGER_MODE=ollama
LEDGER_BASE_URL=http://127.0.0.1:11434
LEDGER_MODEL=qwen3:4b
LEDGER_TIMEOUT_SECONDS=90
```

```powershell
.\.venv\Scripts\python.exe -m release_ledger demo --output out/ollama-report.json
```

The recorded live demo used Qwen3-4B-Instruct-2507 Q4_K_M imported into Ollama as `release-ledger-qwen3:latest`. To match it, put `FROM ./Qwen_Qwen3-4B-Instruct-2507-Q4_K_M.gguf` in a `Modelfile` beside the downloaded model, run `ollama create release-ledger-qwen3:latest -f Modelfile`, and set `LEDGER_MODEL=release-ledger-qwen3:latest`. The OpenMinion adapter calls `/api/chat` using the server root. [GGUF model](https://huggingface.co/bartowski/Qwen_Qwen3-4B-Instruct-2507-GGUF/tree/ae44f08e1392f39c0e474af10c3ff8355c8b6688) · [Ollama API documentation](https://docs.ollama.com/api/chat)

### Cortensor Portal

Use a Portal API key and a model alias available to your account in `GET /v1/models`. The app uses the Cortensor SDK provider in `openai_chat` mode against the Portal API base. [Cortensor Portal and API Gateway](https://docs-v2.cortensor.network/products/portal-and-api-gateway/)

```dotenv
LEDGER_MODE=portal
LEDGER_BASE_URL=https://api.cortensor.app/v1
LEDGER_MODEL=YOUR_ENABLED_MODEL_ALIAS
LEDGER_API_KEY=YOUR_PORTAL_API_KEY
LEDGER_TIMEOUT_SECONDS=90
```

### Direct Cortensor Router

Use a Router you have access to, its full completion URL, a model configured on that Router, and an assigned session ID. Add `LEDGER_API_KEY` if the Router requires a bearer token. Allow at least 60 seconds beyond the precommit setting for the turn deadline. [Cortensor Router API and flow](https://docs-v2.cortensor.network/stack/router-api-and-flow/)

```dotenv
LEDGER_MODE=cortensor
LEDGER_BASE_URL=https://your-router.example/api/v3/completions
LEDGER_MODEL=YOUR_ROUTER_MODEL
LEDGER_ROUTER_SESSION_ID=YOUR_ASSIGNED_NUMERIC_SESSION_ID
LEDGER_ROUTER_PRECOMMIT_SECONDS=60
LEDGER_TIMEOUT_SECONDS=240
```

Run the same `demo` or `audit` command after saving either config. The test suite verified the Portal and Router request formats over local HTTP fixtures. Hosted runs require access to the respective services.

For another OpenAI-compatible server, use `LEDGER_MODE=openai`, its API base such as `http://127.0.0.1:8080/v1`, and its served model name. Set `LEDGER_API_KEY` when the server requires authorization.

## Tests and SDK feedback

```powershell
.\.venv\Scripts\pytest.exe -v
```

Tests cover committed Git evidence, rule decisions and line numbers, real SDK tool execution against loopback HTTP, provider routing, schema validation, and bounded retries. See the [OpenMinion SDK feedback report](SDK_FEEDBACK.md) for the tested building blocks, observed behavior, and improvement requests.

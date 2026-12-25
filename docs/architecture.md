# Architecture

Culprit is a single, purpose-built Strands agent wrapped in a small product: a run manager that
persists everything, a tool set that does real work in a git repository, hooks that add approval,
budget and observability, and three front doors (CLI, web dashboard, AgentCore Runtime) plus the
nightly automation (`record-nightly` / `watch`), which starts a run without a human.

![Culprit architecture](diagrams/architecture.svg)

Source and the other two views (investigation sequence, deployment): [`diagrams/`](diagrams/).

## Components

| Layer | Module | What it does |
|---|---|---|
| **Front doors** | `culprit/cli.py`, `culprit/web/app.py` + `web/static/index.html`, `culprit/agentcore_app.py` | Typer CLI with a rich live timeline; FastAPI JSON API + server-sent events feeding a single-page dashboard (bisection board, metric chart, approval card, incident report); Bedrock AgentCore Runtime entrypoint (`/invocations`, `/ping`) that streams the same events. |
| **Run manager** | `culprit/service.py` | Creates runs, builds the agent, executes it in a background thread, persists `run.json` / `events.jsonl` / `trace.jsonl`, pauses on interrupts, resumes from any process, produces the structured report and `report.md`. |
| **Agent** | `culprit/agents/investigator.py`, `agents/prompts.py` | One Strands `Agent`: Bedrock Claude by default (Anthropic/OpenAI providers optional), `FileSessionManager` for durable conversations, `SequentialToolExecutor` (experiments share a git repo), `structured_output_model=IncidentReport` for the final report. |
| **Tools** | `culprit/tools/investigation.py` | 12 `@tool`s bound to one investigation: `get_metric_history`, `list_commits`, `show_commit`, `read_file`, `run_experiment`, `start_fix`, `edit_file`, `write_file`, `run_tests`, `open_pull_request`, `notify`, `ask_human`. |
| **Hooks** | `culprit/hooks/approval.py`, `hooks/budget.py`, `hooks/loop_guard.py`, `hooks/tracing.py` | `ApprovalHook` raises a Strands **interrupt** before consequential tools; `BudgetHook` caps experiments; `LoopGuardHook` cancels identical repeated calls and enforces a tool-call cap for the whole run, across pauses; both cancel with instructions the model can act on. `TraceHook` logs every model/tool call and emits UI events. |
| **Evidence** | `culprit/evidence.py` | Decides from the recorded experiments, edits and test runs whether a commit may be named and a pull request opened, and replaces the numbers in the model's report with the recorded ones. |
| **Automation** | `culprit/automation.py` | `culprit record-nightly` (evaluate HEAD, append to the metric store) and `culprit watch` (detect a regression above threshold between nightlies of the same config that has not recovered since, start one investigation per good→bad window, notify the human only for approval). |
| **Adapters** | `culprit/adapters/metric_store.py`, `adapters/github.py`, `adapters/slack.py` | Metric store (JSON reference implementation shaped like MLflow/W&B records), GitHub pull requests (REST) with a local Markdown fallback, Slack webhook with a local fallback. |
| **Offline test policy** | `culprit/agents/scripted_model.py` | A deterministic `strands.models.Model` implementation that replays the churn golden path (generic bisection, hard-coded fix). Integration-test fixture and credential-free demo mode only; it stops after bisection on any other repository. |
| **Demo scenarios** | `culprit/demo/` (`builder.py`, `scenarios.py`, `generator.py`, `fraud_generator.py`) | Generate `churn-model` (known to the offline policy) and `fraud-risk` (unseen): runnable ML projects with seven-commit histories, one silent regression each, and nightly metric histories produced by actually training at each commit. |
| **Evaluator** | `culprit/evaluation.py` | `culprit evaluate`: runs the configured model on a scenario, then independently re-measures the fix branch and re-runs the project's tests; writes `runs/<id>/evaluation.json`. |

## The agent loop

```mermaid
flowchart LR
    A[observe<br/>get_metric_history] --> B[reason<br/>window + candidates]
    B --> C[act<br/>run_experiment on a commit]
    C --> D[inspect<br/>good or bad?]
    D -->|range > 1| C
    D -->|culprit isolated| E[explain<br/>show_commit / read_file]
    E --> F[fix<br/>start_fix / edit_file]
    F --> G[verify<br/>run_experiment on fix branch]
    G -->|metric not recovered| F
    G --> H[guard<br/>write_file test / run_tests]
    H --> M{final code measured,<br/>better and tested?}
    M -->|no: refused, with the reason| F
    M -->|yes| I{{human approval<br/>Strands interrupt}}
    I -->|approve| J[open_pull_request / notify]
    I -->|reject| K[wrap up, keep branch]
    J --> L[IncidentReport<br/>structured output]
    K --> L
```

The loop is designed to be model-driven: the system prompt describes the *method* (calibrate, bisect,
explain, fix, verify, guard, deliver) but every decision — which commit to test next, whether a
result is good or bad, what the mechanism is, what the fix should be — is left to the model, working
from tool results. The tools are deliberately small and honest: they return data and errors, never
conclusions.

What may be *claimed* at the end is not left to the model. `culprit/evidence.py` checks it against what the
run recorded:

| Claim | Needs |
|---|---|
| a pull request | the final code of the fix was measured (only a test file that was added since may differ); with the same config it beats its base commit by at least `regression_threshold` and is closer to the good value than to the base; the last `run_tests` passed on the final code |
| a culprit commit | the commit and every parent measured with the same config, worse than each parent by at least the threshold, inside the last-good → first-bad window of the history, not good again later, the only such commit, and at least half of the whole drop |
| headline, numbers, verdicts, changed files, PR link in the report | taken from the run's records; the model's values are dropped |

The good value is what the last good commit of the history measures with that config, or the parent of a proven
commit. With a history it has to be measured, also if the model never reads the history. Without one, and with
nothing proven, only the comparison with the base is possible; the approval card then shows no good value.

Details that decide borderline cases:

- The fix is a git tree: the base commit plus what `edit_file` and `write_file` wrote. Each experiment and test run
  records the tree it ran on, and the pull request is a commit of exactly that tree. Commits that somebody else makes on
  the fix branch stop the pull request. What a commit hook changes (a formatter, for example) becomes part of the fix,
  which then has to be measured and approved again.
- Every experiment (also its second attempt) and every test run gets its own checkout, which is deleted afterwards. No
  checkpoint, log or cache of an earlier run can change a result or get into the pull request. The price: a `test_command`
  that needs the output of an experiment has to produce it itself, and a large repository is checked out for every run.
- A checkout is deleted without following links, so a dataset that the experiment links into it stays.
- To name a commit, both ends of the history's window have to be measured with the same config: otherwise nobody knows
  how much of the drop that commit explains. Later code that is still bad stands in for the first bad commit, and an end
  that no longer runs is left out.
- The nightly history may end before the commits that a run is about. If the run measures a later drop, and neither the
  drop of the history itself nor a commit inside its window that made the metric worse, that later drop counts. The
  approval card, the pull request and the report then say that the history shows an earlier one, and the confidence is
  at most medium.
- Several measurements of the same code count as the worst of them, and the report lists all.
- Every config used on the fix branch has to agree, except one that says nothing about the fix: it does not show the
  regression, or it fails without the fix as well.
- Once a pull request is open, the fix branch is closed to further edits.

`ApprovalHook` applies the first rule before it asks a human, and the tool applies it again, so it also holds with
auto-approval. Whatever is missing goes to the model as a refusal it can act on, and into the report as
`not_proven`.

Whether a given model actually makes those decisions well is measured, not assumed:
`culprit evaluate --scenario fraud` scores it on a regression the offline test policy cannot solve
(see `validation.md`).

## Human-in-the-loop, done with Strands primitives

`open_pull_request` is guarded by `ApprovalHook`, a `HookProvider` on `BeforeToolCallEvent`:

```python
response = event.interrupt("culprit-approval:open_pull_request", reason={...})
decision, comment = normalize_decision(response)
if decision != "approve":
    event.cancel_tool = "The human REJECTED the action ... finish with a summary."
```

The first time, `event.interrupt` stops the agent loop; `agent(...)` returns with
`stop_reason == "interrupt"` and the run manager persists the run as `awaiting_human`. Because the
agent uses a `FileSessionManager`, a **different process** (the web server, the CLI `culprit resume`,
or a second AgentCore invocation) can rebuild the agent with the same `session_id` and call
`agent([{"interruptResponse": {...}}])`; the hook runs again, receives the decision, and either lets
the tool execute or cancels it with a message the model reasons about. `ask_human` uses the same
mechanism from inside a tool via `ToolContext.interrupt`.

## Data written per run (`runs/<run_id>/`)

| File | Purpose |
|---|---|
| `run.json` | `RunRecord`: status, experiments, fix branch, pending interrupts, human decisions, report, usage |
| `events.jsonl` | UI-facing timeline events (replayed on page load, streamed live over SSE) |
| `trace.jsonl` | Model/tool lifecycle trace (inputs, outputs, durations, stop reasons) |
| `session/` | Strands `FileSessionManager` storage — the conversation and interrupt state |
| `worktrees/<sha>-<random>/` | A fresh detached worktree for each experiment and test run (removed right after it) |
| `fix/` | Worktree of the fix branch `culprit/fix-<run_id>` (kept so the branch stays reviewable; a fix that ends without a pull request is committed there too) |
| `pull_request.md`, `notifications.jsonl` | Local adapters' output when no GitHub/Slack credentials exist |
| `report.json`, `report.md` | The structured `IncidentReport` and its rendered Markdown |

## Sequence (golden path)

```mermaid
sequenceDiagram
    participant U as Engineer
    participant W as Dashboard / CLI
    participant M as RunManager
    participant A as Strands Agent
    participant T as Tools (git, experiments)
    participant H as ApprovalHook
    U->>W: Investigate repo
    W->>M: create_run + start (background thread)
    M->>A: agent(kickoff prompt)
    loop bisection
        A->>T: run_experiment(sha)
        T-->>A: metrics JSON
    end
    A->>T: show_commit / read_file / start_fix / edit_file
    A->>T: run_experiment(fix branch) → recovered
    A->>T: write_file(guard test) / run_tests
    A->>H: BeforeToolCallEvent(open_pull_request)
    H-->>A: interrupt
    A-->>M: stop_reason = interrupt
    M-->>W: status awaiting_human (SSE)
    U->>W: Approve
    W->>M: respond(decision)
    M->>A: agent([interruptResponse])
    A->>T: open_pull_request / notify
    M->>A: agent(report prompt, structured_output_model=IncidentReport)
    A-->>M: IncidentReport
    M-->>W: report event
```

## Deployment shapes

* **Laptop / CI** — `culprit serve` or `culprit investigate`; Bedrock via your AWS credentials.
* **Amazon Bedrock AgentCore Runtime** — `culprit.agentcore_app` in the provided `Dockerfile`
  (linux/arm64, `/invocations` + `/ping`). Sessions are isolated per `runtimeSessionId`; the approval
  round-trip is two invocations (`investigate`, then `respond`). See `deploy-agentcore.md`.
* **Observability** — `trace.jsonl` per run today; Strands emits OpenTelemetry spans, and the container
  starts under `opentelemetry-instrument` so AgentCore Observability / CloudWatch pick them up.

"""FastAPI application: JSON API + server-sent events + the single-page dashboard."""

from __future__ import annotations

import json
import logging
import secrets
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Iterator, Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from culprit.demo.builder import DEMO_MARKER, is_built
from culprit.demo.scenarios import SCENARIOS, generate_scenario
from culprit.gitutil import GitError
from culprit.models import RunStatus
from culprit.service import RunManager, RunNotFound
from culprit.settings import get_settings

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "testserver"}  # testserver: Starlette's TestClient


@asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
    manager.recover_stale_runs()
    yield


def require_known_host(request: Request) -> None:
    """Without an API token, answer only to names of this machine and to CULPRIT_ALLOWED_HOSTS.

    A web page whose own host name is re-pointed to 127.0.0.1 (DNS rebinding) could otherwise start runs,
    and so shell commands, from the user's browser. It cannot know the token, so with one any name is fine.
    """
    settings = manager.settings
    if settings.api_token:
        return
    host = request.headers.get("host", "")
    try:
        name = urlsplit(f"//{host}").hostname
    except ValueError:
        name = None
    if name not in LOCAL_HOSTS | {settings.host.lower(), *settings.allowed_hosts}:
        raise HTTPException(
            400, f"unknown host {host!r}: add its name to CULPRIT_ALLOWED_HOSTS, or set CULPRIT_API_TOKEN"
        )


app = FastAPI(
    title="Culprit",
    version="0.1.0",
    description="ML regression investigator built on Strands Agents.",
    lifespan=_lifespan,
    dependencies=[Depends(require_known_host)],
)
manager = RunManager(get_settings())


@app.exception_handler(RunNotFound)
def run_not_found(_: Request, exc: RunNotFound) -> JSONResponse:
    return JSONResponse({"detail": f"run {exc.args[0]} not found"}, status_code=404)


def require_token(authorization: str | None = Header(default=None)) -> None:
    """Protect mutating endpoints when CULPRIT_API_TOKEN is set (for publicly hosted demos).

    Read endpoints are deliberately left open so that report.md / pull_request.md links work in a
    plain browser tab. docs/self-hosting.md#security spells out what that does and does not cover.
    """
    token = manager.settings.api_token
    # Header bytes arrive decoded as latin-1, and compare_digest accepts only ASCII in str arguments.
    sent = (authorization or "").encode("latin-1")
    if token and not secrets.compare_digest(sent, f"Bearer {token}".encode()):
        raise HTTPException(401, "missing or invalid API token")


DEMO_REPO = Path("demo/churn-model")
DEMO_REPOS = (DEMO_REPO, Path("demo/fraud-risk"))  # both bundled scenarios are allowed in demo-only mode


class StartRequest(BaseModel):
    repo: str = Field(..., description="Local path or git URL of the repository to investigate")
    metric: str | None = None
    task: str = ""
    auto_approve: bool = False


class RespondRequest(BaseModel):
    decision: str | None = Field(None, description="approve | reject")
    comment: str = ""
    answer: str | None = Field(None, description="Free-text answer to an ask_human question")


class DemoRequest(BaseModel):
    scenario: Literal["churn", "fraud"] | None = Field(
        None, description="Which demo to create (default churn)"
    )
    dest: str | None = Field(None, description="Where to create it (default: the scenario's own directory)")
    force: bool = Field(False, description="Rebuild the repository when it already exists")


def _record_payload(run_id: str) -> dict[str, Any]:
    payload = manager.get(run_id).model_dump(mode="json")
    payload["active"] = manager.is_active(run_id)
    return payload


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "model": manager.settings.describe_model()}


@app.get("/api/config")
def config() -> dict[str, Any]:
    settings = manager.settings
    demo_path = DEMO_REPO
    return {
        "model": settings.describe_model(),
        "auth_required": bool(settings.api_token),
        "demo_only": settings.demo_only,
        "provider": settings.model_provider,
        "runs_dir": str(manager.runs_dir.resolve()),
        "max_experiments": settings.max_experiments,
        "approval_tools": list(settings.approval_tools),
        "demo_repo": str(demo_path.resolve()),
        "demo_repo_exists": is_built(demo_path),
        "secondary_demo_repo": str(DEMO_REPOS[1].resolve()),
        "secondary_demo_repo_exists": is_built(DEMO_REPOS[1]),
        "github": bool(settings.github_token),
        "slack": bool(settings.slack_webhook_url),
    }


_demo_lock = threading.Lock()  # a second request must not see, or delete, a half-built repository


@app.post("/api/demo/init", dependencies=[Depends(require_token)])
def demo_init(req: DemoRequest) -> dict[str, Any]:
    """Create a bundled demo repository; one that exists is only rebuilt with ``force``."""
    dest = Path(req.dest) if req.dest else None
    # A request may name one of the default directories instead of the scenario.
    scenario = req.scenario or next(
        (k for k, s in SCENARIOS.items() if dest == Path(s.default_dest)), "churn"
    )
    if dest is None or manager.settings.demo_only:
        dest = Path(SCENARIOS[scenario].default_dest)
    with _demo_lock:
        if is_built(dest) and not req.force:
            return {"scenario": scenario, "path": str(dest.resolve()), "created": False}
        half_built = (dest / ".git" / DEMO_MARKER).exists()  # an earlier build died: start over
        busy = manager.active_run_on(dest)
        if busy:
            raise HTTPException(409, f"run {busy} is using {dest}; rebuild it when the run has stopped")
        try:
            return {
                **generate_scenario(scenario, dest, force=req.force or half_built, quiet=True),
                "created": True,
            }
        except FileExistsError as exc:
            raise HTTPException(409, str(exc))


@app.get("/api/runs")
def list_runs() -> list[dict[str, Any]]:
    out = []
    for r in manager.list_runs():
        out.append(
            {
                "run_id": r.run_id,
                "status": r.status.value,
                "metric": r.metric,
                "repo_path": r.repo_path,
                "created_at": r.created_at,
                "culprit": r.report.culprit_commit if r.report else None,
                "experiments": len(r.experiments),
                "active": manager.is_active(r.run_id),
            }
        )
    return out


@app.post("/api/runs", status_code=201, dependencies=[Depends(require_token)])
def start_run(req: StartRequest) -> dict[str, Any]:
    if manager.settings.demo_only:
        # Public demo hosting: only the bundled demo repository may be investigated (its experiment
        # command is known); arbitrary repositories would let anyone run shell commands here.
        allowed = {p.resolve() for p in DEMO_REPOS}
        if Path(req.repo).expanduser().resolve() not in allowed:
            raise HTTPException(
                403,
                "this instance only investigates the bundled demo repositories: "
                + ", ".join(map(str, sorted(allowed))),
            )
        req.auto_approve = False
    try:
        manager.preflight()  # also part of start(), but by then a run that can never start would exist
        record = manager.create_run(req.repo, metric=req.metric, task=req.task, auto_approve=req.auto_approve)
        manager.start(record.run_id, background=True)
    except (FileNotFoundError, ValueError, GitError) as exc:
        raise HTTPException(400, str(exc))
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    return _record_payload(record.run_id)


@app.get("/api/runs/{run_id}")
def get_run(run_id: str) -> dict[str, Any]:
    return _record_payload(run_id)


@app.get("/api/runs/{run_id}/events")
def get_events(run_id: str, after: int = 0) -> list[dict[str, Any]]:
    _record_payload(run_id)
    return [e.model_dump(mode="json") for e in manager.events(run_id, after)]


@app.get("/api/runs/{run_id}/stream")
def stream_events(
    run_id: str,
    after: int = 0,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    _record_payload(run_id)
    # An EventSource that reconnects on its own replays the ORIGINAL url, so `after` is stale by then.
    # The browser sends the last id it saw in Last-Event-ID; trust it when it is ahead of the query.
    if last_event_id:
        try:
            after = max(after, int(last_event_id))
        except ValueError:
            log.warning("ignoring non-numeric Last-Event-ID %r for run %s", last_event_id, run_id)

    def generate() -> Iterator[str]:
        for event in manager.subscribe(run_id, after_seq=after, timeout=10.0):
            if event is None:
                yield ": keep-alive\n\n"
                continue
            yield f"id: {event.seq}\ndata: {event.model_dump_json()}\n\n"
        yield "event: done\ndata: {}\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/runs/{run_id}/respond", dependencies=[Depends(require_token)])
def respond(run_id: str, req: RespondRequest) -> dict[str, Any]:
    record = manager.get(run_id)
    if record.status != RunStatus.AWAITING_HUMAN:
        raise HTTPException(409, f"run is {record.status.value}, not awaiting a human")
    response: Any
    if req.answer is not None:
        response = req.answer
    elif req.decision:
        response = {"decision": req.decision, "comment": req.comment}
    else:
        raise HTTPException(400, "provide decision (approve/reject) or answer")
    try:
        manager.respond(run_id, response, background=True)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    return _record_payload(run_id)


@app.get("/api/runs/{run_id}/report.md", response_class=PlainTextResponse)
def report_markdown(run_id: str) -> str:
    md = manager.report_markdown(run_id)
    if md is None:
        raise HTTPException(404, "no report yet")
    return md


@app.get("/api/runs/{run_id}/pull_request.md", response_class=PlainTextResponse)
def pull_request_markdown(run_id: str) -> str:
    md = manager.run_file(run_id, "pull_request.md")
    if md is None:
        raise HTTPException(404, "no local pull request file")
    return md


@app.get("/api/runs/{run_id}/trace")
def trace(run_id: str) -> list[dict[str, Any]]:
    text = manager.run_file(run_id, "trace.jsonl") or ""
    return [json.loads(line) for line in text.splitlines() if line.strip()]

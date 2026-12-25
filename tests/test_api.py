"""Web API: start a run, stream/poll events, approve, read the report."""

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from culprit import gitutil


@pytest.fixture
def client(demo_repo, offline_settings, monkeypatch):
    from culprit.service import RunManager
    from culprit.web import app as web

    monkeypatch.setattr(web, "manager", RunManager(offline_settings))
    with TestClient(web.app) as c:
        yield c
    repo = Path(demo_repo["path"])
    gitutil.prune_worktrees(repo)
    for line in gitutil.run_git(repo, "branch", "--list", "culprit/*").splitlines():
        gitutil.run_git(repo, "branch", "-D", line.strip().lstrip("+ "), check=False)


def _wait_for(client: TestClient, run_id: str, statuses: set[str], timeout: float = 120) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        data = client.get(f"/api/runs/{run_id}").json()
        if data["status"] in statuses:
            return data
        time.sleep(0.5)
    raise AssertionError(
        f"run {run_id} did not reach {statuses}; last status {data['status']} ({data.get('error')})"
    )


def test_health_config_and_index(client: TestClient):
    assert client.get("/api/health").json()["status"] == "ok"
    cfg = client.get("/api/config").json()
    assert cfg["provider"] == "scripted" and cfg["max_experiments"] >= 1
    assert "Culprit" in client.get("/").text


def test_full_run_through_the_api(client: TestClient, demo_repo):
    resp = client.post("/api/runs", json={"repo": demo_repo["path"], "task": "nightly F1 dropped"})
    assert resp.status_code == 201, resp.text
    run_id = resp.json()["run_id"]

    data = _wait_for(client, run_id, {"awaiting_human", "failed"})
    assert data["status"] == "awaiting_human", data.get("error")
    assert client.post(f"/api/runs/{run_id}/respond", json={}).status_code == 400

    events = client.get(f"/api/runs/{run_id}/events").json()
    kinds = [e["kind"] for e in events]
    assert kinds[0] == "status" and "candidates" in kinds and "interrupt" in kinds
    assert client.get(f"/api/runs/{run_id}/report.md").status_code == 404

    resp = client.post(f"/api/runs/{run_id}/respond", json={"decision": "approve", "comment": "ship"})
    assert resp.status_code == 200
    assert client.post(f"/api/runs/{run_id}/respond", json={"decision": "approve"}).status_code == 409

    data = _wait_for(client, run_id, {"completed", "failed"})
    assert data["status"] == "completed", data.get("error")
    assert data["report"]["culprit_commit"] == demo_repo["culprit"][:7]
    assert "Root cause" in client.get(f"/api/runs/{run_id}/report.md").text
    assert client.get(f"/api/runs/{run_id}/pull_request.md").status_code == 200
    runs = client.get("/api/runs").json()
    assert runs[0]["run_id"] == run_id and runs[0]["culprit"] == demo_repo["culprit"][:7]
    trace = client.get(f"/api/runs/{run_id}/trace").json()
    assert any(t["event"] == "tool_start" for t in trace)


def test_bad_repo_is_rejected(client: TestClient, tmp_path: Path):
    assert client.post("/api/runs", json={"repo": str(tmp_path / "missing")}).status_code == 400
    assert client.get("/api/runs/nope").status_code == 404


def test_api_token_and_demo_only_mode(demo_repo, offline_settings, monkeypatch, tmp_path):
    from culprit.service import RunManager
    from culprit.web import app as web

    offline_settings.api_token = "s3cret"
    offline_settings.demo_only = True
    monkeypatch.setattr(web, "manager", RunManager(offline_settings))
    monkeypatch.chdir(tmp_path)  # DEMO_REPO resolves relative to cwd; nothing exists here
    with TestClient(web.app) as c:
        assert c.get("/api/config").json()["auth_required"] is True
        assert c.post("/api/runs", json={"repo": demo_repo["path"]}).status_code == 401
        headers = {"Authorization": "Bearer s3cret"}
        # authenticated, but not the demo repository -> refused in demo-only mode
        assert c.post("/api/runs", json={"repo": demo_repo["path"]}, headers=headers).status_code == 403
        assert c.post("/api/runs/nope/respond", json={"decision": "approve"}).status_code == 401


def test_stale_running_runs_are_marked_failed_on_restart(demo_repo, offline_settings, tmp_path):
    """A run left 'running' by a dead process must not hang subscribers after a restart."""
    from culprit.models import RunStatus
    from culprit.service import RunManager

    mgr = RunManager(offline_settings)
    record = mgr.create_run(demo_repo["path"])
    record.status = RunStatus.RUNNING
    (mgr.runs_dir / record.run_id / "run.json").write_text(record.model_dump_json(indent=2), encoding="utf-8")
    fresh = RunManager(offline_settings)  # simulates a process restart
    assert record.run_id in fresh.recover_stale_runs() or fresh.get(record.run_id).status == RunStatus.FAILED
    assert fresh.get(record.run_id).status == RunStatus.FAILED
    assert list(fresh.subscribe(record.run_id)) == []  # terminates immediately


def test_api_auto_approval_is_scoped_to_one_run(client, demo_repo, monkeypatch):
    from culprit.service import RunManager
    from culprit.web import app as web

    monkeypatch.setattr(web.manager, "start", lambda *args, **kwargs: None)
    first = client.post("/api/runs", json={"repo": demo_repo["path"], "auto_approve": True})
    second = client.post("/api/runs", json={"repo": demo_repo["path"]})
    assert first.status_code == second.status_code == 201
    assert web.manager.settings.auto_approve is False
    # A fresh process restores the choice for each run, without changing the other run.
    restored = RunManager(web.manager.settings)
    assert restored._context(restored.get(first.json()["run_id"])).settings.auto_approve is True
    assert restored._context(restored.get(second.json()["run_id"])).settings.auto_approve is False


# -- start errors, run ids, hosts, demo repositories -------------------------------------------------------


def test_missing_provider_is_503_and_leaves_no_run(client, demo_repo, monkeypatch):
    from culprit.web import app as web

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    web.manager.settings.model_provider = "anthropic"
    resp = client.post("/api/runs", json={"repo": demo_repo["path"]})
    assert resp.status_code == 503 and "ANTHROPIC_API_KEY" in resp.json()["detail"]
    assert client.get("/api/runs").json() == []


def test_failed_clone_is_400_without_the_credentials(client):
    resp = client.post("/api/runs", json={"repo": "https://bot:s3cret@127.0.0.1:1/x.git"})
    assert resp.status_code == 400 and "127.0.0.1:1/x.git" in resp.json()["detail"]
    assert "s3cret" not in resp.text


def test_misconfigured_provider_does_not_consume_an_approval(client, tmp_path, monkeypatch):
    from scripted_runs import make_repo, use_policy

    from culprit.web import app as web

    use_policy(monkeypatch)
    run_id = client.post("/api/runs", json={"repo": str(make_repo(tmp_path / "repo"))}).json()["run_id"]
    web.manager.wait(run_id)
    web.manager.settings.model_provider = "nonsense"
    resp = client.post(f"/api/runs/{run_id}/respond", json={"decision": "approve"})
    assert resp.status_code == 503, resp.text
    assert client.get(f"/api/runs/{run_id}").json()["status"] == "awaiting_human"


@pytest.mark.parametrize("escape", ["..%5C..%5Coutside", "..%5Coutside", "{drive}", "%2E%2E"])
def test_run_ids_cannot_reach_files_outside_the_runs_directory(client, tmp_path, escape):
    from urllib.parse import quote

    outside = tmp_path / "outside"
    outside.mkdir()
    for name in ("report.md", "pull_request.md", "trace.jsonl", "events.jsonl", "run.json"):
        (outside / name).write_text('{"secret": 1}', encoding="utf-8")
    run_id = escape.replace("{drive}", quote(str(outside), safe=""))
    for suffix in ("", "/report.md", "/pull_request.md", "/trace", "/events", "/stream"):
        resp = client.get(f"/api/runs/{run_id}{suffix}")
        assert resp.status_code == 404 and "secret" not in resp.text, suffix
    assert client.post(f"/api/runs/{run_id}/respond", json={"decision": "approve"}).status_code == 404


def test_foreign_host_names_are_refused_only_without_a_token(client):
    from culprit.web import app as web

    for host in ("localhost:8000", "127.0.0.1", "[::1]:8000", "LOCALHOST"):
        assert client.get("/api/health", headers={"Host": host}).status_code == 200, host
    for host in ("evil.example:8000", "evil_x.example", "localhost.evil.example", ""):
        for path in ("/", "/api/runs"):
            assert client.get(path, headers={"Host": host}).status_code == 400, host
        assert client.post("/api/runs", json={"repo": "x"}, headers={"Host": host}).status_code == 400
    assert "CULPRIT_ALLOWED_HOSTS" in client.get("/", headers={"Host": "evil.example"}).json()["detail"]

    web.manager.settings.allowed_hosts = ("culprit.example.com",)
    assert client.get("/api/health", headers={"Host": "culprit.example.com"}).status_code == 200
    web.manager.settings.allowed_hosts = ()
    web.manager.settings.host = "MyBox"  # browsers send host names in lower case
    assert client.get("/api/health", headers={"Host": "mybox:8000"}).status_code == 200
    web.manager.settings.api_token = "s3cret"  # a rebinding page cannot know the token
    assert client.get("/api/health", headers={"Host": "culprit.example.com"}).status_code == 200


def test_non_ascii_authorization_header_is_401(client):
    from culprit.web import app as web

    web.manager.settings.api_token = "s3cret"
    for value in ("Bearer s3cr\u00e9t", "Bearer \u0441\u0435\u043a\u0440\u0435\u0442"):
        headers = {"Authorization": value.encode("utf-8")}
        assert client.post("/api/runs", json={"repo": "x"}, headers=headers).status_code == 401
    web.manager.settings.api_token = "s3cr\u00e9t"
    headers = {"Authorization": "Bearer s3cr\u00e9t".encode("utf-8")}
    assert client.post("/api/runs", json={"repo": "missing"}, headers=headers).status_code == 400


def test_serving_recovers_runs_of_a_dead_process(offline_settings, tmp_path, monkeypatch):
    from scripted_runs import make_repo

    from culprit.models import RunStatus
    from culprit.service import RunManager
    from culprit.web import app as web

    mgr = RunManager(offline_settings)
    record = mgr.create_run(make_repo(tmp_path / "repo"))
    record.status = RunStatus.RUNNING
    (mgr.runs_dir / record.run_id / "run.json").write_text(record.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr(web, "manager", RunManager(offline_settings))
    with TestClient(web.app) as c:
        assert c.get(f"/api/runs/{record.run_id}").json()["status"] == "failed"


@pytest.fixture
def built(client, tmp_path, monkeypatch) -> list:
    """Work in tmp_path and record demo builds; the builder itself is covered by test_demo_repo.py."""
    from scripted_runs import make_repo

    from culprit.demo.builder import DEMO_MARKER
    from culprit.web import app as web

    calls = []

    def fake_build(scenario, dest, force=False, quiet=False):
        calls.append((scenario, Path(dest).resolve(), force))
        if not Path(dest).exists():
            make_repo(Path(dest), scenario)
            (Path(dest) / ".git" / DEMO_MARKER).write_text(scenario, encoding="utf-8")
        elif not force or not (Path(dest) / ".git" / DEMO_MARKER).exists():
            raise FileExistsError(f"{dest} already exists")
        return {"scenario": scenario, "path": str(dest)}

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(web, "generate_scenario", fake_build)
    return calls


@pytest.mark.parametrize("demo_only", [False, True])
@pytest.mark.parametrize("body", [{"scenario": "fraud"}, {"dest": "demo/fraud-risk"}])
def test_fraud_demo_can_be_created_and_investigated(client, built, tmp_path, monkeypatch, body, demo_only):
    from culprit.web import app as web

    web.manager.settings.demo_only = demo_only
    resp = client.post("/api/demo/init", json=body)
    assert resp.status_code == 200 and resp.json()["scenario"] == "fraud", resp.text
    assert built == [("fraud", tmp_path / "demo" / "fraud-risk", False)]
    monkeypatch.setattr(web.manager, "start", lambda *args, **kwargs: None)
    assert client.post("/api/runs", json={"repo": "demo/fraud-risk"}).status_code == 201


def test_demo_only_mode_ignores_a_custom_destination(client, built, tmp_path):
    from culprit.web import app as web

    assert client.post("/api/demo/init", json={"dest": str(tmp_path / "mine")}).status_code == 200
    web.manager.settings.demo_only = True
    assert client.post("/api/demo/init", json={"dest": str(tmp_path / "other")}).status_code == 200
    assert [dest for _, dest, _ in built] == [tmp_path / "mine", tmp_path / "demo" / "churn-model"]


def test_existing_demo_is_rebuilt_only_on_request_and_never_under_a_run(client, built, tmp_path, monkeypatch):
    import threading

    from culprit.web import app as web

    assert client.post("/api/demo/init", json={}).json()["created"] is True
    again = client.post("/api/demo/init", json={})
    assert again.status_code == 200 and again.json()["created"] is False and len(built) == 1
    monkeypatch.setattr(web.manager, "start", lambda *args, **kwargs: None)
    run_id = client.post("/api/runs", json={"repo": "demo/churn-model"}).json()["run_id"]
    monkeypatch.setitem(web.manager._threads, run_id, threading.current_thread())
    resp = client.post("/api/demo/init", json={"dest": "demo/churn-model", "force": True})
    assert resp.status_code == 409 and run_id in resp.json()["detail"] and len(built) == 1
    monkeypatch.delitem(web.manager._threads, run_id)
    assert client.post("/api/demo/init", json={"dest": "demo/churn-model", "force": True}).status_code == 200
    assert built[-1] == ("churn", tmp_path / "demo" / "churn-model", True)

    (tmp_path / "mine").mkdir()
    assert client.post("/api/demo/init", json={"dest": "mine"}).status_code == 409


def test_a_demo_that_was_only_half_built_is_built_again(client, built, tmp_path):
    from culprit.demo.builder import DEMO_MARKER, UNFINISHED

    client.post("/api/demo/init", json={})
    marker = tmp_path / "demo" / "churn-model" / ".git" / DEMO_MARKER
    marker.write_text(f"churn\n{UNFINISHED}\n", encoding="utf-8")
    assert client.get("/api/config").json()["demo_repo_exists"] is False
    assert client.post("/api/demo/init", json={}).json()["created"] is True
    assert built[-1] == ("churn", tmp_path / "demo" / "churn-model", True)


def test_an_edited_demo_is_neither_rebuilt_nor_breaks_the_page(client, built, tmp_path):
    client.post("/api/demo/init", json={})
    (tmp_path / "demo" / "churn-model" / ".culprit.yaml").write_text('metric: "f1\n', encoding="utf-8")
    config = client.get("/api/config")
    assert config.status_code == 200 and config.json()["demo_repo_exists"] is True
    assert client.post("/api/demo/init", json={}).json()["created"] is False
    assert len(built) == 1

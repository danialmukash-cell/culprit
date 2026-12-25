"""Run lifecycle: cloning, limits, approvals under failure and concurrency, recovery, event streaming."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from scripted_runs import REPORT, commit_file, fix_policy, make_repo, use_policy, wants_report

from culprit import gitutil, service
from culprit.agents.scripted_model import AssistantTurn, ScriptedModel, ToolCall, observed_calls
from culprit.models import RunStatus
from culprit.service import RunManager, RunNotFound
from culprit.settings import Settings


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path / "repo")


@pytest.fixture
def remotes(tmp_path: Path, monkeypatch) -> Path:
    """Directory that git serves as https://example.invalid/ (no network involved)."""
    root = tmp_path / "remotes"
    root.mkdir()
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    for i, prefix in enumerate(("https://example.invalid/", "https://bot:s3cret@example.invalid/")):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", f"url.{root.as_uri()}/.insteadOf")
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", prefix)
    return root


def _paused_run(manager: RunManager, repo: Path) -> str:
    record = manager.start(manager.create_run(repo).run_id, background=False)
    assert record.status == RunStatus.AWAITING_HUMAN, record.error
    return record.run_id


# -- cloning ---------------------------------------------------------------------------------------------


def _who(record) -> str:
    return (Path(record.repo_path) / "who.txt").read_text(encoding="utf-8")


def test_same_repository_name_from_two_owners_is_cloned_twice(manager, remotes):
    make_repo(remotes / "alice" / "model.git", "alice")
    make_repo(remotes / "bob" / "model.git", "bob")
    alice = manager.create_run("https://example.invalid/alice/model.git")
    bob = manager.create_run("https://example.invalid/bob/model.git")
    assert (_who(alice), _who(bob)) == ("alice", "bob")


def test_existing_clone_follows_the_remote_head(manager, remotes):
    upstream = make_repo(remotes / "alice" / "model.git", "old")
    url = "https://example.invalid/alice/model.git"
    first = manager.create_run(url)
    commit_file(upstream, "who.txt", "new")
    second = manager.create_run(url)
    assert second.repo_path == first.repo_path
    assert _who(second) == "new"
    assert gitutil.resolve_sha(second.repo_path, "main") == gitutil.resolve_sha(upstream, "main")

    gitutil.run_git(upstream, "checkout", "-q", "-b", "trunk")
    commit_file(upstream, "who.txt", "renamed")
    gitutil.run_git(upstream, "branch", "-D", "main")
    renamed = manager.create_run(url)
    assert _who(renamed) == "renamed"
    assert gitutil.resolve_base_branch(renamed.repo_path, "main") == "trunk"  # not the stale local main


def test_update_keeps_a_fix_branch_that_is_checked_out_in_the_clone(manager, remotes):
    make_repo(remotes / "model.git")
    clone = manager.create_run("https://example.invalid/model.git").repo_path
    gitutil.run_git(clone, "checkout", "-q", "-b", "culprit/fix-1")
    fix = commit_file(Path(clone), "guard.py", "y = 2\n")
    manager.create_run("https://example.invalid/model.git")
    assert gitutil.resolve_sha(clone, "culprit/fix-1") == fix


def test_repository_that_was_empty_at_first_can_be_used_later(manager, remotes):
    upstream = remotes / "model.git"
    upstream.mkdir()
    gitutil.run_git(upstream, "init", "-q", "-b", "main")
    with pytest.raises(ValueError, match="experiment_command"):
        manager.create_run("https://example.invalid/model.git")
    (upstream / ".culprit.yaml").write_text('experiment_command: "echo"\n', encoding="utf-8")
    commit_file(upstream, "who.txt", "filled")
    assert _who(manager.create_run("https://example.invalid/model.git")) == "filled"


@pytest.mark.parametrize("old_branch_stays", [False, True])
def test_pull_request_survives_a_new_default_branch_during_the_pause(
    manager, remotes, monkeypatch, old_branch_stays
):
    upstream = make_repo(remotes / "model.git")
    use_policy(monkeypatch)
    url = "https://example.invalid/model.git"
    paused = manager.start(manager.create_run(url).run_id, background=False)
    gitutil.run_git(upstream, "checkout", "-q", "-b", "trunk")
    if not old_branch_stays:
        gitutil.run_git(upstream, "branch", "-D", "main")
    manager.create_run(url)
    record = manager.respond(paused.run_id, {"decision": "approve"}, background=False)
    assert record.pull_request is not None, record.summary
    assert record.pull_request["base"] == ("origin/main" if old_branch_stays else "trunk")


def test_clone_uses_a_configured_branch_that_is_not_the_remote_default(manager, remotes):
    upstream = make_repo(remotes / "model.git")
    with (upstream / ".culprit.yaml").open("a", encoding="utf-8") as fh:
        fh.write("main_branch: develop\n")
    commit_file(upstream, "who.txt", "main")
    gitutil.run_git(upstream, "branch", "develop")
    record = manager.create_run("https://example.invalid/model.git")
    assert record.warnings == []
    assert gitutil.resolve_base_branch(record.repo_path, "develop") == "origin/develop"


def test_clone_is_left_alone_while_a_run_on_it_is_active(manager, remotes, monkeypatch):
    upstream = make_repo(remotes / "model.git", "old")
    url = "https://example.invalid/model.git"
    first = manager.create_run(url)
    commit_file(upstream, "who.txt", "new")
    monkeypatch.setitem(manager._threads, first.run_id, threading.current_thread())
    assert _who(manager.create_run(url)) == "old"
    monkeypatch.delitem(manager._threads, first.run_id)
    assert _who(manager.create_run(url)) == "new"


def test_interrupted_clone_is_not_reused(manager, remotes, monkeypatch):
    make_repo(remotes / "model.git", "alice")
    real = gitutil.run_git

    def killed_half_way(repo, *args, **kwargs):
        if args[0] == "clone":
            Path(args[-1]).mkdir(parents=True)
            raise gitutil.GitError("killed")
        return real(repo, *args, **kwargs)

    monkeypatch.setattr(gitutil, "run_git", killed_half_way)
    with pytest.raises(gitutil.GitError):
        manager.create_run("https://example.invalid/model.git")
    monkeypatch.setattr(gitutil, "run_git", real)
    assert _who(manager.create_run("https://example.invalid/model.git")) == "alice"


def test_url_credentials_never_reach_errors_or_paths(manager, remotes):
    make_repo(remotes / "model.git", "alice")
    record = manager.create_run("https://bot:s3cret@example.invalid/model.git")
    assert _who(record) == "alice" and "s3cret" not in record.model_dump_json()
    for url in (
        "https://bot:s3cret@example.invalid/none.git",
        "https://bot:s3@cret@example.invalid/none.git",
    ):
        with pytest.raises(gitutil.GitError) as caught:
            manager.create_run(url)
        assert "example.invalid/none.git" in str(caught.value)
        assert "cret" not in str(caught.value) and caught.value.__suppress_context__


def test_warning_names_the_branch_a_fix_will_start_from(manager, repo):
    assert manager.create_run(repo).warnings == []
    gitutil.run_git(repo, "branch", "-m", "main", "trunk")
    (warning,) = manager.create_run(repo).warnings
    assert "'main' does not exist" in warning and "'trunk'" in warning


@pytest.mark.parametrize("configured", [False, True])
def test_old_copy_of_a_renamed_branch_is_not_used_silently(manager, repo, tmp_path, configured):
    if configured:
        with (repo / ".culprit.yaml").open("a", encoding="utf-8") as fh:
            fh.write("main_branch: main\n")
        commit_file(repo, "who.txt", "configured")
    clone = tmp_path / "clone"
    gitutil.run_git(tmp_path, "clone", "-q", str(repo), str(clone))
    gitutil.run_git(repo, "branch", "-m", "main", "trunk")
    commit_file(repo, "who.txt", "new")
    for args in (["branch", "-m", "main", "trunk"], ["fetch", "-q"], ["remote", "set-head", "origin", "-a"]):
        gitutil.run_git(clone, *args)  # what a developer does; the old origin/main stays behind
    gitutil.run_git(clone, "reset", "-q", "--hard", "origin/trunk")
    (warning,) = manager.create_run(clone).warnings
    assert ("'origin/main'" if configured else "'trunk'") in warning


# -- limits and accounting -------------------------------------------------------------------------------


def test_runaway_model_is_stopped_and_still_reports(manager, repo, monkeypatch):
    def runaway(messages, tool_specs):
        if wants_report(tool_specs):
            return AssistantTurn(None, [ToolCall("IncidentReport", REPORT)])
        return AssistantTurn(None, [ToolCall("list_commits", {"good_ref": "HEAD", "bad_ref": "HEAD"})])

    manager.settings.max_tool_calls = 5
    use_policy(monkeypatch, runaway)
    record = manager.start(manager.create_run(repo).run_id, background=False)
    assert record.status == RunStatus.COMPLETED, record.error
    assert record.report is not None and "limit" in record.summary
    assert record.model_calls <= 5 + service.TURN_MARGIN + 1


def test_model_that_never_writes_the_report_is_stopped_too(manager, repo, monkeypatch):
    def never_reports(messages, tool_specs):
        if wants_report(tool_specs):
            return AssistantTurn(None, [ToolCall("list_commits", {"good_ref": "HEAD", "bad_ref": "HEAD"})])
        return AssistantTurn("finished")

    use_policy(monkeypatch, never_reports)
    record = manager.start(manager.create_run(repo).run_id, background=False)
    assert record.status == RunStatus.FAILED and "limit_turns" in record.error
    assert record.model_calls <= 1 + 2 * service.TURN_MARGIN


def test_tool_cap_survives_a_resume_without_counting_the_approved_call_twice(manager, repo, monkeypatch):
    def keeps_reading(messages, tool_specs):
        seen = observed_calls(messages)
        turn = fix_policy(messages, tool_specs)
        if turn.text == "finished" and len(seen) < 5:
            return AssistantTurn(None, [ToolCall("read_file", {"path": f"{len(seen)}.py"})])
        return turn

    manager.settings.max_tool_calls = 3  # start_fix, write_file, open_pull_request
    use_policy(monkeypatch, keeps_reading)
    run_id = _paused_run(manager, repo)
    record = manager.respond(run_id, {"decision": "approve"}, background=False)
    assert record.status == RunStatus.COMPLETED, record.error
    assert record.pull_request is not None  # the approved call itself is within the cap
    ends = [e.data for e in manager.events(run_id) if e.kind == "tool_end"]
    assert [e["tool"] for e in ends if e["cancelled"]] == ["read_file", "read_file"]


def test_nobody_is_asked_to_approve_a_call_beyond_the_cap(manager, repo, monkeypatch):
    manager.settings.max_tool_calls = 2  # start_fix, write_file
    use_policy(monkeypatch)
    record = manager.start(manager.create_run(repo).run_id, background=False)
    assert record.status == RunStatus.COMPLETED, record.error
    assert record.pull_request is None and record.human_responses == []


def test_token_usage_is_not_counted_twice(manager, repo, monkeypatch):
    class Metered(ScriptedModel):
        async def stream(self, *args, **kwargs):
            async for event in super().stream(*args, **kwargs):
                if "metadata" in event:
                    event["metadata"]["usage"] = {"inputTokens": 100, "outputTokens": 10, "totalTokens": 110}
                yield event

    use_policy(monkeypatch, model_class=Metered)
    run_id = _paused_run(manager, repo)
    record = manager.respond(run_id, {"decision": "approve"}, background=False)
    assert record.status == RunStatus.COMPLETED, record.error
    assert record.model_calls == 5
    assert (record.input_tokens, record.output_tokens) == (500, 50)


# -- approvals -------------------------------------------------------------------------------------------


def test_rejected_fix_is_committed_on_its_branch(manager, repo, monkeypatch):
    use_policy(monkeypatch)
    run_id = _paused_run(manager, repo)
    record = manager.respond(run_id, {"decision": "reject"}, background=False)
    assert record.status == RunStatus.COMPLETED, record.error
    assert record.pull_request is None
    assert "guard.py" in gitutil.run_git(repo, "diff", "--name-only", f"main...{record.fix_branch}")
    assert gitutil.run_git(record.fix_worktree, "status", "--porcelain") == ""


def test_simultaneous_answers_resume_the_run_once(manager, repo, monkeypatch):
    use_policy(monkeypatch)
    run_id = _paused_run(manager, repo)
    context, barrier, outcomes = manager._context, threading.Barrier(2), []

    def slow_context(record):
        time.sleep(0.3)  # both callers are past the status check by then, unless a lock keeps one out
        return context(record)

    def answer(decision: str) -> None:
        barrier.wait()
        try:
            manager.respond(run_id, {"decision": decision}, background=True)
            outcomes.append("accepted")
        except Exception as exc:
            outcomes.append(type(exc).__name__)

    monkeypatch.setattr(manager, "_context", slow_context)
    callers = [threading.Thread(target=answer, args=(d,)) for d in ("approve", "reject")]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join()
    assert sorted(outcomes) == ["ValueError", "accepted"]
    record = manager.wait(run_id)
    assert record.status == RunStatus.COMPLETED, record.error
    assert len(record.human_responses) == 1


def test_respond_checks_the_provider_before_touching_the_run(manager, repo, monkeypatch):
    use_policy(monkeypatch)
    run_id = _paused_run(manager, repo)
    before = manager.get(run_id)
    manager.settings.model_provider = "nonsense"
    with pytest.raises(RuntimeError, match="unknown CULPRIT_MODEL_PROVIDER"):
        manager.respond(run_id, {"decision": "approve"}, background=False)
    assert manager.get(run_id) == before


def test_resuming_with_another_provider_is_logged(manager, repo, monkeypatch, caplog):
    use_policy(monkeypatch)
    run_id = _paused_run(manager, repo)
    monkeypatch.setattr(manager, "preflight", lambda: None)
    manager.settings.model_provider = "bedrock"
    manager.respond(run_id, {"decision": "approve"}, background=False)
    assert "was started with scripted" in caplog.text and "bedrock:default" in caplog.text


def test_answer_is_not_lost_when_the_agent_cannot_be_built(manager, repo, monkeypatch):
    use_policy(monkeypatch)
    run_id = _paused_run(manager, repo)
    pending = manager.get(run_id).pending_interrupts

    def broken(ctx):
        raise ImportError("no such provider package")

    monkeypatch.setattr(service, "build_agent", broken)
    record = manager.respond(run_id, {"decision": "approve"}, background=False)
    assert record.status == RunStatus.AWAITING_HUMAN and record.pending_interrupts == pending
    assert "no such provider package" in record.error
    assert manager.events(run_id)[-1].kind == "interrupt"

    use_policy(monkeypatch)
    record = manager.respond(run_id, {"decision": "approve"}, background=False)
    assert record.status == RunStatus.COMPLETED and record.pull_request and record.error is None


def test_driving_a_run_stops_when_the_answer_cannot_be_delivered(manager, repo, monkeypatch):
    use_policy(monkeypatch)
    asked = []

    def broken(ctx):
        raise ImportError("no such provider package")

    def decide(interrupts):
        asked.append(interrupts)
        assert len(asked) == 1, "asked for the same decision again and again"
        monkeypatch.setattr(service, "build_agent", broken)
        return {"decision": "approve"}

    record = manager.run_to_completion(manager.create_run(repo).run_id, decide)
    assert record.status == RunStatus.AWAITING_HUMAN and "no such provider package" in record.error


def test_run_that_fails_after_the_decision_can_be_restarted(manager, repo, monkeypatch):
    def throttled(messages, tool_specs):
        if fix_policy(messages, tool_specs).text == "finished":
            raise RuntimeError("ThrottlingException")
        return fix_policy(messages, tool_specs)

    use_policy(monkeypatch, throttled)
    run_id = _paused_run(manager, repo)
    record = manager.respond(run_id, {"decision": "approve"}, background=False)
    assert record.status == RunStatus.FAILED and record.pending_interrupts == []
    assert record.pull_request is not None

    use_policy(monkeypatch)
    record = manager.start(run_id, background=False)
    assert record.status == RunStatus.COMPLETED and record.error is None


# -- preflight -------------------------------------------------------------------------------------------


def test_unknown_approval_tool_is_refused(offline_settings: Settings, monkeypatch):
    monkeypatch.setenv("CULPRIT_APPROVAL_TOOLS", "open_pull_requests, notify")
    with pytest.raises(RuntimeError, match="CULPRIT_APPROVAL_TOOLS.*'open_pull_requests'"):
        RunManager(Settings()).preflight()


@pytest.mark.parametrize("value", ["", " , ", "open_pull_request", "notify, run_experiment"])
def test_documented_approval_tool_values_pass_preflight(offline_settings, monkeypatch, value):
    monkeypatch.setenv("CULPRIT_APPROVAL_TOOLS", value)
    RunManager(Settings()).preflight()


@pytest.mark.parametrize("provider", ["anthropic", "openai"])
def test_preflight_reports_a_missing_provider_package(manager, monkeypatch, provider):
    monkeypatch.setenv(f"{provider.upper()}_API_KEY", "test-value")
    monkeypatch.setattr(service, "find_spec", lambda name: None)
    manager.settings.model_provider = provider
    with pytest.raises(RuntimeError, match=rf"strands-agents\[{provider}\]"):
        manager.preflight()


# -- persistence -----------------------------------------------------------------------------------------


def test_opening_the_runs_directory_does_not_fail_live_runs(manager, repo):
    record = manager.create_run(repo)
    record.status = RunStatus.RUNNING
    manager._write_record(record)
    other = RunManager(manager.settings)  # e.g. `culprit runs` in a second terminal
    assert other.get(record.run_id).status == RunStatus.RUNNING
    assert other.recover_stale_runs() == [record.run_id]
    assert other.get(record.run_id).status == RunStatus.FAILED
    assert [p.name for p in (manager.runs_dir / record.run_id).glob("run.json*")] == ["run.json"]


def test_runs_are_stored_as_utf8_whatever_the_locale(manager, repo):
    task = "f1 \u2192 0.7 \u4e2d"
    script = (
        "import sys\nfrom culprit.service import RunManager\nfrom culprit.settings import Settings\n"
        f"print(RunManager(Settings()).create_run(sys.argv[1], task={task!a}).run_id)"
    )
    env = {**os.environ, "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0", "LC_ALL": "C"}
    done = subprocess.run([sys.executable, "-c", script, str(repo)], env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert manager.get(done.stdout.strip()).task == task


def test_unreadable_run_is_logged_not_silently_hidden(manager, repo, caplog):
    good, bad = manager.create_run(repo), manager.create_run(repo)
    (manager.runs_dir / bad.run_id / "run.json").write_text("{}", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert [r.run_id for r in manager.list_runs()] == [good.run_id]
    assert bad.run_id in caplog.text


def test_record_can_be_read_while_it_is_being_replaced(manager, repo, monkeypatch):
    run_id = manager.create_run(repo).run_id
    real, denied = Path.read_text, []

    def read_text(self, *args, **kwargs):  # what Windows does to a reader during the replacement
        if self.name == "run.json" and len(denied) < 2:
            denied.append(self)
            raise PermissionError(13, "Permission denied")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    assert manager.get(run_id).run_id == run_id
    denied.clear()
    assert [r.run_id for r in manager.list_runs()] == [run_id]


@pytest.mark.parametrize("run_id", ["..", ".", "", "..\\..\\outside", "../outside", "D:\\outside", "_watch"])
def test_run_ids_cannot_leave_the_runs_directory(manager, run_id):
    for read in (manager.get, manager.events, manager.report_markdown):
        with pytest.raises(RunNotFound):
            read(run_id)


# -- streaming -------------------------------------------------------------------------------------------


def test_slow_subscriber_still_gets_the_last_events(manager, repo, monkeypatch):
    subscribed = threading.Event()

    def gated(messages, tool_specs):
        subscribed.wait(30)
        return fix_policy(messages, tool_specs)

    use_policy(monkeypatch, gated)
    run_id = manager.create_run(repo, auto_approve=True).run_id
    manager.start(run_id, background=True)
    stream = manager.subscribe(run_id)
    received = [next(stream)]
    subscribed.set()
    assert manager.wait(run_id).status == RunStatus.COMPLETED
    received += [event for event in stream if event is not None]
    assert [e.seq for e in received] == [e.seq for e in manager.events(run_id)]

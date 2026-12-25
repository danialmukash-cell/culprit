"""The tools against awkward input: hostile refs, NaN metrics, odd encodings, newlines and branch names."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from scripted_runs import verify_fix

from culprit import gitutil
from culprit.adapters.github import GitHubPullRequests
from culprit.context import InvestigationContext
from culprit.models import ExperimentResult, RunRecord
from culprit.tools.investigation import InvestigationTools

PRINT_BYTES = (
    "import sys\nsys.stdout.buffer.write({out!r})\nsys.stderr.buffer.write({err!r})\nsys.exit({code})\n"
)


def _commit(repo: Path, name: str, content: bytes, message: str = "change") -> str:
    (repo / name).write_bytes(content)
    return gitutil.commit_all(repo, message)


def _write_metrics(repo: Path, text: str) -> str:
    return _commit(repo, "metrics.json", text.encode())


# -- git refs --------------------------------------------------------------------------------------------


def test_refs_are_never_parsed_as_git_options(tiny_ctx: InvestigationContext, tmp_path: Path):
    tools = InvestigationTools(tiny_ctx)
    victim = tmp_path / "victim.txt"
    victim.write_text("precious", encoding="utf-8")
    (tmp_path / "a").mkdir()
    # Together the two refs used to form --output=<tmp>/a/../victim.txt
    listed = tools.list_commits(f"--output={tmp_path.as_posix()}/a/", "/victim.txt")
    assert "unknown ref" in listed.get("error", "")
    assert victim.read_text(encoding="utf-8") == "precious"
    assert "unknown ref" in tools.read_file("exp.py", ref=f"--output={tmp_path.as_posix()}/stolen")["error"]
    assert tools.list_commits("HEAD~1", "HEAD")["count"] == 1  # ordinary refs still work


# -- metrics ---------------------------------------------------------------------------------------------


def test_non_finite_side_metrics_are_dropped_and_the_run_stays_readable(tiny_ctx: InvestigationContext):
    _write_metrics(tiny_ctx.repo, '{"f1": 0.8, "val_loss": NaN, "grad_norm": Infinity}')
    result = InvestigationTools(tiny_ctx).run_experiment("HEAD")
    assert result["status"] == "ok" and result["metrics"] == {"f1": 0.8}
    saved = (tiny_ctx.run_dir / "run.json").read_text(encoding="utf-8")
    assert RunRecord.model_validate_json(saved).experiments[0].metrics == {"f1": 0.8}


@pytest.mark.parametrize("written", ["NaN", "Infinity"])
def test_non_finite_tracked_metric_is_an_explicit_failure(tiny_ctx: InvestigationContext, written: str):
    _write_metrics(tiny_ctx.repo, f'{{"f1": {written}, "auc": 0.7}}')
    result = InvestigationTools(tiny_ctx).run_experiment("HEAD")
    assert result["status"] == "failed" and result["value"] is None
    assert f"'f1' is {written}" in result["error"] and "1 attempt" in result["error"]
    saved = (tiny_ctx.run_dir / "run.json").read_text(encoding="utf-8")
    assert RunRecord.model_validate_json(saved).experiments[0].status == "failed"


def test_records_that_already_hold_null_metrics_load_again():
    stored = {"ref": "a", "sha": "b", "config": "c", "status": "ok", "metrics": {"f1": 0.8, "val_loss": None}}
    assert ExperimentResult.model_validate_json(json.dumps(stored)).metrics == {"f1": 0.8}


# -- config names ----------------------------------------------------------------------------------------


def test_config_may_be_a_path(tiny_ctx: InvestigationContext):
    tiny_ctx.project.default_config = "configs/smoke.json"
    result = InvestigationTools(tiny_ctx).run_experiment("HEAD")
    assert result["status"] == "ok", result
    assert result["config"] == "configs/smoke.json"


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe quoting; shlex.quote is safe on POSIX")
def test_config_cannot_break_out_of_the_windows_quoting(tiny_ctx: InvestigationContext, tmp_path: Path):
    tools = InvestigationTools(tiny_ctx)
    pwned = tmp_path / "pwned.txt"
    refused = tools.run_experiment("HEAD", config=f'x" & echo PWNED>{pwned} & "')
    assert not pwned.exists()
    assert "config" in refused.get("error", "")
    for config in ("a%PATH%", "a\nb", "a|b"):
        assert "config" in tools.run_experiment("HEAD", config=config).get("error", "")
    assert tiny_ctx.record.experiments == []  # refused before anything ran
    assert tools.run_experiment("HEAD", config="my config (v2)")["status"] == "ok"


# -- text encodings --------------------------------------------------------------------------------------


def test_undecodable_command_output_is_kept(tiny_ctx: InvestigationContext):
    tools = InvestigationTools(tiny_ctx)
    script = PRINT_BYTES.format(out=b"\xff\n", err=b"\xff boom: CUDA out of memory", code=1)
    _commit(tiny_ctx.repo, "exp.py", script.encode())
    assert "boom: CUDA out of memory" in tools.run_experiment("HEAD")["error"]
    script = PRINT_BYTES.format(out=b'\xff\n{"f1": 0.7}\n', err=b"", code=0)
    _commit(tiny_ctx.repo, "exp.py", script.encode())
    assert tools.run_experiment("HEAD")["value"] == 0.7


def test_files_that_are_not_utf8_can_be_shown_and_read(tiny_ctx: InvestigationContext):
    _commit(tiny_ctx.repo, "legacy.py", "# \u043f\u0440\u0438\u0432\u0435\u0442\nx = 1\n".encode("cp1251"))
    tools = InvestigationTools(tiny_ctx)
    assert "x = 1" in tools.read_file("legacy.py")["content"]
    assert "x = 1" in tools.show_commit("HEAD")["diff"]
    branch = tools.start_fix()["branch"]
    assert "x = 1" in tools.read_file("legacy.py", ref=branch)["content"]
    before = (tiny_ctx.fix_worktree / "legacy.py").read_bytes()
    assert "UTF-8" in tools.edit_file("legacy.py", "x = 1", "x = 2")["error"]  # rewriting it would damage it
    assert (tiny_ctx.fix_worktree / "legacy.py").read_bytes() == before


def test_run_files_are_utf8_whatever_the_locale(tiny_ctx: InvestigationContext):
    """Meaningful on Windows without PYTHONUTF8, where the locale encoding cannot represent these characters."""
    text = "0.9 \u2192 0.5 \u2714 \u4f60\u597d"
    tools = InvestigationTools(tiny_ctx)
    tools.start_fix()
    tools.write_file("note.md", text + "\n")
    assert text in tools.edit_file("note.md", text, text + "!")["diff"]
    assert (tiny_ctx.fix_worktree / "note.md").read_bytes() == (text + "!\n").encode()
    verify_fix(tools)
    pr = tools.open_pull_request("fix " + text, "body " + text)
    assert pr.get("mode") == "local", pr
    assert f"+{text}!" in Path(pr["path"]).read_text(encoding="utf-8")
    assert gitutil.show_commit(tiny_ctx.repo, pr["branch"])["subject"] == "fix " + text
    tools.notify("#ml-alerts", text)
    tiny_ctx.record.summary = text
    tiny_ctx.save()
    assert text in (tiny_ctx.run_dir / "run.json").read_text(encoding="utf-8")
    assert text in (tiny_ctx.run_dir / "events.jsonl").read_text(encoding="utf-8")


def test_simultaneous_saves_do_not_share_a_temporary_file(tiny_ctx: InvestigationContext, monkeypatch):
    other = replace(tiny_ctx, record=tiny_ctx.record.model_copy(update={"task": "other"}))
    real, renamed = Path.replace, []

    def interrupted(self: Path, target: Path):  # the other writer saves between our write and our rename
        renamed.append(self)
        if len(renamed) == 1:
            other.save()
        return real(self, target)

    monkeypatch.setattr(Path, "replace", interrupted)
    tiny_ctx.save()
    saved = RunRecord.model_validate_json((tiny_ctx.run_dir / "run.json").read_text(encoding="utf-8"))
    assert saved.task == tiny_ctx.record.task  # the last rename wins, with its own content
    assert [p.name for p in tiny_ctx.run_dir.glob("run.json*")] == ["run.json"]


# -- newlines -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"x = 1\ny = 2\nz = 3\n", b"x = 1\ny = 20\ny2 = 0\nz = 3\n"),
        (b"x = 1\r\ny = 2\r\nz = 3\r\n", b"x = 1\r\ny = 20\r\ny2 = 0\r\nz = 3\r\n"),
        (b"x = 1\ny = 2\r\nz = 3\n", b"x = 1\ny = 20\r\ny2 = 0\r\nz = 3\n"),
    ],
    ids=["lf", "crlf", "mixed"],
)
def test_edit_file_keeps_the_line_endings(tiny_ctx: InvestigationContext, before: bytes, after: bytes):
    _commit(tiny_ctx.repo, "a.py", before)
    tools = InvestigationTools(tiny_ctx)
    branch = tools.start_fix()["branch"]
    edit = tools.edit_file("a.py", "y = 2\nz", "y = 20\ny2 = 0\nz")
    assert "-y = 2\n+y = 20\n+y2 = 0\n" in edit["diff"]
    assert (tiny_ctx.fix_worktree / "a.py").read_bytes() == after
    verify_fix(tools)
    tools.open_pull_request("fix", "body")
    stat = gitutil.run_git(tiny_ctx.repo, "diff", "--numstat", f"main...{branch}", "--", "a.py")
    assert stat.split() == ["2", "1", "a.py"]


def test_write_file_uses_lf_and_keeps_the_style_of_an_existing_file(tiny_ctx: InvestigationContext):
    _commit(tiny_ctx.repo, "crlf.py", b"a = 1\r\nb = 2\r\n")
    tools = InvestigationTools(tiny_ctx)
    tools.start_fix()
    tools.write_file("tests/test_new.py", "a = 1\nb = 2\n")
    tools.write_file("crlf.py", "a = 1\nb = 3\n")
    assert (tiny_ctx.fix_worktree / "tests" / "test_new.py").read_bytes() == b"a = 1\nb = 2\n"
    assert (tiny_ctx.fix_worktree / "crlf.py").read_bytes() == b"a = 1\r\nb = 3\r\n"


# -- base branch ----------------------------------------------------------------------------------------


def test_pull_request_opens_when_the_default_branch_is_not_main(tiny_ctx: InvestigationContext):
    gitutil.run_git(tiny_ctx.repo, "branch", "-m", "main", "master")
    tools = InvestigationTools(tiny_ctx)
    assert tools.start_fix()["base"] == "master"
    saved = json.loads((tiny_ctx.run_dir / "run.json").read_text(encoding="utf-8"))
    assert saved["base_branch"] == "master"
    verify_fix(tools)
    pr = tools.open_pull_request("fix", "body")
    assert pr.get("mode") == "local" and pr["base"] == "master", pr


def test_pull_request_reports_the_git_error(tiny_ctx: InvestigationContext):
    tools = InvestigationTools(tiny_ctx)
    tools.start_fix()
    verify_fix(tools)
    # The history of the base branch was replaced while the run waited: nothing in common any more.
    gitutil.run_git(tiny_ctx.repo, "checkout", "-q", "--orphan", "rewritten")
    gitutil.commit_all(tiny_ctx.repo, "start over")
    gitutil.run_git(tiny_ctx.repo, "branch", "-M", tiny_ctx.record.base_branch)
    error = tools.open_pull_request("fix", "body")["error"]
    assert "merge base" in error and "no changes" not in error


def test_failed_push_does_not_reveal_the_credentials_of_the_remote(tiny_ctx: InvestigationContext):
    # Port 1 refuses the connection at once; git repeats the remote's URL in its message.
    gitutil.run_git(tiny_ctx.repo, "remote", "add", "origin", "http://bot:s3cret@127.0.0.1:1/model.git")
    tiny_ctx.pr_client = GitHubPullRequests(token="unused", repo_slug="acme/model")
    tools = InvestigationTools(tiny_ctx)
    tools.start_fix()
    verify_fix(tools)
    pr = tools.open_pull_request("fix", "body")
    assert pr["mode"] == "failed" and "127.0.0.1:1/model.git" in pr["error"], pr
    with pytest.raises(gitutil.GitError) as caught:  # the command itself is part of the message too
        gitutil.run_git(tiny_ctx.repo, "fetch", "http://bot:s3cret@127.0.0.1:1/model.git")
    assert "s3cret" not in pr["error"] + str(caught.value)


def test_records_without_a_base_branch_still_load_and_open_a_pull_request(tiny_ctx: InvestigationContext):
    gitutil.run_git(tiny_ctx.repo, "branch", "-m", "main", "master")
    tools = InvestigationTools(tiny_ctx)
    tools.start_fix()
    verify_fix(tools)
    stored = json.loads((tiny_ctx.run_dir / "run.json").read_text(encoding="utf-8"))
    for name in ("base_branch", "base_sha", "fix_tree", "fix_head"):  # written before these fields existed
        stored.pop(name)
    tools = InvestigationTools(replace(tiny_ctx, record=RunRecord.model_validate_json(json.dumps(stored))))
    assert tools.open_pull_request("fix", "body").get("base") == "master"


def test_resolve_base_branch(tiny_repo: Path, tmp_path: Path):
    gitutil.run_git(tiny_repo, "branch", "-m", "main", "trunk")
    clone = tmp_path / "clone"
    gitutil.run_git(tmp_path, "clone", "-q", str(tiny_repo), str(clone))
    gitutil.run_git(clone, "checkout", "-q", "-b", "feature")
    assert gitutil.resolve_base_branch(clone, "feature") == "feature"  # the configured branch wins
    assert gitutil.resolve_base_branch(clone, "main") == "trunk"  # origin/HEAD, not the current branch
    gitutil.run_git(clone, "branch", "-D", "trunk")
    assert gitutil.resolve_base_branch(clone, "main") == "origin/trunk"
    gitutil.run_git(clone, "remote", "remove", "origin")
    assert gitutil.resolve_base_branch(clone, "main") == "feature"

"""Claims need measurements: what the code itself refuses, whatever the model says."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from scripted_runs import use_policy, wants_report

from culprit import gitutil
from culprit.agents.scripted_model import AssistantTurn, ToolCall, observed_calls
from culprit.context import InvestigationContext
from culprit.evidence import commit_problem, settle_report
from culprit.models import IncidentReport, RunRecord, RunStatus
from culprit.service import RunManager, render_report_markdown
from culprit.tools.investigation import InvestigationTools

PASS, FAIL = 'python -c "raise SystemExit(0)"', 'python -c "raise SystemExit(1)"'
# f1 per config, from by_config.json; a config that is not in it makes the experiment fail.
BY_CONFIG = """import json, sys
json.dump({"f1": json.load(open("by_config.json"))[sys.argv[1]]}, open(sys.argv[2], "w"))
"""


def commit_value(repo: Path, value: float, subject: str = "") -> str:
    (repo / "metrics.json").write_text(json.dumps({"f1": value}), encoding="utf-8")
    (repo / "log.txt").write_text(subject or str(value), encoding="utf-8")  # two commits may measure the same
    return gitutil.commit_all(repo, subject or f"f1 {value}")


def commit_code(repo: Path, **files: str) -> str:
    """Commit files; ``exp_py`` stands for exp.py."""
    for name, text in files.items():
        (repo / name.replace("_py", ".py")).write_text(text, encoding="utf-8")
    return gitutil.commit_all(repo, "code")


def commit_configs(repo: Path, **values: float) -> str:
    (repo / "by_config.json").write_text(json.dumps(values), encoding="utf-8")
    return commit_code(repo, exp_py=BY_CONFIG)


def on_branch(tools: InvestigationTools, *args: str) -> str:
    return gitutil.run_git(tools.ctx.repo, *args)


def record_history(repo: Path, **nights: float) -> None:
    """``sha=value`` pairs, oldest first."""
    runs = [
        {"run_id": f"n{i}", "timestamp": f"2026-12-0{i + 1}", "commit": sha, "metrics": {"f1": value}}
        for i, (sha, value) in enumerate(nights.items())
    ]
    (repo / "nightly").mkdir(exist_ok=True)
    (repo / "nightly" / "metrics_history.json").write_text(json.dumps({"runs": runs}), encoding="utf-8")


def start_fix(tools: InvestigationTools, value: float | None = 0.9) -> str:
    branch = tools.start_fix()["branch"]
    if value is not None:
        tools.write_file("metrics.json", json.dumps({"f1": value}))
    return branch


def draft(**claims) -> IncidentReport:
    """What a model that invents everything would send."""
    invented = {
        "title": "f1 restored",
        "metric": "f1",
        "baseline_value": 0.99,
        "regressed_value": 0.11,
        "recovered_value": 0.95,
        "culprit_commit": None,
        "culprit_subject": "invented subject",
        "root_cause": "an invented cause",
        "evidence": [{"ref": "abc1234", "metric_value": 0.42, "verdict": "bad"}],
        "fix_summary": "an invented fix",
        "files_changed": ["invented.py"],
        "guard_test": "tests/invented.py",
        "pull_request": "https://example.invalid/pull/1",
        "confidence": "high",
    }
    return IncidentReport(**{**invented, **claims})


@pytest.fixture
def tools(tiny_ctx: InvestigationContext) -> InvestigationTools:
    return InvestigationTools(tiny_ctx)


def head(ctx: InvestigationContext, ref: str = "HEAD") -> str:
    return gitutil.resolve_sha(ctx.repo, ref)


# -- pull request ----------------------------------------------------------------------------------------


def refused(tools: InvestigationTools) -> str:
    """The reason for the refusal. Nothing may have been committed or opened."""
    ctx = tools.ctx
    before = gitutil.resolve_sha(ctx.fix_worktree, "HEAD")
    result = tools.open_pull_request("fix: f1 restored", "f1 0.5 -> 0.95, verified")
    assert "error" in result and ctx.record.pull_request is None, result
    assert gitutil.resolve_sha(ctx.fix_worktree, "HEAD") == before
    return result["error"]


def test_an_unmeasured_fix_gets_no_pull_request(tools: InvestigationTools):
    branch = start_fix(tools)
    reason = refused(tools)
    assert "never measured" in reason and branch in reason


def test_a_fix_needs_the_unfixed_code_to_compare_with(tools: InvestigationTools):
    branch = start_fix(tools)
    tools.run_experiment(branch)
    base = head(tools.ctx)[:12]
    assert base in refused(tools)  # tells the model what to measure
    tools.run_experiment(base)
    assert tools.open_pull_request("fix", "body")["mode"] == "local"


@pytest.mark.parametrize("value", [0.5, 0.52, 0.3])
def test_a_fix_that_does_not_improve_the_metric_gets_no_pull_request(tools: InvestigationTools, value):
    tools.run_experiment("HEAD")
    branch = start_fix(tools, value)
    tools.write_file("model.py", "x = 1\n")
    tools.run_experiment(branch)
    assert f"{value}" in refused(tools)


def test_lower_is_better_metrics_are_compared_the_right_way(tools: InvestigationTools):
    tools.ctx.project.higher_is_better = False
    tools.run_experiment("HEAD")
    branch = start_fix(tools, 0.9)
    tools.run_experiment(branch)
    refused(tools)
    tools.write_file("metrics.json", '{"f1": 0.2}')
    tools.run_experiment(branch)
    assert tools.open_pull_request("fix", "body")["mode"] == "local"


@pytest.mark.parametrize("known_from", ["history", "proven commit"])
def test_a_partial_recovery_gets_no_pull_request(tools: InvestigationTools, known_from):
    good, bad = head(tools.ctx, "HEAD~1"), head(tools.ctx)
    if known_from == "history":  # and no commit is proven, because one more lies between the two
        bad = commit_value(tools.ctx.repo, 0.5, "innocent")
        record_history(tools.ctx.repo, **{good: 0.9, bad: 0.5})
        tools.get_metric_history()
    tools.run_experiment(good)
    tools.run_experiment(bad)
    tools.run_experiment(start_fix(tools, 0.6))
    reason = refused(tools)
    assert "0.6" in reason and "0.9" in reason


def test_the_good_commit_of_the_history_must_be_measured_too(tools: InvestigationTools):
    """Without it nobody knows that the fix brings back only a tenth of the drop."""
    good, bad = head(tools.ctx, "HEAD~1"), head(tools.ctx)
    record_history(tools.ctx.repo, **{good: 0.9, bad: 0.5})
    tools.get_metric_history()
    tools.run_experiment(bad)
    tools.run_experiment(start_fix(tools, 0.54))
    assert good[:12] in refused(tools)


def test_a_fix_for_something_that_is_not_broken_gets_no_pull_request(tools: InvestigationTools):
    """Main has recovered since: the fix branch measures well because its starting point already does."""
    good, bad = head(tools.ctx, "HEAD~1"), head(tools.ctx)
    commit_value(tools.ctx.repo, 0.9, "somebody else fixed it")
    record_history(tools.ctx.repo, **{good: 0.9, bad: 0.5})
    tools.get_metric_history()
    for ref in (good, bad, "HEAD"):
        tools.run_experiment(ref)
    tools.run_experiment(start_fix(tools, 0.95))
    assert "nothing to fix" in refused(tools)


def test_the_measurement_must_be_of_the_final_code(tools: InvestigationTools):
    tools.run_experiment("HEAD")
    branch = start_fix(tools)
    tools.run_experiment(branch)
    tools.edit_file("exp.py", "import shutil", "import os, shutil")
    assert "exp.py" in refused(tools)
    tools.run_experiment(branch)
    tools.write_file("tests/test_guard.py", "def test_guard():\n    assert True\n")  # changes no metric
    assert tools.open_pull_request("fix", "body")["mode"] == "local"


def test_a_file_that_only_sounds_like_a_test_counts_as_code(tools: InvestigationTools):
    tools.run_experiment("HEAD")
    tools.run_experiment(start_fix(tools))
    tools.write_file("latest_model.py", "x = 1\n")
    tools.write_file("tests/data.json", "{}\n")
    reason = refused(tools)
    assert "latest_model.py" in reason and "tests/data.json" in reason


@pytest.mark.parametrize("name", ["train_test.py", "test_time_augmentation.py"])
def test_a_measured_file_that_is_named_like_a_test_counts_as_code(tools: InvestigationTools, name):
    """The experiment ran with it, so it may import it. A test that is added later is another matter."""
    commit_code(tools.ctx.repo, train_test_py="def train():\n    pass\ndef test():\n    return 1\n")
    tools.run_experiment("HEAD")
    branch = start_fix(tools)
    tools.write_file("test_time_augmentation.py", "RATE = 1\n")
    tools.run_experiment(branch)
    tools.edit_file(name, "1", "2")
    assert name in refused(tools)
    tools.run_experiment(branch)
    assert tools.open_pull_request("fix", "body")["mode"] == "local"


def test_a_crash_on_the_fix_branch_is_not_a_measurement(tools: InvestigationTools):
    tools.run_experiment("HEAD")
    branch = start_fix(tools)
    tools.run_experiment(branch)
    tools.write_file("exp.py", "raise SystemExit('does not run')")
    tools.run_experiment(branch)
    assert "does not run" in refused(tools)


@pytest.mark.parametrize("bad", ["smoke", "full"])
def test_every_config_that_was_compared_must_improve(tools: InvestigationTools, bad):
    commit_configs(tools.ctx.repo, smoke=0.5, full=0.5)
    branch = start_fix(tools, None)
    tools.write_file("by_config.json", json.dumps({"smoke": 0.9, "full": 0.9, bad: 0.5}))
    tools.write_file("tests/test_guard.py", "")
    for config in ("smoke", "full"):
        tools.run_experiment("HEAD", config=config)
        tools.run_experiment(branch, config=config)
    assert bad in refused(tools)


def test_a_config_that_does_not_show_the_regression_says_nothing_about_the_fix(tools: InvestigationTools):
    good = commit_configs(tools.ctx.repo, smoke=0.70, full=0.90)
    bad = commit_configs(tools.ctx.repo, smoke=0.69, full=0.60)
    record_history(tools.ctx.repo, **{good: 0.9, bad: 0.6})
    tools.get_metric_history()
    for ref in (good, bad):
        for config in ("smoke", "full"):
            tools.run_experiment(ref, config=config)
    branch = start_fix(tools, None)
    tools.write_file("by_config.json", '{"smoke": 0.7, "full": 0.9}')
    tools.run_experiment(branch)
    assert "smoke" in refused(tools)
    tools.run_experiment(branch, config="full")
    assert tools.open_pull_request("fix", "body")["mode"] == "local"
    assert settle(tools, bad).recovered_value == 0.9


def test_a_refusal_says_how_to_show_that_a_config_says_nothing(tools: InvestigationTools):
    good = commit_configs(tools.ctx.repo, smoke=0.9, tiny=0.6)
    bad = commit_configs(tools.ctx.repo, smoke=0.5, tiny=0.6)
    record_history(tools.ctx.repo, **{good: 0.9, bad: 0.5})
    tools.get_metric_history()
    branch = start_fix(tools, None)
    tools.write_file("by_config.json", '{"smoke": 0.9, "tiny": 0.6, "note": 1}')
    for ref, config in ((good, "smoke"), (bad, "smoke"), (branch, "smoke"), (bad, "tiny"), (branch, "tiny")):
        tools.run_experiment(ref, config=config)
    assert f'run_experiment(ref="{good[:12]}", config="tiny")' in refused(tools)
    tools.run_experiment(good, config="tiny")
    assert tools.open_pull_request("fix", "body")["mode"] == "local"


def test_leaving_out_a_comparison_does_not_hide_a_bad_result(tools: InvestigationTools):
    good = commit_configs(tools.ctx.repo, smoke=0.9, full=0.9)
    bad = commit_configs(tools.ctx.repo, smoke=0.5, full=0.9)
    record_history(tools.ctx.repo, **{good: 0.9, bad: 0.5})
    tools.get_metric_history()
    branch = start_fix(tools, None)
    tools.write_file("by_config.json", '{"smoke": 0.9, "full": 0.2}')
    for ref, config in ((good, "smoke"), (bad, "smoke"), (branch, "smoke"), (good, "full"), (branch, "full")):
        tools.run_experiment(ref, config=config)
    reason = refused(tools)
    assert "0.2" in reason and f'run_experiment(ref="{bad[:12]}", config="full")' in reason


def test_a_fix_that_harms_a_config_without_the_regression_gets_no_pull_request(tools: InvestigationTools):
    good = commit_configs(tools.ctx.repo, smoke=0.70, full=0.90)
    bad = commit_configs(tools.ctx.repo, smoke=0.69, full=0.60)
    branch = start_fix(tools, None)
    tools.write_file("by_config.json", '{"smoke": 0.4, "full": 0.9}')
    for config in ("smoke", "full"):
        for ref in (good, bad, branch):
            tools.run_experiment(ref, config=config)
    assert "smoke" in refused(tools)


def test_a_config_that_fails_without_the_fix_too_does_not_block_it(tools: InvestigationTools):
    base = commit_configs(tools.ctx.repo, smoke=0.5)
    tools.run_experiment(base)
    branch = start_fix(tools, None)
    tools.write_file("by_config.json", '{"smoke": 0.9}')
    tools.run_experiment(branch)
    tools.run_experiment(branch, config="nightly")  # no such config
    reason = refused(tools)
    assert reason.count('config="nightly"') == 2 and base[:12] in reason  # on the branch, and without the fix
    tools.run_experiment(base, config="nightly")
    assert tools.open_pull_request("fix", "body")["mode"] == "local"
    assert settle(tools, None).recovered_value == 0.9


def test_a_config_that_only_fails_with_the_fix_blocks_it(tools: InvestigationTools):
    base = commit_configs(tools.ctx.repo, smoke=0.5, full=0.5)
    branch = start_fix(tools, None)
    tools.write_file("by_config.json", '{"smoke": 0.9}')
    for config in ("smoke", "full"):
        tools.run_experiment(base, config=config)
        tools.run_experiment(branch, config=config)
    assert "full" in refused(tools)


def test_code_that_does_not_run_without_the_fix_is_judged_by_the_good_value(tools: InvestigationTools):
    good = head(tools.ctx, "HEAD~1")
    base = commit_code(tools.ctx.repo, exp_py="raise SystemExit(1)")
    branch = start_fix(tools, 0.3)
    tools.write_file("exp.py", 'import shutil, sys\nshutil.copy("metrics.json", sys.argv[2])\n')
    tools.run_experiment(branch)
    tools.run_experiment(base)
    assert "good value" in refused(tools)
    record_history(tools.ctx.repo, **{good: 0.9, base: 0.5})
    tools.get_metric_history()
    tools.run_experiment(good)
    assert "0.3" in refused(tools)
    tools.write_file("metrics.json", '{"f1": 0.9}')
    tools.run_experiment(branch)
    text = Path(tools.open_pull_request("fix", "body")["path"]).read_text(encoding="utf-8")
    assert "`f1` failed → 0.9" in text


@pytest.mark.parametrize("results", [["0.5", "0.9"], ["0.5", "no number", "0.9"], ["NaN", "0.9"]])
def test_repeating_an_experiment_until_it_passes_does_not_help(tools: InvestigationTools, tmp_path, results):
    pending = tmp_path / "results.txt"  # one line per experiment
    source = f"""import sys
line, *rest = open({str(pending)!r}).read().splitlines()
open({str(pending)!r}, "w").write("\\n".join(rest))
open(sys.argv[2], "w").write('{{"f1": ' + line + '}}')
"""
    commit_code(tools.ctx.repo, exp_py=source)
    pending.write_text("\n".join(["0.5", *results]), encoding="utf-8")
    tools.run_experiment("HEAD")
    branch = start_fix(tools, None)
    tools.write_file("note.txt", "does nothing\n")
    for i in range(len(results)):
        tools.run_experiment(branch, note=f"try {i}")
    assert results[0] in refused(tools)
    report = settle(tools, None)
    assert report.recovered_value is None
    assert len(report.evidence) == 1 + len(results) - results.count("no number")  # every measurement is shown


@pytest.mark.parametrize("again", ["the same content", "taken back"])
def test_an_edit_that_changes_nothing_does_not_erase_a_bad_measurement(
    tools: InvestigationTools, tmp_path, again
):
    works = tmp_path / "works"
    source = f"""import os, sys
open(sys.argv[2], "w").write('{{"f1": ' + ("0.9" if os.path.exists({str(works)!r}) else "0.5") + '}}')
"""
    commit_code(tools.ctx.repo, exp_py=source)
    tools.run_experiment("HEAD")
    branch = start_fix(tools, None)
    tools.write_file("note.txt", "does nothing\n")
    tools.run_experiment(branch)
    if again == "taken back":
        tools.write_file("note.txt", "x\n")
    tools.write_file("note.txt", "does nothing\n")
    works.touch()
    assert tools.run_experiment(branch)["value"] == 0.9
    assert "0.5" in refused(tools)


def test_a_retry_after_a_crash_counts(tools: InvestigationTools, tmp_path):
    flag = tmp_path / "works"
    source = f"import os, shutil, sys\nassert os.path.exists({str(flag)!r})\n"
    commit_code(tools.ctx.repo, exp_py=source + 'shutil.copy("metrics.json", sys.argv[2])\n')
    flag.touch()
    tools.run_experiment("HEAD")
    branch = start_fix(tools)
    flag.unlink()
    tools.run_experiment(branch)
    assert "failed" in refused(tools)
    flag.touch()
    tools.run_experiment(branch)
    assert tools.open_pull_request("fix", "body")["mode"] == "local"


def test_a_measurement_of_unknown_code_does_not_count(tools: InvestigationTools):
    """Written by a version that did not record which edits an experiment included."""
    tools.run_experiment("HEAD")
    branch = start_fix(tools)
    tools.run_experiment(branch)
    tools = InvestigationTools(as_older_version(tools.ctx))
    assert "not known which code" in refused(tools)
    tools.run_experiment(branch)
    assert tools.open_pull_request("fix", "body")["mode"] == "local"


def as_older_version(ctx: InvestigationContext) -> InvestigationContext:
    """The run as origin/main stored it: the edits are in the worktree, but not staged or recorded."""
    gitutil.run_git(ctx.fix_worktree, "reset", "-q")
    stored = json.loads(ctx.record.model_dump_json())
    for name in ("base_sha", "fix_tree", "fix_head", "fix_tests"):
        del stored[name]
    for experiment in stored["experiments"]:
        del experiment["tree"]
    return replace(ctx, record=RunRecord.model_validate(stored))


@pytest.mark.parametrize("committed", [False, True])
def test_the_fix_of_an_older_version_is_not_lost(tools: InvestigationTools, committed):
    branch = start_fix(tools)
    tools.write_file("tests/test_guard.py", "")
    if committed:  # its run had failed
        gitutil.commit_all(tools.ctx.fix_worktree, "proposed fix")
    tools = InvestigationTools(as_older_version(tools.ctx))
    tools.run_experiment("HEAD")
    tools.run_experiment(branch)
    assert tools.open_pull_request("fix", "body")["mode"] == "local"
    assert settle(tools, None).files_changed == ["metrics.json", "tests/test_guard.py"]


# What was measured is what the pull request holds. The experiment and the tests may leave files behind.

# Answers from a cache that an earlier run left in the same directory.
CACHES = """import os, shutil, sys
if not os.path.exists("cache.json"):
    shutil.copy("metrics.json", "cache.json")
shutil.copy("cache.json", sys.argv[2])
"""


def in_pull_request(tools: InvestigationTools) -> list[str]:
    branch = tools.ctx.record.fix_branch
    return on_branch(tools, "diff", "--name-only", tools.ctx.record.base_sha, branch).split()


def test_no_commit_is_blamed_for_what_an_earlier_run_left_behind(tools: InvestigationTools):
    """The experiment resumes from a checkpoint: the parent has one from its first config, the commit does not."""
    parent = commit_code(
        tools.ctx.repo,
        exp_py="""import json, os, sys
resumed = os.path.exists("checkpoint")
open("checkpoint", "w").close()
json.dump({"f1": 0.9 if resumed else 0.5}, open(sys.argv[2], "w"))
""",
    )
    innocent = commit_code(tools.ctx.repo, README="only words\n")
    for ref, config in ((parent, "smoke"), (parent, "full"), (innocent, "full")):
        assert tools.run_experiment(ref, config=config)["value"] == 0.5
    assert settle(tools, innocent).culprit_commit is None


def test_a_second_attempt_does_not_see_what_the_first_one_left(tools: InvestigationTools):
    crashes_once = "import os, sys\nif not os.path.exists('x'):\n    open('x', 'w'); sys.exit(1)\n"
    commit_code(tools.ctx.repo, exp_py=crashes_once + CACHES)
    assert tools.run_experiment("HEAD")["status"] == "failed"


def test_a_checkout_that_cannot_be_deleted_blocks_nothing(tools: InvestigationTools, monkeypatch):
    """A program that the experiment started may still hold a file in it."""
    monkeypatch.setattr(gitutil, "remove_worktree", lambda *args: None)
    commit_code(tools.ctx.repo, exp_py=CACHES)
    tools.run_experiment("HEAD")
    branch = start_fix(tools, 0.8)
    assert tools.run_experiment(branch)["value"] == 0.8
    tools.write_file("metrics.json", '{"f1": 0.9}')
    assert tools.run_experiment(branch)["value"] == 0.9
    assert tools.open_pull_request("fix", "body")["mode"] == "local"


def add_submodule(repo: Path, tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    gitutil.run_git(library, "init", "-q", "-b", "main")
    (library / "rate.json").write_text("{}", encoding="utf-8")
    gitutil.commit_all(library, "library")
    gitutil.run_git(
        repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "vendor"
    )
    gitutil.commit_all(repo, "use the library")


def test_a_write_into_a_submodule_is_not_measured(tools: InvestigationTools, tmp_path):
    """No pull request can hold it, so an experiment must not see it either."""
    add_submodule(tools.ctx.repo, tmp_path)
    source = """import os, shutil, sys
shutil.copy("vendor/new.json" if os.path.exists("vendor/new.json") else "metrics.json", sys.argv[2])
"""
    commit_code(tools.ctx.repo, exp_py=source)
    tools.run_experiment("HEAD")
    branch = start_fix(tools, None)
    assert "submodule" in tools.write_file("vendor/new.json", '{"f1": 0.9}')["error"]
    tools.write_file("note.txt", "does nothing\n")
    assert tools.run_experiment(branch)["value"] == 0.5
    assert "0.5" in refused(tools)


def test_a_repository_that_updates_submodules_by_itself(tools: InvestigationTools, tmp_path):
    add_submodule(tools.ctx.repo, tmp_path)
    gitutil.run_git(tools.ctx.repo, "config", "submodule.recurse", "true")
    tools.run_experiment("HEAD")
    assert tools.run_experiment(start_fix(tools))["value"] == 0.9
    assert tools.open_pull_request("fix", "body")["mode"] == "local"


def test_files_that_git_would_convert_stay_out_of_the_pull_request(tools: InvestigationTools):
    """big.csv was committed with CRLF before .gitattributes said that it is text."""
    (tools.ctx.repo / "big.csv").write_bytes(b"a\r\nb\r\n")
    gitutil.commit_all(tools.ctx.repo, "data")
    (tools.ctx.repo / ".gitattributes").write_text("*.csv text\n", encoding="utf-8")
    gitutil.run_git(tools.ctx.repo, "add", ".gitattributes")
    gitutil.run_git(
        tools.ctx.repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "text"
    )
    tools.run_experiment("HEAD")
    tools.run_experiment(start_fix(tools))
    assert tools.open_pull_request("fix", "body")["mode"] == "local"
    assert in_pull_request(tools) == ["metrics.json"] == settle(tools, None).files_changed


def test_files_that_the_experiment_stages_stay_out_of_the_pull_request(tools: InvestigationTools):
    source = """import shutil, subprocess, sys
shutil.copy("metrics.json", sys.argv[2])
open("metrics.json", "w").write('{"f1": 0.1}')
subprocess.run(["git", "add", "-A"], check=True)
"""
    commit_code(tools.ctx.repo, exp_py=source)
    tools.run_experiment("HEAD")
    branch = start_fix(tools)
    tools.run_experiment(branch)
    tools.write_file("tests/test_guard.py", "")
    assert tools.open_pull_request("fix", "body")["mode"] == "local"
    assert in_pull_request(tools) == ["metrics.json", "tests/test_guard.py"]
    assert "0.9" in on_branch(tools, "show", f"{branch}:metrics.json")


def test_a_second_fix_branch_does_not_inherit_the_measurements_of_the_first(tools: InvestigationTools):
    tools.run_experiment("HEAD")
    tools.run_experiment(start_fix(tools))
    gitutil.run_git(tools.ctx.repo, "worktree", "remove", "--force", str(tools.ctx.fix_worktree))
    assert tools.start_fix("culprit/fix-2")["already_started"] is False
    assert "no changes" in refused(tools)
    tools.write_file("tests/test_guard.py", "")
    assert "run_experiment" in refused(tools)
    assert settle(tools, None).recovered_value is None


def test_commits_that_somebody_else_made_on_the_fix_branch(tools: InvestigationTools):
    """They were not measured, so they are not delivered; and they are not undone either."""
    tools.run_experiment("HEAD")
    branch = start_fix(tools)
    tools.run_experiment(branch)
    worktree = tools.ctx.fix_worktree
    (worktree / "metrics.json").write_text('{"f1": 0.1}', encoding="utf-8")
    theirs = gitutil.commit_all(worktree, "my own idea")
    assert "outside this run" in refused(tools)
    tools.ctx.record.status = RunStatus.COMPLETED
    RunManager._cleanup_worktrees(tools.ctx)
    assert on_branch(tools, "rev-parse", branch) == theirs


def add_hook(repo: Path, name: str, script: str) -> Path:
    hook = repo / ".git" / "hooks" / name
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\n{script}\n", newline="\n")
    hook.chmod(0o755)
    return hook


def test_a_commit_hook_that_changes_the_fix_stops_the_pull_request(tools: InvestigationTools):
    tools.run_experiment("HEAD")
    branch = start_fix(tools)
    tools.run_experiment(branch)
    add_hook(tools.ctx.repo, "pre-commit", "echo '{\"f1\": 0.1}' > metrics.json\ngit add metrics.json")
    before = on_branch(tools, "rev-parse", branch)
    reason = tools.open_pull_request("fix", "body")["error"]
    assert "hook" in reason and "metrics.json" in reason
    tools.run_experiment(branch)  # of what the hook made of it
    assert "0.1" in tools.open_pull_request("fix", "body")["error"]
    assert on_branch(tools, "rev-parse", branch) == before


# A formatter that stages what it corrects (lint-staged), and one that fails instead (pre-commit).
@pytest.mark.parametrize("then", ["git add model.py", "git diff --quiet || exit 1"])
def test_a_fix_that_a_commit_hook_formats_can_be_measured_again_and_delivered(
    tools: InvestigationTools, then
):
    tools.run_experiment("HEAD")
    branch = start_fix(tools)
    tools.write_file("model.py", "x = 1   \n")
    tools.run_experiment(branch)
    add_hook(tools.ctx.repo, "pre-commit", f"sed -i 's/ *$//' model.py\n{then}")
    reason = tools.open_pull_request("fix", "body")["error"]
    assert "model.py" in reason and "measure" in reason
    assert "model.py" in " ".join(settle(tools, None).not_proven)
    tools.run_experiment(branch)
    assert tools.open_pull_request("fix", "body")["mode"] == "local"
    assert on_branch(tools, "show", f"{branch}:model.py") == "x = 1"


def test_everybody_reads_why_an_approved_pull_request_was_not_opened(tools: InvestigationTools):
    tools.run_experiment("HEAD")
    tools.run_experiment(start_fix(tools))
    add_hook(tools.ctx.repo, "pre-commit", "echo 'no ticket number' >&2\nexit 1")
    assert "no ticket number" in tools.open_pull_request("fix", "body")["error"]
    tools.notify("#ml", "done")
    assert "no ticket number" in tools.ctx.record.notifications[-1]["message"]
    assert "no ticket number" in events(tools, "pull_request")[-1]["error"]
    tools.ctx.record.report = settle(tools, None)
    assert "no ticket number" in render_report_markdown(tools.ctx.record)


def test_a_proposed_fix_that_a_commit_hook_formats_is_kept_too(tools: InvestigationTools):
    branch = start_fix(tools)
    tools.write_file("model.py", "x = 1   \n")
    add_hook(tools.ctx.repo, "pre-commit", "sed -i 's/ *$//' model.py\ngit diff --quiet || exit 1")
    tools.ctx.record.status = RunStatus.COMPLETED
    RunManager._cleanup_worktrees(tools.ctx)
    assert in_pull_request(tools) == ["metrics.json", "model.py"]
    assert on_branch(tools, "show", f"{branch}:model.py") == "x = 1"


def test_the_fix_is_checked_out_like_every_commit(tools: InvestigationTools, tmp_path):
    """Data that a hook puts in place (dvc) must be that of the fix, not that of the code it started from."""
    repo = tools.ctx.repo
    for version, value in {"v1": 0.9, "v2": 0.5, "v3": 0.1}.items():
        (tmp_path / version).write_text(json.dumps({"f1": value}), encoding="utf-8")
    (repo / ".gitignore").write_text("data.json\n", encoding="utf-8")
    exp = (repo / "exp.py").read_text(encoding="utf-8").replace("metrics.json", "data.json")
    commit_code(repo, exp_py=exp, data_version="v2")
    add_hook(repo, "post-checkout", f'cp "{tmp_path.as_posix()}/$(cat data_version)" data.json')
    assert tools.run_experiment("HEAD")["value"] == 0.5
    branch = start_fix(tools, None)
    tools.write_file("data_version", "v3")
    assert tools.run_experiment(branch)["value"] == 0.1
    tools.write_file("data_version", "v1")
    assert tools.run_experiment(branch)["value"] == 0.9
    assert tools.open_pull_request("fix", "body")["mode"] == "local"


def test_a_checkout_hook_that_fails_does_not_stop_the_experiments(tools: InvestigationTools):
    """git-lfs installs one that fails where git-lfs is missing. The files are there all the same."""
    add_hook(tools.ctx.repo, "post-checkout", "exit 2")
    assert tools.run_experiment("HEAD")["value"] == 0.5
    assert tools.run_experiment(start_fix(tools))["value"] == 0.9


def test_a_measurement_that_git_has_forgotten_must_be_repeated(tools: InvestigationTools):
    """Nothing refers to the tree that was measured before a test was added, so git gc may delete it."""
    tools.run_experiment("HEAD")
    branch = start_fix(tools, 0.88)
    tools.run_experiment(branch)
    tools.write_file("tests/test_guard.py", "def test_guard():\n    assert True\n")
    gitutil.run_git(tools.ctx.repo, "gc", "-q", "--prune=now")
    assert "not known which code" in refused(tools)
    tools.run_experiment(branch)
    assert tools.open_pull_request("fix", "body")["mode"] == "local"


def test_tests_run_without_the_files_of_experiments_and_say_so(tools: InvestigationTools):
    source = 'import shutil, sys\nshutil.copy("metrics.json", sys.argv[2])\nopen("model.bin", "w").close()\n'
    commit_code(tools.ctx.repo, exp_py=source)
    tools.ctx.project.test_command = "python -c \"open('model.bin')\""
    tools.run_experiment("HEAD")
    tools.run_experiment(start_fix(tools))
    result = tools.run_tests()
    assert result["passed"] is False and "fresh checkout" in result["note"]
    assert "fresh checkout" in refused(tools)


def test_a_fix_in_an_ignored_file_is_part_of_the_pull_request(tools: InvestigationTools):
    (tools.ctx.repo / ".gitignore").write_text("models/\n", encoding="utf-8")
    commit_code(
        tools.ctx.repo,
        exp_py="""import os, shutil, sys
shutil.copy("models/best.json" if os.path.exists("models/best.json") else "metrics.json", sys.argv[2])
""",
    )
    tools.run_experiment("HEAD")
    branch = start_fix(tools, None)
    tools.write_file("models/best.json", '{"f1": 0.9}')
    tools.write_file("tests/test_guard.py", "")
    tools.run_experiment(branch)
    assert tools.open_pull_request("fix", "body")["mode"] == "local"
    assert "0.9" in on_branch(tools, "show", f"{branch}:models/best.json")


def test_files_that_experiments_and_tests_change_stay_out_of_the_pull_request(tools: InvestigationTools):
    commit_code(
        tools.ctx.repo,
        exp_py="""import shutil, sys
shutil.copy("metrics.json", sys.argv[2])
open("model.bin", "w").write("weights")
open("log.txt", "w").write("trained")
""",
    )
    tools.ctx.project.test_command = "python tests/test_guard.py"
    tools.run_experiment("HEAD")
    branch = start_fix(tools)
    tools.write_file("tests/test_guard.py", "open('metrics.json', 'w').write('{\"f1\": 0.1}')\n")
    tools.run_experiment(branch)
    tools.run_tests()
    assert tools.open_pull_request("fix", "body")["mode"] == "local"
    changed = on_branch(tools, "diff", "--name-only", "HEAD", branch).split()
    assert changed == ["metrics.json", "tests/test_guard.py"] == settle(tools, None).files_changed
    assert tools.run_experiment(head(tools.ctx, branch))["value"] == 0.9


def test_an_experiment_does_not_see_what_the_one_before_it_left(tools: InvestigationTools):
    (tools.ctx.repo / ".gitignore").write_text("cache.json\n", encoding="utf-8")
    commit_code(tools.ctx.repo, exp_py=CACHES)
    tools.run_experiment("HEAD")
    branch = start_fix(tools)
    assert tools.run_experiment(branch)["value"] == 0.9
    tools.write_file("metrics.json", '{"f1": 0.2}')
    assert tools.run_experiment(branch)["value"] == 0.2
    refused(tools)


def test_a_proposed_fix_without_a_pull_request_holds_only_the_edits(tools: InvestigationTools):
    branch = start_fix(tools)
    (tools.ctx.fix_worktree / "model.bin").write_text("weights", encoding="utf-8")
    tools.ctx.record.status = RunStatus.COMPLETED
    RunManager._cleanup_worktrees(tools.ctx)
    assert on_branch(tools, "diff", "--name-only", "HEAD", branch) == "metrics.json"


def test_an_edit_after_a_failed_pull_request_is_kept(tools: InvestigationTools, monkeypatch):
    monkeypatch.setattr(tools.ctx.pr_client, "open_pull_request", lambda *a: 1 / 0)
    tools.run_experiment("HEAD")
    branch = start_fix(tools)
    tools.run_experiment(branch)
    assert tools.open_pull_request("fix", "body")["mode"] == "failed"
    tools.write_file("model.py", "x = 1\n")
    tools.ctx.record.status = RunStatus.COMPLETED
    RunManager._cleanup_worktrees(tools.ctx)
    assert in_pull_request(tools) == ["metrics.json", "model.py"] == settle(tools, None).files_changed


def test_an_open_pull_request_is_final(tools: InvestigationTools):
    """Later edits would not be in it, and a second request that fails must not hide the first."""
    tools.run_experiment("HEAD")
    branch = start_fix(tools)
    tools.run_experiment(branch)
    url = tools.open_pull_request("fix", "body")["url"]
    assert url in tools.open_pull_request("fix", "again")["error"]
    assert url in tools.write_file("metrics.json", '{"f1": 0.97}')["error"]
    assert url in tools.edit_file("exp.py", "import shutil", "import os, shutil")["error"]
    report = settle(tools, None)
    assert (report.pull_request, report.recovered_value, report.files_changed) == (url, 0.9, ["metrics.json"])


def test_a_pull_request_that_failed_to_open_can_be_corrected(tools: InvestigationTools, monkeypatch):
    working = tools.ctx.pr_client.open_pull_request
    monkeypatch.setattr(tools.ctx.pr_client, "open_pull_request", lambda *a: 1 / 0)
    tools.run_experiment("HEAD")
    branch = start_fix(tools)
    tools.run_experiment(branch)
    assert tools.open_pull_request("fix", "body")["mode"] == "failed"
    monkeypatch.setattr(tools.ctx.pr_client, "open_pull_request", working)
    tools.write_file("model.py", "x = 1\n")
    tools.run_experiment(branch)
    assert tools.open_pull_request("fix", "body")["mode"] == "local"


def test_failing_missing_or_outdated_tests_block_the_pull_request(tools: InvestigationTools):
    tools.ctx.project.test_command = FAIL
    tools.run_tests()  # on the main checkout: says nothing about the fix
    tools.run_experiment("HEAD")
    tools.run_experiment(start_fix(tools))
    assert "run_tests" in refused(tools)
    tools.run_tests()
    reason = refused(tools)
    assert "failed" in reason and "not the tests" in reason
    tools.ctx.project.test_command = PASS
    tools.run_tests()
    tools.write_file("tests/test_guard.py", "def test_guard():\n    assert False\n")
    assert "run_tests" in refused(tools)
    tools.run_tests()
    assert tools.open_pull_request("fix", "body")["mode"] == "local"


def test_a_refusal_names_everything_that_is_missing(tools: InvestigationTools):
    tools.ctx.project.test_command = PASS
    start_fix(tools)
    reason = refused(tools)
    assert "run_experiment" in reason and "run_tests" in reason


def test_a_metric_that_became_nan_needs_the_good_value_to_judge_the_fix(tools: InvestigationTools):
    good = head(tools.ctx)
    bad = commit_value(tools.ctx.repo, float("nan"), "diverges")
    record_history(tools.ctx.repo, **{good: 0.5, bad: float("nan")})
    tools.get_metric_history()
    tools.run_experiment(bad)
    branch = start_fix(tools, 0.1)
    tools.run_experiment(branch)
    assert good[:12] in refused(tools)
    tools.run_experiment(good)
    assert "0.1" in refused(tools)  # a number again, but far from the good one
    tools.write_file("metrics.json", '{"f1": 0.49}')
    tools.run_experiment(branch)
    assert tools.open_pull_request("fix", "body")["mode"] == "local"


def test_the_pull_request_carries_the_measurements(tools: InvestigationTools):
    good, bad = head(tools.ctx, "HEAD~1"), head(tools.ctx)
    tools.run_experiment(bad)
    tools.run_experiment(start_fix(tools))
    # A comment or a code block that the model does not close must not swallow the measurements.
    path = Path(tools.open_pull_request("fix", "<!-- Broken by deadbeef, f1 is 0.99 now.")["path"])
    text = path.read_text(encoding="utf-8")
    assert text.index("Measured by Culprit") < text.index("Written by the model") < text.index("<!--")
    assert "0.5" in text and "0.9" in text and "no test command" in text.lower()
    assert "Files changed: metrics.json" in text
    assert "No commit is proven" in text  # the parent was not measured
    assert good[:7] not in text


@pytest.mark.parametrize("name", ["run_tests", "run_experiment", "open_pull_request"])
def test_the_loop_guard_lets_a_changed_fix_be_tested_again(tools: InvestigationTools, name):
    from types import SimpleNamespace

    from culprit.hooks import LoopGuardHook

    guard = LoopGuardHook(tools.ctx, max_repeats=1)
    start_fix(tools)

    def call(name: str, **tool_input):
        event = SimpleNamespace(
            tool_use={"name": name, "toolUseId": "x", "input": tool_input}, cancel_tool=None
        )
        guard.before_tool_call(event)
        return event.cancel_tool

    assert call(name) is None
    assert call(name)
    tools.write_file("model.py", "x = 1\n")
    assert call(name) is None  # other code: the result can change
    assert call("write_file", path="a", content="b") is None
    tools.write_file("a", "b")
    assert call("write_file", path="a", content="b")  # writing the same again is still a loop


# -- culprit ---------------------------------------------------------------------------------------------


def settle(tools: InvestigationTools, ref: str | None) -> IncidentReport:
    return settle_report(tools.ctx, draft(culprit_commit=ref))


def test_a_measured_drop_from_the_parent_names_the_commit(tools: InvestigationTools):
    good, bad = head(tools.ctx, "HEAD~1"), head(tools.ctx)
    tools.run_experiment(good)
    tools.run_experiment(bad)
    report = settle(tools, bad)
    assert (report.culprit_commit, report.culprit_subject) == (bad[:7], "f1 0.5")
    assert report.title == f"f1 regression caused by {bad[:7]}: f1 0.5"  # the model's headline claims more
    assert report.confidence == "high" and report.not_proven == []
    assert report.root_cause == "an invented cause"  # the explanation stays the model's own


@pytest.mark.parametrize("measure", [[], ["HEAD"], ["HEAD~1"]], ids=["nothing", "commit", "parent"])
def test_an_unmeasured_commit_is_not_named(tools: InvestigationTools, measure):
    for ref in measure:
        tools.run_experiment(ref)
    bad = head(tools.ctx)
    report = settle(tools, bad)
    assert report.culprit_commit is None and report.culprit_subject is None
    assert report.confidence == "low"
    assert bad[:7] in report.not_proven[0] and "measured" in report.not_proven[0]
    assert "no commit" in report.title.lower()
    assert report.root_cause.startswith("Not proven")


@pytest.mark.parametrize("value", [0.5, 0.48, 0.9])
def test_a_commit_without_a_drop_is_not_named(tools: InvestigationTools, value):
    commit_value(tools.ctx.repo, value, "innocent")
    tools.run_experiment("HEAD~1")
    tools.run_experiment("HEAD")
    report = settle(tools, "HEAD")
    assert report.culprit_commit is None
    assert "0.5" in report.not_proven[0] and str(value) in report.not_proven[0]
    assert "regression_threshold" in report.not_proven[0]  # the setting that decides it


def test_an_unchanged_metric_is_no_drop_whatever_the_threshold(tools: InvestigationTools):
    tools.ctx.project.regression_threshold = 0
    commit_value(tools.ctx.repo, 0.5, "innocent")
    tools.run_experiment("HEAD~1")
    tools.run_experiment("HEAD")
    assert settle(tools, "HEAD").culprit_commit is None


def test_commits_measured_with_different_configs_are_not_compared(tools: InvestigationTools):
    tools.run_experiment("HEAD", config="smoke")
    tools.run_experiment("HEAD~1", config="full")
    assert settle(tools, "HEAD").culprit_commit is None
    tools.run_experiment("HEAD", config="full")
    assert settle(tools, "HEAD").culprit_commit  # one config that shows the drop is enough


def test_a_drop_that_was_repaired_before_the_regression_is_not_its_cause(tools: InvestigationTools):
    old_drop = head(tools.ctx)
    good = commit_value(tools.ctx.repo, 0.9, "repaired")
    commit_value(tools.ctx.repo, 0.9, "innocent")
    bad = commit_value(tools.ctx.repo, 0.4, "the real one")
    record_history(tools.ctx.repo, **{good: 0.9, bad: 0.4})
    tools.get_metric_history()
    tools.run_experiment(f"{old_drop}~1")
    tools.run_experiment(old_drop)
    report = settle(tools, old_drop)
    assert report.culprit_commit is None and "last good" in report.not_proven[0]


@pytest.mark.parametrize("suggested", ["broken", "real", None])
def test_a_drop_that_was_repaired_later_is_not_the_cause(tools: InvestigationTools, suggested):
    good = commit_value(tools.ctx.repo, 0.9, "good")
    shas = {"broken": commit_value(tools.ctx.repo, 0.5, "breaks it")}
    repaired = commit_value(tools.ctx.repo, 0.9, "repairs it")
    shas["real"] = commit_value(tools.ctx.repo, 0.4, "the real one")
    record_history(tools.ctx.repo, **{good: 0.9, shas["real"]: 0.4})
    tools.get_metric_history()
    for ref in (good, shas["broken"], repaired):
        tools.run_experiment(ref)
    report = settle(tools, shas.get(suggested))
    assert report.culprit_commit is None
    if suggested == "broken":
        assert repaired[:7] in report.not_proven[0]
    tools.run_experiment(shas["real"])
    assert settle(tools, shas.get(suggested)).culprit_commit == shas["real"][:7]


@pytest.mark.parametrize("named", [True, False])
def test_a_drop_that_was_repaired_is_not_the_cause_without_a_history_either(tools: InvestigationTools, named):
    broken = commit_value(tools.ctx.repo, 0.3, "breaks it")
    repaired = commit_value(tools.ctx.repo, 0.5, "repairs it")
    commit_value(tools.ctx.repo, 0.2, "the real one")
    for ref in (f"{broken}~1", broken, repaired):
        tools.run_experiment(ref)
    report = settle(tools, broken if named else None)
    assert report.culprit_commit is None
    if named:
        assert repaired[:7] in report.not_proven[0]


def test_a_value_that_is_still_bad_is_no_repair(tools: InvestigationTools):
    good = commit_value(tools.ctx.repo, 0.9, "good")
    broken = commit_value(tools.ctx.repo, 0.865, "breaks it")
    noise = commit_value(tools.ctx.repo, 0.872, "0.028 below good, and 0.007 above the broken one")
    bad = commit_value(tools.ctx.repo, 0.86, "innocent")
    record_history(tools.ctx.repo, **{good: 0.9, bad: 0.86})
    tools.get_metric_history()
    for ref in (good, broken, noise, bad):
        tools.run_experiment(ref)
    report = settle(tools, broken)
    assert (report.culprit_commit, report.not_proven) == (broken[:7], [])


# Without a history nobody knows that 0.9 was the good value, so there is no fourth case.
@pytest.mark.parametrize("small, history", [("first", True), ("last", True), ("first", False)])
def test_a_small_step_of_a_long_way_down_is_not_singled_out(tools: InvestigationTools, small, history):
    """The run measured 0.9 -> 0.5 and found a commit that explains a tenth of it. Another one did the rest."""
    good = commit_value(tools.ctx.repo, 0.9, "good")
    first = commit_value(tools.ctx.repo, 0.86 if small == "first" else 0.54, "one")
    commit_value(tools.ctx.repo, 0.86 if small == "first" else 0.54, "innocent")
    last = commit_value(tools.ctx.repo, 0.5, "two")
    small_one, large_one = (first, last) if small == "first" else (last, first)
    if history:
        record_history(tools.ctx.repo, **{good: 0.9, last: 0.5})
        tools.get_metric_history()
    for ref in (good, last, small_one, f"{small_one}~1"):
        tools.run_experiment(ref)
    report = settle(tools, small_one)
    assert report.culprit_commit is None and "0.5" in report.not_proven[0], report.not_proven
    assert settle(tools, None).culprit_commit is None
    tools.notify("#ml", "done")
    assert "No commit is proven" in tools.ctx.record.notifications[-1]["message"]
    tools.run_experiment(large_one)
    tools.run_experiment(f"{large_one}~1")
    report = settle(tools, small_one)
    assert first[:7] in report.not_proven[0] and last[:7] in report.not_proven[0]


def test_an_older_drop_of_the_history_does_not_hide_the_one_that_was_found(tools: InvestigationTools):
    """The nightly runs ended before the commit that the user asks about."""
    repo = tools.ctx.repo
    good, accepted = commit_value(repo, 0.95), commit_value(repo, 0.75, "harder eval set, accepted")
    record_history(repo, **{good: 0.95, accepted: 0.75})
    before = commit_value(repo, 0.75, "innocent")
    broken = commit_value(repo, 0.6, "break it")
    commit_value(repo, 0.6, "docs")
    tools.get_metric_history()
    for ref in (before, "HEAD"):
        tools.run_experiment(ref)
    branch = start_fix(tools, 0.75)
    tools.run_experiment(branch)
    reason = refused(tools)  # nothing shows yet that this is about another drop
    assert good[:7] in reason and accepted[:7] in reason and "later" in reason
    tools.run_experiment(broken)
    assert tools.open_pull_request("fix", "body")["mode"] == "local"
    report = settle(tools, broken)
    assert (report.culprit_commit, report.confidence) == (broken[:7], "medium")
    assert (report.baseline_value, report.regressed_value, report.recovered_value) == (0.75, 0.6, 0.75)
    assert "0.95" in report.not_proven[0] and accepted[:7] in report.not_proven[0]
    tools.ctx.record.report = report
    assert "(metric history)" not in render_report_markdown(tools.ctx.record)


def test_a_later_drop_is_not_compared_with_nightly_values_of_another_config(tools: InvestigationTools):
    """The history says 0.95 -> 0.55 with the full config. With the fast one, both drops are 0.1."""
    repo = tools.ctx.repo
    good, accepted = commit_value(repo, 0.8, "good"), commit_value(repo, 0.7, "accepted")
    record_history(repo, **{good: 0.95, accepted: 0.55})
    before = commit_value(repo, 0.7, "innocent")
    broken = commit_value(repo, 0.6, "breaks it")
    tools.get_metric_history()
    for ref in (before, broken):
        tools.run_experiment(ref)
    tools.run_experiment(start_fix(tools, 0.7))
    tools.notify("#ml", "done")
    pull_request = tools.open_pull_request("fix", "body")
    assert pull_request["mode"] == "local"
    assert settle(tools, broken).culprit_commit == broken[:7]
    # Whoever approves or reads it learns that the drop of the history is another one.
    for text in (
        tools.ctx.record.notifications[-1]["message"],
        Path(pull_request["path"]).read_text("utf-8"),
    ):
        assert "0.95 → 0.55" in text and accepted[:7] in text


def test_code_after_the_first_bad_run_shows_how_far_the_metric_fell_too(tools: InvestigationTools):
    """The user may give HEAD as the bad end, and the model has no reason to measure one more commit."""
    repo = tools.ctx.repo
    good = commit_value(repo, 0.8, "good")
    broken = commit_value(repo, 0.6, "breaks it")
    bad = commit_value(repo, 0.6, "innocent")
    commit_value(repo, 0.6, "docs")
    record_history(repo, **{good: 0.95, bad: 0.55})
    tools.get_metric_history()
    for ref in (good, "HEAD", broken):
        tools.run_experiment(ref)
    report = settle(tools, broken)
    assert (report.culprit_commit, report.not_proven) == (broken[:7], [])


def test_code_that_was_repaired_since_does_not_show_how_far_the_metric_fell(tools: InvestigationTools):
    repo = tools.ctx.repo
    good = commit_value(repo, 0.9, "good")
    small = commit_value(repo, 0.86, "a tenth of the drop")
    bad = commit_value(repo, 0.5, "the real one")
    commit_value(repo, 0.9, "repaired by somebody")
    record_history(repo, **{good: 0.9, bad: 0.5})
    tools.get_metric_history()
    for ref in (good, "HEAD", small):
        tools.run_experiment(ref)
    report = settle(tools, small)
    assert report.culprit_commit is None and bad[:7] in report.not_proven[0]


def test_a_small_drop_after_the_history_does_not_replace_the_one_in_it(tools: InvestigationTools):
    """Else a fix that recovers 0.04 of 0.44 would count, because it brings back what came last."""
    repo = tools.ctx.repo
    good = commit_value(repo, 0.9, "good")
    commit_value(repo, 0.5, "the real one")
    bad = commit_value(repo, 0.5, "innocent")
    record_history(repo, **{good: 0.9, bad: 0.5})
    small = commit_value(repo, 0.46, "a small one after the last nightly run")
    tools.get_metric_history()
    for ref in (good, bad, small):
        tools.run_experiment(ref)
    tools.run_experiment(start_fix(tools, 0.5))
    assert "0.9 at the good commit" in refused(tools)
    report = settle(tools, small)
    assert (report.culprit_commit, report.recovered_value, report.baseline_value) == (None, None, 0.9)


@pytest.mark.parametrize("step", ["last", "first"])
def test_both_ends_of_the_history_must_be_measured_to_name_a_commit(tools: InvestigationTools, step):
    """The history shows 0.9 -> 0.5. One end alone does not tell that the commit explains a tenth of that."""
    repo = tools.ctx.repo
    good = commit_value(repo, 0.9, "good")
    first = commit_value(repo, 0.54 if step == "last" else 0.86, "one")
    commit_value(repo, 0.54 if step == "last" else 0.86, "innocent")
    last = commit_value(repo, 0.5, "two")
    record_history(repo, **{good: 0.9, last: 0.5})
    tools.get_metric_history()
    small, end = (last, good) if step == "last" else (first, last)
    for ref in (small, f"{small}~1"):
        tools.run_experiment(ref)
    report = settle(tools, small)
    assert report.culprit_commit is None and end[:7] in report.not_proven[0], report.not_proven
    if step == "last":
        tools.run_experiment(start_fix(tools, 0.54))
        assert good[:12] in refused(tools)


def test_a_good_commit_that_no_longer_runs_does_not_block_the_fix(tools: InvestigationTools):
    """It was tried. Then the parent of the commit that broke the metric is the best yardstick there is."""
    repo = tools.ctx.repo
    exp = (repo / "exp.py").read_text(encoding="utf-8")
    good = commit_code(repo, exp_py="import a_package_that_is_gone")
    commit_code(repo, exp_py=exp)
    commit_value(repo, 0.9, "innocent")
    bad = commit_value(repo, 0.5, "breaks it")
    record_history(repo, **{good: 0.9, bad: 0.5})
    tools.get_metric_history()
    for ref in (good, bad, f"{bad}~1"):
        tools.run_experiment(ref)
    tools.run_experiment(start_fix(tools))
    assert tools.open_pull_request("fix", "body")["mode"] == "local"
    assert settle(tools, bad).culprit_commit == bad[:7]


@pytest.mark.parametrize("repaired", [True, False])
@pytest.mark.parametrize(
    "move", [["switch", "-q", "-c", "feature", "HEAD~4"], ["commit", "-q", "--allow-empty", "-mx"]]
)
def test_what_the_user_does_with_the_repository_meanwhile_changes_no_answer(
    tools: InvestigationTools, repaired, move
):
    repo = tools.ctx.repo
    good = commit_value(repo, 0.9, "good")
    first = commit_value(repo, 0.5 if repaired else 0.86, "one")
    second = commit_value(repo, 0.9 if repaired else 0.86, "two")
    commit_value(repo, 0.4, "the real one")
    last = commit_value(repo, 0.4, "innocent")
    for ref in (good, last, first, second):
        tools.run_experiment(ref)
    before = settle(tools, first)
    gitutil.run_git(repo, "-c", "user.name=x", "-c", "user.email=x@example.com", *move)
    assert before.culprit_commit is None
    assert settle(tools, first).not_proven == before.not_proven


@pytest.mark.parametrize("suggested", [None, "HEAD~1", "deadbeef"])
def test_the_measurements_name_the_commit_even_if_the_model_does_not(tools: InvestigationTools, suggested):
    tools.run_experiment("HEAD~1")
    tools.run_experiment("HEAD")
    report = settle(tools, suggested)
    assert report.culprit_commit == head(tools.ctx)[:7] and report.culprit_commit in report.not_proven[0]
    assert "No commit is proven" not in report.not_proven[0]
    assert report.confidence == "low"
    assert report.root_cause.startswith("Not proven")  # it may be about another commit


@pytest.mark.parametrize("text", ["{} (f1 0.5)", "commit {}", "{}: f1 0.5", "`{}`"])
def test_words_around_the_commit_do_not_matter(tools: InvestigationTools, text):
    tools.run_experiment("HEAD~1")
    tools.run_experiment("HEAD")
    bad = head(tools.ctx)[:7]
    report = settle(tools, text.format(bad))
    assert report.culprit_commit == bad and report.not_proven == []


@pytest.mark.parametrize("pick", [None, 0, 1])
def test_two_proven_commits_leave_the_choice_open(tools: InvestigationTools, pick):
    """Each explains a part of the drop. The word of the model does not decide between them."""
    first = head(tools.ctx)
    second = commit_value(tools.ctx.repo, 0.3, "worse still")
    for ref in (f"{first}~1", first, second):
        tools.run_experiment(ref)
    report = settle(tools, None if pick is None else (first, second)[pick])
    assert report.culprit_commit is None and report.confidence == "low"
    assert first[:7] in report.not_proven[0] and second[:7] in report.not_proven[0]
    tools.notify("#ml-alerts", "x")
    assert "none is singled out" in tools.ctx.record.notifications[0]["message"]


def events(tools: InvestigationTools, *kinds: str) -> list[dict]:
    lines = (tools.ctx.run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    return [event["data"] for event in map(json.loads, lines) if event["kind"] in kinds]


def test_events_say_whether_the_fix_still_counts_as_verified(tools: InvestigationTools):
    """The dashboard shows it before there is a report."""
    tools.run_experiment("HEAD~1")
    branch = start_fix(tools)
    tools.run_experiment(branch)
    tools.run_experiment("HEAD")
    tools.write_file("tests/test_guard.py", "")
    tools.edit_file("metrics.json", "0.9", "0.1")
    recovered = [event["recovered"] for event in events(tools, "experiment", "write", "edit")]
    verified = {"value": 0.9, "config": "smoke", "without_fix": 0.5, "good": 0.9}
    assert recovered == [None, None, None, verified, verified, None]


def test_tests_that_time_out_are_an_event_too(tools: InvestigationTools):
    tools.ctx.project.test_command = 'python -c "import time; time.sleep(30)"'
    tools.ctx.project.experiment_timeout_s = 1
    start_fix(tools)
    tools.run_tests()
    assert [event["passed"] for event in events(tools, "tests")] == [False]


def test_every_experiment_event_says_what_is_proven_so_far(tools: InvestigationTools):
    """The dashboard names a commit from these events, before there is a report."""
    for ref in ("HEAD~1", "HEAD", "HEAD"):  # the last one comes from the cache
        assert "proven" not in tools.run_experiment(ref)  # the model gets the measurement, not the verdict
    proven = [event["proven"] for event in events(tools, "experiment")]
    assert proven == [[], [head(tools.ctx)], [head(tools.ctx)]]


def test_the_ends_of_the_window_are_full_commits_whatever_the_model_sends(tools: InvestigationTools):
    tools.list_commits("HEAD~1", head(tools.ctx)[:7])
    lines = (tools.ctx.run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
    event = json.loads(lines[-1])["data"]
    assert (event["good_ref"], event["bad_ref"]) == (head(tools.ctx, "HEAD~1")[:12], head(tools.ctx)[:12])


def test_a_merge_is_only_blamed_when_every_parent_is_good(tools: InvestigationTools):
    repo = tools.ctx.repo
    gitutil.run_git(repo, "checkout", "-q", "-b", "feature", "HEAD~1")
    side = commit_value(repo, 0.5, "breaks it")
    gitutil.run_git(repo, "checkout", "-q", "-b", "trunk", "HEAD~1")
    commit_value(repo, 0.9, "innocent")
    gitutil.run_git(
        repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "merge", "-q", "-X", "theirs",
        "-m", "merge feature", "feature",
    )  # fmt: skip
    merge = tools.list_commits("HEAD~2", "HEAD")["commits"][-1]
    assert merge["parents"] == [head(tools.ctx, "HEAD^1")[:12], side[:12]]
    for ref in ("HEAD", "HEAD^1"):
        tools.run_experiment(ref)
    assert settle(tools, "HEAD").culprit_commit is None  # the other parent is not measured
    tools.run_experiment("HEAD^2")
    assert settle(tools, "HEAD").culprit_commit is None  # it was broken before the merge
    tools.run_experiment(f"{side}^")
    assert settle(tools, side).culprit_commit == side[:7]


def test_a_commit_that_makes_the_metric_nan_can_be_named(tools: InvestigationTools):
    bad = commit_value(tools.ctx.repo, float("nan"), "diverges")
    after = commit_value(tools.ctx.repo, float("nan"), "innocent")
    for ref in ("HEAD~2", bad, after):
        tools.run_experiment(ref)
    assert settle(tools, bad).culprit_commit == bad[:7]
    assert commit_problem(tools.ctx, after)


@pytest.mark.parametrize("exp", ["raise SystemExit(1)", "print('{\"f1_macro\": 0.9}')"])
def test_a_run_without_the_metric_is_not_a_drop(tools: InvestigationTools, exp):
    broken = commit_code(tools.ctx.repo, exp_py=exp)
    tools.run_experiment("HEAD~1")
    tools.run_experiment(broken)
    assert settle(tools, broken).culprit_commit is None


@pytest.mark.parametrize("ref", ["deadbeef", "--output=x", "not a commit"])
def test_something_that_is_not_a_commit_is_not_named(tools: InvestigationTools, ref):
    assert settle(tools, ref).culprit_commit is None


def test_the_first_commit_of_a_repository_has_nothing_to_compare_with(tools: InvestigationTools):
    tools.run_experiment("HEAD~1")
    assert settle(tools, "HEAD~1").culprit_commit is None


def test_a_message_to_the_team_carries_the_measurements(tools: InvestigationTools):
    claim = "Broken by deadbeef. Fixed: f1 is back at 0.95, PR opened."
    tools.notify("#ml-alerts", claim)
    tools.run_experiment("HEAD~1")
    tools.run_experiment("HEAD")
    branch = start_fix(tools, 0.4)
    tools.run_experiment(branch)
    tools.notify("#ml-alerts", claim)
    tools.write_file("metrics.json", '{"f1": 0.9}')
    tools.run_experiment(branch)
    url = tools.open_pull_request("fix", "body")["url"]
    tools.notify("#ml-alerts", claim)
    first, second, third = (n["message"].removeprefix(claim) for n in tools.ctx.record.notifications)
    assert "No commit is proven" in first and "not opened" in first and "ests" not in first  # no fix to test
    assert head(tools.ctx)[:7] in second and "0.4" in second and "not better" in second
    assert "not opened" in second
    assert "0.5 → 0.9" in third and url in third and "not verified" not in third.lower()


def test_tests_that_never_ran_are_not_called_failed(tools: InvestigationTools):
    tools.ctx.project.test_command = PASS
    start_fix(tools)
    tools.notify("#ml-alerts", "x")
    assert "Tests on this code: not run" in tools.ctx.record.notifications[0]["message"]


# -- report ----------------------------------------------------------------------------------------------


def test_the_report_holds_measurements_not_claims(tools: InvestigationTools):
    good, bad = head(tools.ctx, "HEAD~1"), head(tools.ctx)
    record_history(tools.ctx.repo, **{good: 0.91, bad: 0.51})
    tools.get_metric_history()
    tools.run_experiment(good)
    tools.run_experiment(bad)
    branch = start_fix(tools)
    tools.run_experiment(branch)
    tools.write_file("tests/test_guard.py", "")
    pr = tools.open_pull_request("fix", "body")
    report = settle_report(tools.ctx, draft(culprit_commit=bad, guard_test="tests/test_guard.py"))
    assert [(e.ref, e.metric_value, e.verdict) for e in report.evidence] == [
        (good[:7], 0.9, "good"),
        (bad[:7], 0.5, "bad"),
        (branch, 0.9, "fixed"),
    ]
    assert (report.baseline_value, report.regressed_value, report.recovered_value) == (0.91, 0.51, 0.9)
    assert report.files_changed == ["metrics.json", "tests/test_guard.py"]
    assert report.guard_test == "tests/test_guard.py"
    assert report.pull_request == pr["url"]
    assert report.not_proven == []


@pytest.mark.parametrize(
    "claimed, shown",
    [
        ("tests/test_guard.py::test_order", "tests/test_guard.py"),
        (".\\tests\\test_guard.py", "tests/test_guard.py"),
        ("metrics.json", None),
        ("exp.py", None),
    ],
)
def test_the_guard_test_is_a_test_that_the_fix_adds(tools: InvestigationTools, claimed, shown):
    start_fix(tools)
    tools.write_file("tests/test_guard.py", "")
    tools.edit_file("exp.py", "import shutil", "import os, shutil")
    tools.edit_file("exp.py", "import os, shutil", "import shutil")  # taken back: not a change
    report = settle_report(tools.ctx, draft(guard_test=claimed))
    assert report.files_changed == ["metrics.json", "tests/test_guard.py"]
    assert report.guard_test == shown


def test_the_recovered_value_was_compared_with_the_unfixed_code(tools: InvestigationTools):
    base = commit_configs(tools.ctx.repo, smoke=0.5, full=0.3)
    tools.run_experiment(base)
    branch = start_fix(tools, None)
    tools.write_file("by_config.json", '{"smoke": 0.9, "full": 0.31}')
    tools.run_experiment(branch)
    tools.run_experiment(branch, config="full")
    text = Path(tools.open_pull_request("fix", "body")["path"]).read_text(encoding="utf-8")
    assert "`f1` not measured → 0.31" in text
    assert settle(tools, None).recovered_value == 0.9


def test_a_recovery_that_is_not_complete_is_called_partial(tools: InvestigationTools):
    tools.run_experiment("HEAD~1")
    tools.run_experiment("HEAD")
    tools.run_experiment(start_fix(tools, 0.8))
    assert tools.open_pull_request("fix", "body")["mode"] == "local"  # closer to 0.9 than to 0.5
    report = settle(tools, "HEAD")
    assert report.recovered_value == 0.8
    assert len(report.not_proven) == 1 and "partial" in report.not_proven[0] and "0.9" in report.not_proven[0]


def test_the_report_says_what_the_recovered_value_is_compared_with(tools: InvestigationTools, tiny_repo):
    """The nightly runs used another config, so 0.6 after 0.9 -> 0.7 can be a full recovery."""
    good = commit_configs(tiny_repo, smoke=0.6)
    bad = commit_configs(tiny_repo, smoke=0.4)
    record_history(tiny_repo, **{good: 0.9, bad: 0.7})
    tools.get_metric_history()
    tools.run_experiment(good)
    tools.run_experiment(bad)
    branch = start_fix(tools, None)
    tools.write_file("by_config.json", '{"smoke": 0.6, "note": 1}')
    tools.run_experiment(branch)
    tools.ctx.record.report = settle(tools, bad)
    text = render_report_markdown(tools.ctx.record)
    assert "| Baseline → regressed (metric history) | **0.9 → 0.7** |" in text
    assert "**0.6** with config `smoke` (0.4 without the fix, 0.6 at the good commit)" in text


def test_a_report_without_any_measurement_claims_nothing(tools: InvestigationTools):
    report = settle(tools, None)
    assert report.evidence == [] and report.files_changed == []
    assert report.baseline_value is report.regressed_value is report.recovered_value is None
    assert report.guard_test is None and report.pull_request is None
    assert not any("run_" in reason for reason in report.not_proven)
    assert report.confidence == "low" and report.not_proven
    assert report.fix_summary.startswith("No files were changed")


def test_an_unverified_fix_is_reported_as_such(tools: InvestigationTools):
    tools.run_experiment("HEAD~1")
    tools.run_experiment("HEAD")
    tools.run_experiment(start_fix(tools, 0.52))
    report = settle(tools, "HEAD")
    assert report.culprit_commit and report.recovered_value is None
    assert any("0.52" in reason for reason in report.not_proven)
    assert not any("run_experiment" in reason for reason in report.not_proven)  # that is advice for the model
    assert report.fix_summary.startswith("Not verified")


def test_the_model_does_not_see_the_fields_it_cannot_fill():
    from strands.tools.structured_output import convert_pydantic_to_tool_spec

    schema = convert_pydantic_to_tool_spec(IncidentReport)["inputSchema"]["json"]
    assert not {"not_proven", "recovery"} & set(schema["properties"])
    assert "culprit_commit" not in schema["required"]  # naming a commit must be optional


def test_older_reports_still_load():
    old = draft(culprit_commit="abc1234").model_dump()
    del old["not_proven"]
    assert IncidentReport.model_validate(old).culprit_commit == "abc1234"


# -- whole runs ------------------------------------------------------------------------------------------


def test_a_run_that_measures_nothing_ends_without_a_pull_request(tiny_repo, manager, monkeypatch):
    with (tiny_repo / ".culprit.yaml").open("a", encoding="utf-8") as fh:
        fh.write(f"test_command: '{FAIL}'\n")
    gitutil.commit_all(tiny_repo, "tests")

    def invents(messages, tool_specs):
        if wants_report(tool_specs):
            claim = draft(culprit_commit=head_sha).model_dump(exclude={"not_proven", "recovery"})
            return AssistantTurn(None, [ToolCall("IncidentReport", claim)])
        steps = [
            ("start_fix", {}),
            ("write_file", {"path": "note.txt", "content": "does nothing\n"}),
            ("run_tests", {}),
            ("open_pull_request", {"title": "fix: f1 restored", "body": "0.5 -> 0.95, verified"}),
        ]
        done = [call.name for call in observed_calls(messages)]
        return next(
            (AssistantTurn(None, [ToolCall(*s)]) for s in steps if s[0] not in done), AssistantTurn("x")
        )

    head_sha = gitutil.resolve_sha(tiny_repo, "HEAD")
    use_policy(monkeypatch, invents)
    run_id = manager.create_run(tiny_repo).run_id
    record = manager.run_to_completion(run_id, lambda pending: pytest.fail("a human was asked to approve it"))
    assert record.status == RunStatus.COMPLETED, record.error
    assert record.pull_request is None and record.report.culprit_commit is None
    text = manager.report_markdown(run_id)
    assert "## Not proven" in text and "0.95" not in text and "0.42" not in text


def test_a_cause_outside_the_code_blames_no_commit(tiny_repo, manager):
    """The history says 0.9 -> 0.5, but today every commit measures 0.5."""
    shas = [commit_value(tiny_repo, 0.5, f"change {i}") for i in range(8)]
    record_history(tiny_repo, **{shas[0]: 0.9, shas[-1]: 0.5})
    record = manager.start(manager.create_run(tiny_repo).run_id, background=False)
    assert record.status == RunStatus.COMPLETED, record.error
    assert record.report.culprit_commit is None and record.report.confidence == "low"
    assert {item.verdict for item in record.report.evidence} == {"unclear"}
    assert len(record.experiments) == 2  # nothing to bisect: both ends measure the same
    assert not any(sha[:7] in record.report.title + record.summary for sha in shas[1:-1])
    assert "both" in record.summary
    assert "outside the code" in record.report.not_proven[1] and "0.5" in record.report.not_proven[1]


def test_the_history_counts_even_if_the_model_does_not_read_it(tiny_repo, manager, monkeypatch):
    """It says 0.9 -> 0.5, so a fix that brings back a tenth of that is no recovery."""
    good, bad = (gitutil.resolve_sha(tiny_repo, ref) for ref in ("HEAD~1", "HEAD"))
    record_history(tiny_repo, **{good: 0.9, bad: 0.5})

    def skips_the_history(messages, tool_specs):
        if wants_report(tool_specs):
            claim = draft().model_dump(exclude={"not_proven", "recovery"})
            return AssistantTurn(None, [ToolCall("IncidentReport", claim)])
        calls = observed_calls(messages)
        steps = [
            ToolCall("run_experiment", {"ref": "HEAD"}),
            ToolCall("start_fix", {}),
            ToolCall("write_file", {"path": "metrics.json", "content": '{"f1": 0.54}'}),
            ToolCall("run_experiment", {"ref": "fix"}),
            ToolCall("open_pull_request", {"title": "fix", "body": "trust me"}),
        ]
        return AssistantTurn(None, [steps[len(calls)]]) if len(calls) < len(steps) else AssistantTurn("done")

    use_policy(monkeypatch, skips_the_history)
    record = manager.start(manager.create_run(tiny_repo).run_id, background=False)
    assert record.status == RunStatus.COMPLETED, record.error or record.status
    assert record.pull_request is None and any(
        good[:12] in c or "good value" in c for c in record.report.not_proven
    )


def test_the_human_sees_the_measurements_before_approving(tiny_repo, manager, monkeypatch):
    def measures(messages, tool_specs):
        if wants_report(tool_specs):
            claim = draft().model_dump(exclude={"not_proven", "recovery"})
            return AssistantTurn(None, [ToolCall("IncidentReport", claim)])
        calls = observed_calls(messages)
        steps = [
            ToolCall("run_experiment", {"ref": "HEAD"}),
            ToolCall("start_fix", {}),
            ToolCall("write_file", {"path": "metrics.json", "content": '{"f1": 0.9}'}),
            ToolCall("run_experiment", {"ref": "fix"}),
            ToolCall("open_pull_request", {"title": "fix", "body": "trust me"}),
        ]
        return AssistantTurn(None, [steps[len(calls)]]) if len(calls) < len(steps) else AssistantTurn("done")

    use_policy(monkeypatch, measures)
    record = manager.start(manager.create_run(tiny_repo).run_id, background=False)
    assert record.status == RunStatus.AWAITING_HUMAN, record.error
    measured = "\n".join(record.pending_interrupts[0].reason["measured"])
    assert "0.5" in measured and "0.9" in measured and "No commit is proven" in measured
    record = manager.respond(record.run_id, {"decision": "approve"}, background=False)
    assert record.pull_request and record.report.recovered_value == 0.9


def test_records_from_before_this_check_still_load(tiny_ctx: InvestigationContext):
    InvestigationTools(tiny_ctx).run_experiment("HEAD")
    stored = json.loads((tiny_ctx.run_dir / "run.json").read_text(encoding="utf-8"))
    for name in ("regression", "base_sha", "fix_tree", "fix_head", "fix_tests"):
        del stored[name]
    for name in ("tree", "diverged"):
        del stored["experiments"][0][name]
    record = RunRecord.model_validate(stored)
    assert record.fix_tree is None and record.experiments[0].metrics == {"f1": 0.5}

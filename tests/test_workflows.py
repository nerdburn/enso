"""Acceptance is externally verified, durable, and never implied by provider prose.

The same engine answers for trust, finite repair, and retained execution ownership: an
agent cannot buy acceptance by weakening the rules, and an interrupted integration never
double-lands or accepts unchecked work.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from conftest import commit_file, edit_project, git

from enso import tasks, workflows, worktrees
from enso.config import Config, Paths, load_config


@pytest.fixture
def repo_config(enso_home, project_config, repo):
    edit_project(enso_home, repo=str(repo))
    return load_config(enso_home)


def configure(
    paths: Paths, config: Config, stages=None, *, checks=(), max_repairs=2, hooks=None, repo=None
):
    fields = {
        "stages": stages or [{"name": "work", "checks": list(checks), "max_repairs": max_repairs}],
        "hooks": hooks or {},
    }
    if repo is not None:
        fields["repo"] = str(repo)
    edit_project(paths, **fields)
    return load_config(paths)


def claim(paths, config, ref, run="r1"):
    task = tasks.get(paths, ref)
    assert tasks.take(paths, config, "EN", task.stage, run_id=run, actor="job:test")
    project = config.projects["EN"]
    stage = project.stage(task.stage)
    if project.repo and stage.worktree is not False:
        worktrees.prepare(paths, project, ref)
    workflows.start(paths, config, ref, run)


def held(paths, config, run="r1"):
    task = tasks.create(paths, config, "EN", "Build a feature", actor="user:test")
    claim(paths, config, task.ref, run)
    return task


def submit(paths, config, ref, run="r1", move="advance"):
    return tasks.move(
        paths, config, ref, move, actor="job:test", run_id=run, message="Candidate ready"
    )


def release_after_acceptance(paths: Paths, ref: str, run_id: str) -> None:
    if tasks.get(paths, ref).claim_run_id == run_id:
        tasks.release(
            paths, ref, actor=tasks.ENSO_ACTOR, run_id=run_id, message="Execution stopped"
        )


@pytest.mark.asyncio
async def test_simple_non_git_submission_waits_for_acceptance(enso_home, project_config):
    config = configure(enso_home, project_config)
    task = held(enso_home, config)
    submitted = submit(enso_home, config, task.ref)
    assert (submitted.stage, submitted.claim_run_id) == ("work", "r1")
    assert not tasks.ready(enso_home, config, "EN", "work")
    result = await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
    assert result.status == "accepted"
    assert tasks.get(enso_home, task.ref).stage == "done"
    tx = workflows.history(enso_home, task.ref)[0]
    assert tx["checks"] == []
    # The accepted move names its transaction, so the timeline folds it into the handoff.
    moved = next(event for event in tasks.events(enso_home, task.ref) if event.kind == "moved")
    assert moved.payload == {"move": "advance", "transaction_id": tx["id"]}


@pytest.mark.asyncio
async def test_real_failure_repairs_and_records_each_candidate(enso_home, repo_config):
    config = configure(
        enso_home,
        repo_config,
        checks=[{"name": "unit", "command": 'test -f "$ENSO_TASK_DIR/feature.py"'}],
    )
    task = held(enso_home, config)
    submit(enso_home, config, task.ref)
    first = await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
    assert first.status == "repair" and "Required check unit failed" in first.feedback
    assert tasks.get(enso_home, task.ref).stage == "work"
    cwd = Path(worktrees.lookup(enso_home, task.ref)["path"])
    head = commit_file(cwd, "feature.py", "value = 1\n", "feat: implement")
    submit(enso_home, config, task.ref)
    assert (
        await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
    ).status == "accepted"
    tx = workflows.history(enso_home, task.ref)[0]
    assert [c["status"] for c in tx["checks"]] == ["failed", "passed"]
    assert tx["checks"][0]["candidate"] != head == tx["checks"][1]["candidate"]
    assert tx["repairs"] == 1


@pytest.mark.asyncio
async def test_explicit_block_during_repair_preserves_failed_check_evidence(
    enso_home, project_config
):
    config = configure(
        enso_home, project_config, checks=[{"name": "unit", "command": "echo failed; exit 1"}]
    )
    task = held(enso_home, config)
    submit(enso_home, config, task.ref)
    assert (await workflows.evaluate(enso_home, config, task.ref, "r1", {})).status == "repair"
    before = workflows.history(enso_home, task.ref)[0]
    reason = "The failing test needs a product decision before another repair."
    tasks.move(
        enso_home,
        config,
        task.ref,
        "block",
        actor="job:test",
        run_id="r1",
        message=reason,
    )
    result = await workflows.evaluate(enso_home, config, task.ref, "r1", {})
    assert result.status == "failed" and result.feedback == reason
    transaction = workflows.history(enso_home, task.ref)[0]
    assert transaction["status"] == "blocked" and transaction["message"] == reason
    assert transaction["checks"] == before["checks"]
    assert transaction["attempts"] == before["attempts"] == 1
    assert transaction["repairs"] == before["repairs"] == 1


@pytest.mark.asyncio
async def test_previous_block_is_not_a_handoff_for_a_new_run(enso_home, project_config):
    config = configure(enso_home, project_config)
    task = held(enso_home, config)
    tasks.move(
        enso_home,
        config,
        task.ref,
        "block",
        actor="job:test",
        run_id="r1",
        message="Original decision",
    )
    workflows.interrupt(enso_home, config, task.ref, "r1", "stopped")
    tasks.release(
        enso_home, task.ref, actor="enso", run_id="r1", message="ended", reason="run_ended"
    )
    tasks.move(enso_home, config, task.ref, "resume", actor="user:test", run_id=None)
    tasks.take(enso_home, config, "EN", "work", run_id="r2", actor="job:test")
    workflows.start(enso_home, config, task.ref, "r2")
    result = await workflows.evaluate(enso_home, config, task.ref, "r2", {})
    assert result.status == "no_submission"
    assert "Original decision" not in result.feedback
    assert workflows.history(enso_home, task.ref)[0]["status"] == "working"


@pytest.mark.asyncio
async def test_failed_budget_survives_run_restart_and_manual_resume(enso_home, project_config):
    config = configure(
        enso_home, project_config, checks=[{"name": "unit", "command": "exit 1"}], max_repairs=0
    )
    task = held(enso_home, config)
    submit(enso_home, config, task.ref)
    assert (await workflows.evaluate(enso_home, config, task.ref, "r1", {})).status == "failed"
    workflows.interrupt(enso_home, config, task.ref, "r1", "stopped")
    tasks.move(enso_home, config, task.ref, "resume", actor="user:test", run_id=None)
    tasks.take(enso_home, config, "EN", "work", run_id="r2", actor="job:test")
    workflows.start(enso_home, config, task.ref, "r2")
    submit(enso_home, config, task.ref, "r2")
    result = await workflows.evaluate(enso_home, config, task.ref, "r2", {})
    assert result.status == "failed" and "budget exhausted" in result.feedback
    assert workflows.history(enso_home, task.ref)[0]["checks"] == []


@pytest.mark.asyncio
async def test_changed_candidate_during_check_is_not_accepted(enso_home, repo_config):
    config = configure(
        enso_home,
        repo_config,
        checks=[{"name": "mutator", "command": 'echo changed >> "$ENSO_TASK_DIR/README.md"'}],
    )
    task = held(enso_home, config)
    submit(enso_home, config, task.ref)
    result = await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
    assert result.status == "failed" and "evidence is stale" in result.feedback
    assert tasks.get(enso_home, task.ref).stage == "work"


def test_manual_moves_and_resume_cannot_skip_gates(enso_home, project_config):
    config = configure(
        enso_home,
        project_config,
        stages=[{"name": "work", "checks": [{"name": "test", "command": "exit 0"}]}, "review"],
    )
    task = tasks.create(enso_home, config, "EN", "T", actor="user:test")
    with pytest.raises(tasks.TaskError, match="required stage checks"):
        tasks.move(
            enso_home,
            config,
            task.ref,
            "advance",
            actor="user:test",
            run_id=None,
            message="pretend passed",
        )
    tasks.move(enso_home, config, task.ref, "block", actor="user:test", run_id=None, message="wait")
    with pytest.raises(tasks.TaskError, match="interrupted stage"):
        tasks.move(
            enso_home, config, task.ref, "resume", actor="user:test", run_id=None, to="review"
        )


@pytest.mark.asyncio
async def test_config_change_invalidates_snapshot(enso_home, project_config):
    config = configure(enso_home, project_config, checks=[{"name": "test", "command": "false"}])
    task = held(enso_home, config)
    submit(enso_home, config, task.ref)
    configure(enso_home, config, checks=[{"name": "test", "command": "true"}])
    result = await workflows.evaluate(enso_home, config, task.ref, "r1", {})
    assert result.status == "failed" and "workflow changed" in result.feedback


@pytest.mark.asyncio
async def test_lifecycle_is_durable_blocks_next_stage_and_has_stable_event_id(
    enso_home, project_config
):
    config = configure(
        enso_home,
        project_config,
        hooks={"after:review": 'printf "%s" "$ENSO_EVENT_ID"; test -f ready'},
        stages=["work", "review"],
    )
    task = tasks.create(enso_home, config, "EN", "T", actor="user:test")
    tasks.move(
        enso_home,
        config,
        task.ref,
        "advance",
        actor="user:test",
        run_id=None,
        message="manual handoff",
    )
    assert not tasks.ready(enso_home, config, "EN", "review")
    before = workflows.event_history(enso_home, task.ref)[0]
    await workflows.drain_events(enso_home, config)
    failed = workflows.event_history(enso_home, task.ref)[0]
    assert failed["status"] == "failed" and failed["output"] == before["event_id"]
    assert tasks.get(enso_home, task.ref).stage == "review"
    (enso_home.project("default", "EN") / "ready").touch()
    await workflows.drain_events(enso_home, config)
    done = workflows.event_history(enso_home, task.ref)[0]
    assert done["event_id"] == before["event_id"] and done["status"] == "delivered"
    assert len(done["deliveries"]) == 2 and tasks.ready(enso_home, config, "EN", "review")


@pytest.mark.asyncio
async def test_timeout_and_interruption_never_become_passing_checks(
    enso_home, project_config, monkeypatch
):
    config = configure(
        enso_home, project_config, checks=[{"name": "wait", "command": "sleep 9", "timeout": 1}]
    )
    task = held(enso_home, config)
    submit(enso_home, config, task.ref)
    entered = asyncio.Event()

    async def interrupted(*args, **kwargs):
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(workflows, "command", interrupted)
    pending = asyncio.create_task(workflows.evaluate(enso_home, config, task.ref, "r1", {}))
    await entered.wait()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    workflows.interrupt(enso_home, config, task.ref, "r1", "daemon restarted")
    tx = workflows.history(enso_home, task.ref)[0]
    assert tx["checks"][0]["status"] == "interrupted" and tx["attempts"] == 1
    assert tasks.get(enso_home, task.ref).stage == "blocked"


@pytest.mark.asyncio
async def test_operator_verify_checks_a_human_checkpoint(enso_home, project_config):
    config = configure(
        enso_home,
        project_config,
        stages=[
            {"name": "approve", "human": True, "checks": [{"name": "rule", "command": "true"}]}
        ],
    )
    task = tasks.create(enso_home, config, "EN", "T", actor="user:test")
    result = await workflows.verify_manual(
        enso_home,
        config,
        task.ref,
        "Reviewed actual output",
        approve=tasks.context(enso_home, config, task.ref, env={})["contract"]["approval"],
    )
    assert result.status == "accepted" and tasks.get(enso_home, task.ref).finished


@pytest.mark.asyncio
async def test_dirty_submissions_consume_the_configured_repair_budget(
    enso_home: Paths,
    project_config: Config,
    repo: Path,
) -> None:
    config = configure(enso_home, project_config, [{"name": "work", "max_repairs": 1}], repo=repo)
    task = tasks.create(enso_home, config, "EN", "Bound repairs", actor="user:test")
    claim(enso_home, config, task.ref, "r1")
    cwd = worktrees.worktree_path(enso_home, config.projects["EN"], task.ref)
    (cwd / "forgotten.txt").write_text("still untracked\n")
    submit(enso_home, config, task.ref, "r1")
    assert (
        await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
    ).status == "repair"
    submit(enso_home, config, task.ref, "r1")
    assert (
        await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
    ).status == "failed"


@pytest.mark.asyncio
async def test_adding_a_check_harness_input_requires_rule_review(
    enso_home: Paths,
    project_config: Config,
    repo: Path,
) -> None:
    name = "eslint.config.js"
    config = configure(
        enso_home,
        project_config,
        [{"name": "work", "checks": [{"name": "test", "command": "true"}]}],
        repo=repo,
    )
    task = tasks.create(enso_home, config, "EN", "Check inputs", actor="user:test")
    claim(enso_home, config, task.ref, "r1")
    cwd = worktrees.worktree_path(enso_home, config.projects["EN"], task.ref)
    commit_file(cwd, name, "# changes check discovery\n", "chore: change check harness")
    submit(enso_home, config, task.ref, "r1")
    result = await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
    assert result.status == "failed" and "rule" in result.feedback.lower()
    assert workflows.history(enso_home, task.ref)[0]["checks"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "change"),
    [
        # One case per arm of the rule: an existing assertion may not be rewritten or
        # removed, while a new file is ordinary work. Every case builds a real repository.
        ("backend/internal/store/store_test.go", "modify"),
        ("test_health.py", "delete"),
        ("pkg/health_test.py", "add"),
    ],
)
async def test_conventional_go_and_python_tests_preserve_existing_acceptance_inputs(
    enso_home: Paths,
    project_config: Config,
    repo: Path,
    name: str,
    change: str,
) -> None:
    if change != "add":
        commit_file(repo, name, "original acceptance assertion\n", "test: acceptance input")
    config = configure(
        enso_home,
        project_config,
        [{"name": "work", "checks": [{"name": "test", "command": "true"}]}],
        repo=repo,
    )
    task = tasks.create(enso_home, config, "EN", "Preserve existing tests", actor="user:test")
    claim(enso_home, config, task.ref, "r1")
    cwd = worktrees.worktree_path(enso_home, config.projects["EN"], task.ref)
    if change == "delete":
        git(cwd, "rm", name)
        git(cwd, "commit", "-qm", "test: remove assertion")
    else:
        commit_file(cwd, name, "new assertion\n", "test: change assertion")
    submit(enso_home, config, task.ref, "r1")
    result = await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
    transaction = workflows.history(enso_home, task.ref)[0]
    if change == "add":
        assert result.status == "accepted"
        assert len(transaction["checks"]) == 1
    else:
        assert result.status == "failed" and name in result.feedback
        assert transaction["checks"] == []


@pytest.mark.asyncio
async def test_integration_counts_only_the_candidates_own_rule_changes(
    enso_home: Paths,
    project_config: Config,
    repo: Path,
) -> None:
    config = configure(
        enso_home,
        project_config,
        [{"name": "integrate", "integrate": True, "checks": [{"name": "test", "command": "true"}]}],
        repo=repo,
    )
    task = tasks.create(enso_home, config, "EN", "Rebased evidence", actor="user:test")
    claim(enso_home, config, task.ref, "r1")
    cwd = worktrees.worktree_path(enso_home, config.projects["EN"], task.ref)
    commit_file(cwd, "feature.py", "feature = True\n", "feat: candidate")
    # The target moved on with its own harness change: trusted, and not this candidate's.
    commit_file(repo, "pytest.ini", "[pytest]\n", "chore: change upstream harness")
    submit(enso_home, config, task.ref, "r1")
    result = await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
    assert result.status == "accepted", result.feedback
    assert (repo / "feature.py").exists() and tasks.get(enso_home, task.ref).stage == "done"


def edited_test_project(paths: Paths, config: Config, repo: Path, stages: list) -> Config:
    commit_file(repo, "test_health.py", "original assertion\n", "test: acceptance input")
    return configure(
        paths,
        config,
        stages,
        repo=repo,
        hooks={"after_transition": 'echo "$ENSO_TO_STAGE" >> moves.log'},
    )


def edit_existing_test(paths: Paths, config: Config, ref: str) -> None:
    cwd = worktrees.worktree_path(paths, config.projects["EN"], ref)
    commit_file(cwd, "test_health.py", "assertion for the new behaviour\n", "test: update")


@pytest.mark.asyncio
async def test_a_landing_project_asks_once_at_integration_and_approval_lands_it(
    enso_home: Paths, project_config: Config, repo: Path
) -> None:
    checks = [{"name": "test", "command": "true"}]
    config = edited_test_project(
        enso_home,
        project_config,
        repo,
        [
            {"name": "build", "checks": checks},
            {"name": "merge", "integrate": True, "checks": checks},
        ],
    )
    task = held(enso_home, config)
    edit_existing_test(enso_home, config, task.ref)
    submit(enso_home, config, task.ref)
    # Build does not stop for the edit: a project that lands work guards its rules there.
    built = await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
    assert built.status == "accepted" and tasks.get(enso_home, task.ref).stage == "merge"
    claim(enso_home, config, task.ref, "r2")
    submit(enso_home, config, task.ref, "r2")
    refused = await workflows.evaluate(enso_home, config, task.ref, "r2", dict(os.environ))
    assert refused.status == "failed" and "test_health.py" in refused.feedback
    workflows.interrupt(enso_home, config, task.ref, "r2", refused.feedback)  # the runner's settle
    await workflows.drain_events(enso_home, config, ref=task.ref)
    stopped = tasks.get(enso_home, task.ref)
    assert (stopped.stage, stopped.previous_stage) == ("blocked", "merge")
    block = next(e for e in tasks.events(enso_home, task.ref) if e.kind == "moved")
    assert block.payload["block"] == "approval"

    result = await workflows.approve_rules(enso_home, config, task.ref, "Matches the new feature")
    assert result is not None and result.status == "accepted", result
    assert tasks.get(enso_home, task.ref).stage == "done"
    assert git(repo, "show", "HEAD:test_health.py") == "assertion for the new behaviour\n"
    landed = next(e for e in tasks.events(enso_home, task.ref) if e.kind == "moved")
    assert (landed.actor, landed.message) == ("job:test", "Candidate ready")  # the held handoff
    # The resume back into merge was internal: hooks saw the block, then the landing.
    moves = (enso_home.project("default", "EN") / "moves.log").read_text().split()
    assert moves == ["merge", "blocked", "done"]


@pytest.mark.asyncio
async def test_approval_never_releases_a_task_a_person_blocked_again(
    enso_home: Paths, project_config: Config, repo: Path
) -> None:
    checks = [{"name": "test", "command": "true"}]
    config = edited_test_project(
        enso_home,
        project_config,
        repo,
        [
            {"name": "build", "checks": checks},
            {"name": "merge", "integrate": True, "checks": checks},
        ],
    )
    task = held(enso_home, config)
    edit_existing_test(enso_home, config, task.ref)
    submit(enso_home, config, task.ref)
    await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
    claim(enso_home, config, task.ref, "r2")
    submit(enso_home, config, task.ref, "r2")
    refused = await workflows.evaluate(enso_home, config, task.ref, "r2", dict(os.environ))
    workflows.interrupt(enso_home, config, task.ref, "r2", refused.feedback)
    await workflows.drain_events(enso_home, config, ref=task.ref)
    for move, message in (("resume", ""), ("block", "Hold until the release freeze ends")):
        tasks.move(
            enso_home, config, task.ref, move, actor="user:test", run_id=None, message=message
        )
        await workflows.drain_events(enso_home, config, ref=task.ref)
    assert await workflows.approve_rules(enso_home, config, task.ref, "Edit is sound") is None
    stopped = tasks.get(enso_home, task.ref)
    assert stopped.stage == "blocked" and stopped.claim_run_id is None
    assert git(repo, "show", "HEAD:test_health.py") == "original assertion\n"


@pytest.mark.asyncio
async def test_approving_at_a_human_stage_lets_changed_tests_land_without_stopping(
    enso_home: Paths, project_config: Config, repo: Path
) -> None:
    checks = [{"name": "test", "command": "true"}]
    config = edited_test_project(
        enso_home,
        project_config,
        repo,
        [
            {"name": "build", "checks": checks},
            {"name": "qa", "human": True},
            {"name": "merge", "integrate": True, "checks": checks},
        ],
    )
    task = held(enso_home, config)
    edit_existing_test(enso_home, config, task.ref)
    submit(enso_home, config, task.ref)
    assert (
        await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
    ).status == ("accepted")
    await workflows.drain_events(enso_home, config, ref=task.ref)
    assert await workflows.approve_rules(enso_home, config, task.ref, "Reviewed in QA") is None
    tasks.move(
        enso_home,
        config,
        task.ref,
        "advance",
        actor="user:test",
        run_id=None,
        message="QA passed",
        approve=tasks.context(enso_home, config, task.ref, env={})["contract"]["approval"],
    )
    await workflows.drain_events(enso_home, config, ref=task.ref)
    claim(enso_home, config, task.ref, "r2")
    submit(enso_home, config, task.ref, "r2")
    result = await workflows.evaluate(enso_home, config, task.ref, "r2", dict(os.environ))
    assert result.status == "accepted", result.feedback
    assert git(repo, "show", "HEAD:test_health.py") == "assertion for the new behaviour\n"


@pytest.mark.asyncio
async def test_without_integration_each_checked_stage_guards_and_approval_continues_it(
    enso_home: Paths, project_config: Config, repo: Path
) -> None:
    config = edited_test_project(
        enso_home,
        project_config,
        repo,
        [{"name": "work", "checks": [{"name": "test", "command": "true"}]}, "review"],
    )
    task = held(enso_home, config)
    edit_existing_test(enso_home, config, task.ref)
    submit(enso_home, config, task.ref)
    refused = await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
    assert refused.status == "failed" and "approve-rules" in refused.feedback
    workflows.interrupt(enso_home, config, task.ref, "r1", refused.feedback)
    await workflows.drain_events(enso_home, config, ref=task.ref)
    with pytest.raises(tasks.TaskError, match="describe"):
        await workflows.approve_rules(enso_home, config, task.ref, " ")
    result = await workflows.approve_rules(enso_home, config, task.ref, "Edit is sound")
    assert result is not None and result.status == "accepted", result
    assert tasks.get(enso_home, task.ref).stage == "review"
    kinds = [e.kind for e in reversed(tasks.events(enso_home, task.ref))]
    assert kinds[-5:] == ["rules_approved", "moved", "submitted", "moved", "accepted"]
    handoff = tasks.context(enso_home, config, task.ref, env={})["handoff"]
    assert (handoff["actor"], handoff["message"]) == ("job:test", "Candidate ready")


@pytest.mark.asyncio
async def test_hooks_get_the_move_and_act_for_enso_rather_than_the_caller(
    enso_home: Paths, project_config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = configure(
        enso_home,
        project_config,
        hooks={"after:blocked": 'env | grep "^ENSO_" > hook.env'},
    )
    task = tasks.create(enso_home, config, "EN", "Pick a colour", actor="user:test")
    tasks.move(
        enso_home, config, task.ref, "block", actor="user:test", run_id=None, message="Red or blue?"
    )
    moved = next(e for e in tasks.events(enso_home, task.ref) if e.kind == "moved")
    assert moved.payload == {"move": "block", "block": "decision"}
    # A chat turn that drains the queue must not lend the hook its conversation or job.
    monkeypatch.setenv("ENSO_ORIGIN_TRANSPORT", "slack")
    monkeypatch.setenv("ENSO_ORIGIN_CHANNEL", "C9")
    monkeypatch.setenv("ENSO_JOB", "default:other")
    await workflows.drain_events(enso_home, config, ref=task.ref)
    lines = (enso_home.project("default", "EN") / "hook.env").read_text().splitlines()
    env = dict(line.split("=", 1) for line in lines)
    assert env["ENSO_MESSAGE"] == "Red or blue?" and env["ENSO_BLOCK_KIND"] == "decision"
    assert env["ENSO_TASK_TITLE"] == "Pick a colour" and env["ENSO_TO_STAGE"] == "blocked"
    assert "ENSO_ORIGIN_TRANSPORT" not in env and "ENSO_JOB" not in env


def test_manual_progression_waits_for_lifecycle_delivery(
    enso_home: Paths, project_config: Config
) -> None:
    config = configure(
        enso_home, project_config, ["work", "review"], hooks={"after:review": "true"}
    )
    task = tasks.create(enso_home, config, "EN", "Hook barrier", actor="user:test")
    tasks.move(
        enso_home, config, task.ref, "advance", actor="user:test", run_id=None, message="Review"
    )
    with pytest.raises(tasks.TaskError, match="lifecycle"):
        tasks.move(
            enso_home, config, task.ref, "advance", actor="user:test", run_id=None, message="Finish"
        )


@pytest.mark.asyncio
async def test_lifecycle_failure_defers_later_events_for_the_same_task(
    enso_home: Paths,
    project_config: Config,
) -> None:
    config = configure(
        enso_home,
        project_config,
        ["work", "review"],
        hooks={"after_transition": "test -f ready", "after:review": "touch second"},
    )
    task = tasks.create(enso_home, config, "EN", "Ordered hooks", actor="user:test")
    tasks.move(
        enso_home, config, task.ref, "advance", actor="user:test", run_id=None, message="Review"
    )
    await workflows.drain_events(enso_home, config)
    events = workflows.event_history(enso_home, task.ref)
    assert [event["status"] for event in events] == ["failed", "pending"]
    assert not (enso_home.project("default", "EN") / "second").exists()
    (enso_home.project("default", "EN") / "ready").touch()
    await workflows.drain_events(enso_home, config)
    assert [event["status"] for event in workflows.event_history(enso_home, task.ref)] == [
        "delivered",
        "delivered",
    ]


@pytest.mark.asyncio
async def test_operator_reset_replenishes_exhausted_return_budget(
    enso_home: Paths,
    project_config: Config,
) -> None:
    config = configure(
        enso_home,
        project_config,
        ["work", {"name": "review", "max_returns": 1, "return_to": "work"}],
    )
    task = tasks.create(enso_home, config, "EN", "Review loop", actor="user:test")
    for run_id in ("r1", "r2"):
        tasks.move(
            enso_home, config, task.ref, "advance", actor="user:test", run_id=None, message="Review"
        )
        claim(enso_home, config, task.ref, run_id)
        submit(enso_home, config, task.ref, run_id, "return")
        result = await workflows.evaluate(enso_home, config, task.ref, run_id, dict(os.environ))
        if run_id == "r1":
            assert result.status == "accepted"
            release_after_acceptance(enso_home, task.ref, run_id)
        else:
            assert result.status == "failed" and "return limit" in result.feedback
            workflows.interrupt(enso_home, config, task.ref, run_id, result.feedback)
    workflows.reset(enso_home, task.ref, "Reviewed why another revision is needed")
    tasks.move(enso_home, config, task.ref, "resume", actor="user:test", run_id=None)
    claim(enso_home, config, task.ref, "r3")
    submit(enso_home, config, task.ref, "r3", "return")
    result = await workflows.evaluate(enso_home, config, task.ref, "r3", dict(os.environ))
    assert result.status == "accepted"


def test_dependency_completion_does_not_release_a_blocked_tasks_live_writer(
    enso_home: Paths,
    project_config: Config,
) -> None:
    config = configure(enso_home, project_config, ["work"])
    waiting = tasks.create(enso_home, config, "EN", "Active writer", actor="user:test")
    dependency = tasks.create(enso_home, config, "EN", "Dependency", actor="user:test")
    claim(enso_home, config, waiting.ref, "writer")
    tasks.move(
        enso_home,
        config,
        waiting.ref,
        "block",
        actor="job:test",
        run_id="writer",
        message="Wait",
        after=dependency.ref,
    )
    tasks.move(
        enso_home,
        config,
        dependency.ref,
        "advance",
        actor="user:test",
        run_id=None,
        message="Complete",
    )
    current = tasks.get(enso_home, waiting.ref)
    assert current.stage == "blocked" and current.claim_run_id == "writer"


@pytest.mark.parametrize("interruption", ["after_git", "before_acceptance"])
@pytest.mark.asyncio
async def test_interrupted_integration_rechecks_before_accepting_already_landed_work(
    enso_home: Paths,
    project_config: Config,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    interruption: str,
) -> None:
    check = {"name": "check", "command": 'echo checked >> "$ENSO_HOME/check-count"'}
    config = configure(
        enso_home,
        project_config,
        [{"name": "integrate", "integrate": True, "checks": [check]}],
        repo=repo,
    )
    task = tasks.create(enso_home, config, "EN", "Recover integration", actor="user:test")
    claim(enso_home, config, task.ref, "r1")
    cwd = worktrees.worktree_path(enso_home, config.projects["EN"], task.ref)
    head = commit_file(cwd, "feature.py", "feature = True\n", "feat: candidate")
    submit(enso_home, config, task.ref, "r1")
    original_accept, original_finish = workflows._accept, worktrees.finish_land

    def failed_accept(*args, **kwargs):
        raise RuntimeError("process stopped before SQLite acceptance")

    def failed_finish(*args, **kwargs):
        original_finish(*args, **kwargs)
        raise OSError("process stopped after updating Git")

    if interruption == "before_acceptance":
        monkeypatch.setattr(workflows, "_accept", failed_accept)
        with pytest.raises(RuntimeError, match="SQLite acceptance"):
            await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
    else:
        monkeypatch.setattr(worktrees, "finish_land", failed_finish)
        assert (
            await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
        ).status == "failed"
    previous = workflows.history(enso_home, task.ref)[0]
    assert previous["integration"]["phase"] == (
        "applied" if interruption == "before_acceptance" else "applying"
    )
    assert previous["integration"]["candidate"] == head
    assert previous["integration"]["checks"][0]["status"] == "passed"
    assert git(repo, "rev-parse", "HEAD").strip() == head
    assert tasks.get(enso_home, task.ref).stage == "integrate"
    workflows.interrupt(enso_home, config, task.ref, "r1", "Interrupted integration")
    if interruption == "before_acceptance":
        head = commit_file(repo, "later.py", "later = True\n", "feat: later target")
    monkeypatch.setattr(workflows, "_accept", original_accept)
    monkeypatch.setattr(worktrees, "finish_land", original_finish)
    workflows.reset(enso_home, task.ref, "Reviewed interrupted integration")
    tasks.move(enso_home, config, task.ref, "resume", actor="user:test", run_id=None)
    claim(enso_home, config, task.ref, "r2")
    submit(enso_home, config, task.ref, "r2")
    result = await workflows.evaluate(enso_home, config, task.ref, "r2", dict(os.environ))
    assert result.status == "accepted", result.feedback
    latest = workflows.history(enso_home, task.ref)[0]
    assert latest["recovery_of"] == previous["id"]
    assert latest["integration"]["phase"] == "applied"
    assert latest["integration"]["candidate"] == latest["integration"]["target_sha"] == head
    assert latest["checks"][0]["candidate"] == head
    assert (enso_home.home / "check-count").read_text() == "checked\nchecked\n"
    assert tasks.get(enso_home, task.ref).stage == "done"
    assert git(repo, "rev-parse", "HEAD").strip() == head


@pytest.mark.asyncio
async def test_already_landed_candidate_without_checked_intent_is_not_accepted(
    enso_home: Paths,
    project_config: Config,
    repo: Path,
) -> None:
    config = configure(
        enso_home, project_config, [{"name": "integrate", "integrate": True}], repo=repo
    )
    task = tasks.create(enso_home, config, "EN", "No invented intent", actor="user:test")
    claim(enso_home, config, task.ref, "r1")
    project = config.projects["EN"]
    cwd = worktrees.worktree_path(enso_home, project, task.ref)
    commit_file(cwd, "feature.py", "feature = True\n", "feat: candidate")
    worktrees.land(enso_home, project, task.ref)
    submit(enso_home, config, task.ref, "r1")
    result = await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
    assert result.status == "failed" and "already landed" in result.feedback
    assert tasks.get(enso_home, task.ref).stage == "integrate"


@pytest.mark.parametrize("operation", ["prepare_land", "finish_land"])
@pytest.mark.asyncio
async def test_integration_cancellation_keeps_leases_until_git_worker_stops(
    enso_home: Paths,
    project_config: Config,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    import threading

    config = configure(
        enso_home, project_config, [{"name": "integrate", "integrate": True}], repo=repo
    )
    task = tasks.create(enso_home, config, "EN", "Cancel safely", actor="user:test")
    claim(enso_home, config, task.ref, "r1")
    project = config.projects["EN"]
    cwd = worktrees.worktree_path(enso_home, project, task.ref)
    commit_file(cwd, "feature.py", "feature = True\n", "feat: candidate")
    submit(enso_home, config, task.ref, "r1")
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    original = getattr(worktrees, operation)

    def slow_git(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5), "test must release its Git worker"
        return original(*args, **kwargs)

    monkeypatch.setattr(worktrees, operation, slow_git)
    with worktrees.execution_context(enso_home, task.ref):
        pending = asyncio.create_task(
            workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
        )
        try:
            await asyncio.wait_for(entered.wait(), timeout=3)
            pending.cancel()
            await asyncio.sleep(0)
            assert not pending.done()
            with (
                pytest.raises(worktrees.WorktreeError, match="another task is integrating"),
                worktrees.landing_context(enso_home, project, task.ref),
            ):
                pass
            # Repeated cancellation must not release the lease either.
            pending.cancel()
            await asyncio.sleep(0)
            assert not pending.done()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await pending
    if operation == "finish_land":
        assert workflows.history(enso_home, task.ref)[0]["integration"]["phase"] == "applied"
    with worktrees.landing_context(enso_home, project, task.ref):
        assert not list((repo / ".git" / "worktrees").glob("*/rebase-merge"))
    workflows.interrupt(enso_home, config, task.ref, "r1", "Cancelled after Git stopped")


@pytest.mark.asyncio
async def test_operator_retry_recovers_abandoned_manual_claim_but_never_a_live_owner(
    enso_home: Paths,
    project_config: Config,
) -> None:
    config = configure(enso_home, project_config, ["work"])
    task = tasks.create(enso_home, config, "EN", "Recover manual verification", actor="user:test")
    claim(enso_home, config, task.ref, "manual-abandoned")
    with (
        worktrees.execution_context(enso_home, task.ref),
        pytest.raises(tasks.TaskError, match="active execution"),
    ):
        workflows.reset(enso_home, task.ref, "Cannot interrupt a live verifier")
    assert tasks.get(enso_home, task.ref).claim_run_id == "manual-abandoned"
    workflows.reset(enso_home, task.ref, "Recover interrupted manual verification")
    assert tasks.get(enso_home, task.ref).claim_run_id is None
    assert workflows.history(enso_home, task.ref)[0]["status"] == "blocked"
    assert any(event.kind == "workflow_recovered" for event in tasks.events(enso_home, task.ref))
    result = await workflows.verify_manual(enso_home, config, task.ref, "Fresh verification")
    assert result.status == "accepted"


@pytest.mark.parametrize(
    "command,code",
    [("enso-nonexistent-test-tool", 127), ("./not-executable", 126), ("kill -TERM $$", -15)],
)
@pytest.mark.asyncio
async def test_missing_tools_and_signals_are_infrastructure_failures(
    enso_home: Paths,
    project_config: Config,
    command: str,
    code: int,
) -> None:
    config = configure(
        enso_home,
        project_config,
        [{"name": "work", "checks": [{"name": "check", "command": command}]}],
    )
    if code == 126:
        executable = enso_home.project("default", "EN") / "not-executable"
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o600)
    task = tasks.create(enso_home, config, "EN", "Bad infrastructure", actor="user:test")
    claim(enso_home, config, task.ref, "r1")
    submit(enso_home, config, task.ref, "r1")
    result = await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
    assert result.status == "failed"
    tx = workflows.history(enso_home, task.ref)[0]
    assert tx["repairs"] == 0
    assert tx["checks"][0]["status"] == "error"
    assert tx["checks"][0]["exit_code"] == code
    assert tx["checks"][0]["error"]


@pytest.mark.asyncio
async def test_lifecycle_after_worktree_removal_uses_project_directory_and_keeps_audit_identity(
    enso_home: Paths,
    project_config: Config,
    repo: Path,
) -> None:
    from enso import db

    config = configure(
        enso_home,
        project_config,
        ["work"],
        repo=repo,
        hooks={"after:done": 'test -z "$ENSO_TASK_DIR" && pwd'},
    )
    task = tasks.create(enso_home, config, "EN", "Retired worktree", actor="user:test")
    project = config.projects["EN"]
    info = worktrees.prepare(enso_home, project, task.ref)
    tasks.move(
        enso_home, config, task.ref, "drop", actor="user:test", run_id=None, message="Cancel"
    )
    assert worktrees.sweep(enso_home, project) == [task.ref]
    with db.transaction(enso_home) as con:
        workflows.enqueue(con, project, tasks.get(enso_home, task.ref), "done", None)
    event = workflows.event_history(enso_home, task.ref)[0]
    assert event["cwd"] == "" and event["worktree"]["path"] == str(info.path)
    assert event["worktree"]["status"] == "removed"
    await workflows.drain_events(enso_home, config)
    event = workflows.event_history(enso_home, task.ref)[0]
    assert event["status"] == "delivered"
    assert event["output"].strip() == str(enso_home.project(project.workspace, project.key))


@pytest.mark.asyncio
async def test_configuration_changed_during_landing_cannot_accept_old_rules(
    enso_home: Paths,
    project_config: Config,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = configure(
        enso_home, project_config, [{"name": "integrate", "integrate": True}], repo=repo
    )
    task = tasks.create(enso_home, config, "EN", "Landing definition race", actor="user:test")
    claim(enso_home, config, task.ref, "r1")
    cwd = worktrees.worktree_path(enso_home, config.projects["EN"], task.ref)
    head = commit_file(cwd, "feature.py", "feature = True\n", "feat: candidate")
    submit(enso_home, config, task.ref, "r1")
    original = worktrees.finish_land

    def changed_definition(*args, **kwargs):
        result = original(*args, **kwargs)
        edit_project(enso_home, max_concurrency=2)
        return result

    monkeypatch.setattr(worktrees, "finish_land", changed_definition)
    result = await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
    assert result.status == "failed" and "workflow changed" in result.feedback
    tx = workflows.history(enso_home, task.ref)[0]
    assert tx["integration"]["phase"] == "applied"
    assert tx["status"] == "blocked" and tasks.get(enso_home, task.ref).stage == "integrate"
    assert git(repo, "rev-parse", "HEAD").strip() == head


@pytest.mark.asyncio
async def test_lifecycle_missing_project_records_failure_without_changing_owner(
    enso_home, project_config
):
    config = configure(enso_home, project_config, ["work"], hooks={"after:done": "touch misplaced"})
    task = tasks.create(enso_home, config, "EN", "Keep lifecycle owner", actor="user:test")
    tasks.move(
        enso_home, config, task.ref, "advance", actor="user:test", run_id=None, message="Done"
    )
    directory = enso_home.project("default", "EN")
    directory.rename(enso_home.home / "removed-project")
    await workflows.drain_events(enso_home, config)
    event = workflows.event_history(enso_home, task.ref)[0]
    assert event["status"] == "failed" and str(directory) in event["error"]
    assert event["workspace"] == "default" and event["attempts"] == 1
    assert not (enso_home.workspace("default") / "misplaced").exists()


@pytest.mark.asyncio
async def test_git_candidate_changed_after_human_approval_cannot_land(
    enso_home, project_config, repo
):
    config = configure(
        enso_home,
        project_config,
        [
            "build",
            {"name": "qa", "human": True, "inputs": ["build"], "return_to": "build"},
            {"name": "merge", "integrate": True, "inputs": ["build", "qa"]},
        ],
        repo=repo,
    )
    task = held(enso_home, config)
    submit(enso_home, config, task.ref)
    assert (await workflows.evaluate(enso_home, config, task.ref, "r1", {})).status == "accepted"
    release_after_acceptance(enso_home, task.ref, "r1")
    approval = tasks.context(enso_home, config, task.ref, env={})["contract"]["approval"]
    tasks.move(
        enso_home,
        config,
        task.ref,
        "advance",
        actor="user:test",
        run_id=None,
        message="Reviewed this candidate",
        approve=approval,
    )
    worktree = Path(worktrees.lookup(enso_home, task.ref)["path"])
    commit_file(worktree, "unreviewed.txt", "Changed after approval", "feat: add unreviewed work")
    claim(enso_home, config, task.ref, "r2")
    submit(enso_home, config, task.ref, "r2")
    result = await workflows.evaluate(enso_home, config, task.ref, "r2", {})
    assert result.status == "failed" and "changed after human approval" in result.feedback
    assert not (repo / "unreviewed.txt").exists()


@pytest.mark.parametrize(
    ("filename", "patterns", "accepted"),
    [
        ("test_health.py", [], True),
        ("test_health.py", ["test_*.py"], False),
        ("pyproject.toml", [], False),
    ],
)
async def test_project_test_policy_respects_required_inputs(
    enso_home, project_config, repo, filename, patterns, accepted
):
    commit_file(repo, filename, "original\n", "test: original")
    edit_project(
        enso_home,
        repo=str(repo),
        protect_tests=False,
        stages=[
            {"name": "work", "checks": [{"name": "test", "command": "true", "protect": patterns}]},
            "review",
        ],
    )
    config = load_config(enso_home)
    task = held(enso_home, config)
    cwd = worktrees.worktree_path(enso_home, config.projects["EN"], task.ref)
    commit_file(cwd, filename, "changed\n", "test: edit")
    submit(enso_home, config, task.ref)
    result = await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
    if accepted:
        assert result.status == "accepted", result.feedback
    else:
        assert result.status == "failed" and "approve-rules" in result.feedback


async def test_required_extension_refuses_land_before_ref_update(
    enso_home, project_config, repo, tmp_path
):
    from test_extensions import bundle, required

    from enso import extensions

    source = bundle(tmp_path, hooks=[required(reason="Preview is unavailable")], code="exit 3")
    extensions.install(enso_home, source)
    config = configure(
        enso_home,
        project_config,
        [
            {
                "name": "integrate",
                "integrate": True,
                "checks": [{"name": "verify", "command": "true"}],
            }
        ],
        repo=repo,
    )
    task = held(enso_home, config)
    cwd = worktrees.worktree_path(enso_home, config.projects["EN"], task.ref)
    commit_file(cwd, "change.txt", "ok", "feat: proposed change")
    submit(enso_home, config, task.ref)
    result = await workflows.evaluate(enso_home, config, task.ref, "r1", dict(os.environ))
    assert result.status == "failed" and "Preview is unavailable" in result.feedback
    assert not (repo / "change.txt").exists()
    assert "Preview is unavailable" in workflows.history(enso_home, task.ref)[0]["error"]

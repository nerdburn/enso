"""The usage ledger keeps what each provider turn consumed, by model."""

from __future__ import annotations

import json
import sqlite3
from datetime import date

import pytest
from typer.testing import CliRunner

from enso import db, migrations, usage
from enso.cli import app
from enso.config import Paths
from enso.maintenance import UpdateError, write_json
from enso.providers import ClaudeProvider, StreamEvent, Usage
from enso.providers.stream import ProviderStream

SESSION = "d41ef054-9771-4d2e-997b-e08d0f9f4237"
HAIKU = {
    "inputTokens": 2,
    "outputTokens": 3,
    "cacheReadInputTokens": 59421,
    "cacheCreationInputTokens": 1052,
    "costUSD": 0.0008,
}
RESULT = {
    "type": "result",
    "session_id": SESSION,
    "result": "done",
    # A resumed session repeats everything it has ever used in these two fields.
    "total_cost_usd": 0.0084,
    "modelUsage": {"claude-haiku-5-5": {**HAIKU, "inputTokens": 4, "costUSD": 0.0084}},
    "model_usage_since_last_result": {"claude-haiku-5-5": HAIKU},
    "usage": {"input_tokens": 2, "output_tokens": 3},
}
USED = Usage("claude-haiku-5-5", 2, 3, 59421, 1052, 0.0008)


def test_claude_reports_only_what_this_turn_used():
    events = ClaudeProvider("claude").parse_event(RESULT)

    assert events[-1] == StreamEvent(kind="usage", usage=(USED,))


def test_an_older_claude_reports_tokens_without_a_model_or_a_price():
    old = {key: value for key, value in RESULT.items() if key != "model_usage_since_last_result"}

    assert ClaudeProvider("claude").parse_event(old)[-1].usage == (
        Usage(model="", input_tokens=2, output_tokens=3),
    )


def test_malformed_usage_is_ignored_and_the_answer_survives():
    event = {
        **RESULT,
        "model_usage_since_last_result": {"m": {"inputTokens": "many", "costUSD": True}, "n": 4},
    }

    kinds = [found.kind for found in ClaudeProvider("claude").parse_event(event)]
    usage_event = ClaudeProvider("claude").parse_event(event)[-1]

    assert kinds == ["response", "session", "usage"]
    assert usage_event.usage == (Usage(model="m"),)


def test_a_stream_keeps_usage_without_delivering_it():
    stream = ProviderStream(ClaudeProvider("claude"), SESSION, new_session=False)

    delivered = stream.feed(json.dumps(RESULT).encode())

    assert [event.kind for event in delivered] == ["response", "session"]
    assert stream.usage == [USED]


def record(paths: Paths, used: Usage = USED, **where) -> None:
    usage.record(
        paths,
        [used],
        **{"workspace": "default", "source": "job", "provider": "claude", **where},
    )


def test_totals_group_the_ledger_and_mark_unpriced_turns(enso_home: Paths):
    db.initialize(enso_home)
    record(enso_home, ref="default:build", run_id="r1", project="APP", task="APP-1")
    record(enso_home, ref="default:build", run_id="r2", project="APP", task="APP-2")
    record(enso_home, Usage(model="", input_tokens=10), source="chat", ref="slack:D1")
    usage.record(enso_home, [], workspace="default", source="chat", provider="claude")

    by_project = {total.name: total for total in usage.totals(enso_home, by="project")}
    by_source = {total.name: total for total in usage.totals(enso_home, by="source")}

    assert by_project["APP"].turns == 2
    assert by_project["APP"].cost_usd == pytest.approx(0.0016)
    assert by_project["APP"].cache_read_tokens == 2 * 59421
    assert (by_project[""].unpriced, by_project[""].cost_usd) == (1, 0.0)
    assert by_source["chat"].input_tokens == 10
    assert [total.name for total in usage.totals(enso_home, by="task")][:2] == ["APP-1", "APP-2"]
    assert usage.totals(enso_home, workspace="other") == []


def test_totals_count_whole_days(enso_home: Paths):
    db.initialize(enso_home)
    record(enso_home)
    with db.transaction(enso_home) as con:
        con.execute("UPDATE _enso_usage SET at = '2026-12-24T23:59:59.000000+00:00'")
    record(enso_home)
    with db.transaction(enso_home) as con:
        con.execute("UPDATE _enso_usage SET at = '2026-12-25T00:00:00.000000+00:00' WHERE id = 2")

    def turns(**period):
        return sum(total.turns for total in usage.totals(enso_home, **period))

    assert turns(until=date(2026, 12, 24)) == 1
    assert turns(since=date(2026, 12, 25)) == 1
    assert turns(since=date(2026, 12, 24), until=date(2026, 12, 25)) == 2
    assert [total.name for total in usage.totals(enso_home, by="day")] == [
        "2026-12-24",
        "2026-12-25",
    ]


def test_a_ledger_that_cannot_be_written_never_fails_the_turn(enso_home: Paths, monkeypatch):
    db.initialize(enso_home)

    def broken(paths):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(db, "connect", broken)

    record(enso_home)


def test_usage_command_reports_text_and_json(enso_home: Paths):
    runner = CliRunner()
    assert "no usage recorded" in runner.invoke(app, ["usage"]).output
    db.initialize(enso_home)
    record(enso_home, project="APP")
    record(enso_home, Usage(model="", input_tokens=10), project="APP")

    text = runner.invoke(app, ["usage", "--by", "project"])
    data = runner.invoke(app, ["usage", "--by", "model", "--json"])
    wrong = runner.invoke(app, ["usage", "--by", "colour"])
    undated = runner.invoke(app, ["usage", "--since", "yesterday"])

    assert text.exit_code == 0 and "APP" in text.output and "0.00*" in text.output
    assert "not a subscription invoice" in text.output
    assert '"claude-haiku-5-5"' in data.output and '"by": "model"' in data.output
    assert wrong.exit_code != 0 and undated.exit_code != 0


def schema_six_database(paths: Paths) -> None:
    db.initialize(paths)
    with sqlite3.connect(paths.db) as connection:
        connection.executescript(
            "DROP TABLE _enso_usage;"
            "CREATE TABLE user_data (value TEXT); INSERT INTO user_data VALUES ('keep this');"
        )
        connection.execute("PRAGMA user_version = 6")


def test_usage_ledger_upgrade_matches_a_fresh_database_and_keeps_data(enso_home, tmp_path):
    schema_six_database(enso_home)
    write_json(enso_home.home / migrations.MARKER, {"revision": 9})
    assert migrations.plan(enso_home) == ("enso.db",)

    migrations.apply(enso_home)
    migrations.MIGRATIONS[9].apply(enso_home)  # a retry recognizes the completed schema

    assert migrations.read_revision(enso_home) == 10 == migrations.latest_revision()
    fresh = Paths(tmp_path / "fresh")
    db.initialize(fresh)
    with db.reader(enso_home) as upgraded, db.reader(fresh) as new:
        for query in ("PRAGMA table_info(_enso_usage)", "PRAGMA index_list(_enso_usage)"):
            assert [tuple(row) for row in upgraded.execute(query)] == [
                tuple(row) for row in new.execute(query)
            ]
        assert upgraded.execute("SELECT value FROM user_data").fetchone()[0] == "keep this"
    record(enso_home)
    assert usage.totals(enso_home)[0].turns == 1


def test_usage_ledger_step_refuses_other_schemas_and_skips_a_missing_database(enso_home):
    step = migrations.MIGRATIONS[9]
    step.apply(enso_home)
    assert not enso_home.db.exists()
    schema_six_database(enso_home)
    with sqlite3.connect(enso_home.db) as connection:
        connection.execute("PRAGMA user_version = 5")
    with pytest.raises(UpdateError, match="schema 6 or 7"):
        step.apply(enso_home)

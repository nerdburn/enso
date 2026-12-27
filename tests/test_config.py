"""Config validation: the rules in §3.2 as one table, plus load/check round trips."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from conftest import write_config, write_workspace
from typer.testing import CliRunner

from enso.cli import app
from enso.config import (
    LEGACY_HOME_MESSAGE,
    Config,
    ConfigError,
    LiveConfig,
    Paths,
    check_config,
    load_config,
    parse_config,
)

REPO = Path(__file__).resolve().parent.parent
UNKNOWN = "is not a recognized key"


def _without(raw: dict, *path: str) -> dict:
    node = raw
    for key in path[:-1]:
        node = node[key]
    del node[path[-1]]
    return raw


def _set(raw: dict, value: object, *path: str) -> dict:
    node = raw
    for key in path[:-1]:
        node = node.setdefault(key, {})
    node[path[-1]] = value
    return raw


@pytest.mark.parametrize(
    ("mutate", "fragment"),
    [
        (lambda r: _set(r, ["unknown"], "jobs", "mute_alerts"), "jobs.mute_alerts"),
        (lambda r: _set(r, ["slack", "slack"], "jobs", "mute_alerts"), "jobs.mute_alerts"),
        (lambda r: _set(r, 0, "heartbeat", "thread_diagnostics"), "heartbeat.thread_diagnostics"),
        (lambda r: _set(r, 3, "version"), "version must be 2"),
        (lambda r: _without(r, "defaults"), "defaults must be an object"),
        (lambda r: _without(r, "defaults", "effort"), "defaults.effort is required"),
        (
            lambda r: _set(r, "gpt", "defaults", "provider"),
            "defaults.provider 'gpt' is not configured",
        ),
        (lambda r: _set(r, "nope", "defaults", "model"), "defaults.model 'nope' is not in"),
        (lambda r: _set(r, "ultra", "defaults", "effort"), "defaults.effort must be one of"),
        (lambda r: _set(r, "nope", "bindings", "slack:C2"), "workspace directory"),
        (lambda r: _set(r, "default", "bindings", "slack:U1"), "bindings.slack:U1: keys look like"),
        # Telegram is private chats only, so a group id (negative) is not a binding.
        (lambda r: _set(r, "default", "bindings", "telegram:-5"), "bindings.telegram:-5"),
        (
            lambda r: _set(r, "default", "bindings", "discord:1"),
            "bindings.discord:1: keys look like",
        ),
        # A trailing newline used to slip past the pattern's ``$``, storing a key that could
        # never match a real conversation; ``\d`` let non-ASCII digits through the same way.
        (
            lambda r: _set(r, "default", "bindings", "slack:C123\n"),
            "bindings.slack:C123\n: keys look like",
        ),
        (
            lambda r: _set(r, "default", "bindings", "telegram:\u0661\u0662\u0663"),
            "bindings.telegram:\u0661\u0662\u0663: keys look like",
        ),
        (
            lambda r: _set(r, {"bot_token": "1:abc", "notify": "\u00b2"}, "transports", "telegram"),
            "transports.telegram.notify must be a positive numeric Telegram user id",
        ),
        (lambda r: _set(r, "Bad Name", "bindings", "slack:C2"), "lowercase kebab-case"),
        (
            lambda r: _without(r, "transports", "slack", "app_token"),
            "transports.slack.app_token is required",
        ),
        (lambda r: _set(r, {}, "transports"), "transports must configure slack or telegram"),
        (
            lambda r: _set(r, {"bot_token": ""}, "transports", "telegram"),
            "transports.telegram.bot_token",
        ),
        (
            lambda r: _set(r, "not-a-channel", "transports", "slack", "notify"),
            "transports.slack.notify must be a Slack conversation id",
        ),
        (
            lambda r: _set(r, {"path": "gemini", "models": ["x"]}, "providers", "gemini"),
            "unknown provider",
        ),
        (
            lambda r: _set(r, "yes", "providers", "claude", "args"),
            "providers.claude.args must be a list",
        ),
        (lambda r: _set(r, -1, "agent", "timeout"), "agent.timeout must be a non-negative integer"),
        (lambda r: _set(r, "LOUD", "logging", "level"), "logging.level must be one of"),
        (
            lambda r: _set(r, 0, "heartbeat", "retention_days"),
            "heartbeat.retention_days must be a positive integer",
        ),
    ],
)
def test_invalid_configs_are_rejected(enso_home: Paths, raw_config: dict, mutate, fragment) -> None:
    config, problems, _ = parse_config(mutate(raw_config), enso_home)
    assert config is None
    assert any(fragment in problem for problem in problems), problems


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda r: _set(r, 1, "versoin"), "versoin"),
        (lambda r: _set(r, {}, "transports", "discord"), "transports.discord"),
        (lambda r: _set(r, True, "transports", "slack", "mention"), "transports.slack.mention"),
        (
            lambda r: _set(r, {"bot_token": "1:abc", "chat": 5}, "transports", "telegram"),
            "transports.telegram.chat",
        ),
        (lambda r: _set(r, [], "providers", "claude", "arg"), "providers.claude.arg"),
        (lambda r: _set(r, "high", "defaults", "reasoning"), "defaults.reasoning"),
        (lambda r: _set(r, 60, "agent", "timeouts"), "agent.timeouts"),
        (lambda r: _set(r, 1, "logging", "max_byte"), "logging.max_byte"),
        (lambda r: _set(r, 1, "runs", "keeps"), "runs.keeps"),
        (lambda r: _set(r, 8787, "web", "ports"), "web.ports"),
        (lambda r: _set(r, 1, "heartbeat", "unknown"), "heartbeat.unknown"),
    ],
)
def test_unknown_keys_are_rejected_at_every_closed_object(
    enso_home: Paths, raw_config: dict, mutate, expected: str
) -> None:
    config, problems, _ = parse_config(mutate(raw_config), enso_home)
    assert config is None
    assert f"{expected} {UNKNOWN}" in problems


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda r: _set(r, "INFO", "logging"), "logging must be an object"),
        (lambda r: _set(r, ["slack"], "transports"), "transports must be an object"),
        (lambda r: _set(r, "claude", "providers", "claude"), "providers.claude must be an object"),
        (lambda r: _set(r, False, "heartbeat"), "heartbeat must be an object"),
    ],
)
def test_a_malformed_subtree_reports_its_type_and_is_not_inspected(
    enso_home: Paths, raw_config: dict, mutate, expected: str
) -> None:
    config, problems, _ = parse_config(mutate(raw_config), enso_home)
    assert config is None
    assert expected in problems
    assert not any(UNKNOWN in problem for problem in problems), problems


def test_an_unsupported_version_is_not_judged_against_current_keys(
    enso_home: Paths, raw_config: dict
) -> None:
    """A future schema's member names are its own; its value problems still stand."""
    raw_config["version"] = 3
    raw_config["future_option"] = True
    raw_config["logging"] = {"level": "LOUD", "max_byte": 1}

    config, problems, _ = parse_config(raw_config, enso_home)

    assert config is None
    assert "version must be 2" in problems
    assert any("logging.level must be one of" in problem for problem in problems), problems
    assert not any(UNKNOWN in problem for problem in problems), problems


def test_dynamic_names_are_data_rather_than_schema_keys(enso_home: Paths, raw_config: dict) -> None:
    """Binding keys, workspace names, and provider names are the user's to choose."""
    (enso_home.workspaces / "meteor").mkdir()
    raw_config["bindings"]["slack:dm:W1"] = "meteor"
    write_workspace(
        enso_home,
        "meteor",
        {
            "agent": {"provider": "codex", "model": "sol", "effort": "xhigh"},
            "providers": {"claude": {"args": ["--settings", "x.json"]}},
        },
    )

    config, problems, _ = parse_config(raw_config, enso_home)

    assert config is not None, problems
    assert problems == []


@pytest.mark.parametrize("replacement", ["missing", "file", "symlink"])
def test_default_is_required_independently_of_bindings(enso_home, raw_config, replacement):
    root = enso_home.workspace("default")
    root.rename(enso_home.workspace("personal"))
    raw_config["bindings"] = {key: "personal" for key in raw_config["bindings"]}
    if replacement == "file":
        root.write_text("keep this")
    elif replacement == "symlink":
        root.symlink_to("personal", target_is_directory=True)

    config, problems, _ = parse_config(raw_config, enso_home)

    assert config is None
    assert any("required operator workspace 'default'" in p for p in problems)


def test_default_does_not_require_its_original_dm_or_notify_binding(enso_home, raw_config):
    enso_home.workspace("personal").mkdir()
    raw_config["bindings"] = {"slack:dm:U2": "personal"}
    raw_config["transports"]["slack"]["notify"] = "C2"

    config, problems, _ = parse_config(raw_config, enso_home)

    assert config is not None and problems == []
    assert config.bindings == {"slack:dm:U2": "personal"}
    assert config.default_notify() == ("slack", "C2")


# A member name is arbitrary text: a newline would forge a problem line of its own and a
# right-to-left override would reorder one, so anything but ordinary text is JSON-escaped.
@pytest.mark.parametrize("key", ["max\nbytes", "max bytes", "level\u202e", "\u0661\u0662"])
def test_strange_key_names_are_escaped_and_their_values_stay_out(
    enso_home: Paths, raw_config: dict, key: str
) -> None:
    _set(raw_config, "xoxb-secret", "logging", key)

    config, problems, _ = parse_config(raw_config, enso_home)

    assert config is None
    assert problems == [f"logging.{json.dumps(key)} {UNKNOWN}"]
    assert "xoxb-secret" not in problems[0]
    assert not any(character in problems[0] for character in "\n\u202e")


def test_config_check_reports_an_unknown_key_without_a_traceback(
    enso_home: Paths, raw_config: dict
) -> None:
    raw_config["logging"] = {"max_byte": 1}
    write_config(enso_home, raw_config)

    result = CliRunner().invoke(app, ["config", "check"])

    assert result.exit_code == 1
    assert result.stderr == f"error: logging.max_byte {UNKNOWN}\n"


def test_the_documented_example_uses_only_recognized_keys(enso_home: Paths) -> None:
    """The `config.json` block in docs/configuration.md is the schema users copy from."""
    body = (REPO / "docs" / "configuration.md").read_text()
    block = body.split("```jsonc\n", 1)[1].split("```", 1)[0]
    # The block is annotated JSON with comments; none of its strings contain "//".
    example = json.loads("\n".join(line.split("//")[0] for line in block.splitlines()))

    _, problems, _ = parse_config(example, enso_home)

    assert not any(UNKNOWN in problem for problem in problems), problems


def test_valid_config_parses_with_defaults(enso_home: Paths, raw_config: dict) -> None:
    (enso_home.workspaces / "meteor").mkdir()
    write_workspace(
        enso_home,
        "meteor",
        {
            "agent": {"provider": "codex", "model": "sol", "effort": "ultra"},
            "providers": {"claude": {"args": ["--settings", "x.json"]}},
        },
    )
    raw_config["bindings"]["slack:C2"] = "meteor"
    raw_config["transports"]["telegram"] = {
        "bot_token": "1:abc",
        "notify": 12,
    }
    raw_config["bindings"]["telegram:12"] = "default"
    config, problems, warnings = parse_config(raw_config, enso_home)
    assert config is not None, problems
    assert warnings == []
    assert config.defaults.effort == "xhigh"
    assert config.workspaces["meteor"].agent is not None
    assert config.workspaces["meteor"].agent.provider == "codex"
    assert config.provider_args("meteor", "claude") == ("--settings", "x.json")
    assert config.provider_args("default", "claude") == ("--skip",)
    assert config.telegram is not None
    assert config.telegram.notify == "12"
    assert config.slack is not None and config.slack.notify == "C1"
    assert (config.agent_timeout, config.logging.level, config.runs.keep) == (30, "INFO", 500)


@pytest.mark.parametrize("value", [[], [123], None, "private-token"])
def test_removed_telegram_allowlist_has_an_actionable_error(enso_home, raw_config, value):
    raw_config["transports"]["telegram"] = {"bot_token": "1:abc", "allowed_users": value}
    config, problems, _ = parse_config(raw_config, enso_home)
    assert config is None
    assert any("allowed_users was removed" in p and "explicit bindings" in p for p in problems)
    assert "private-token" not in "\n".join(problems)


def test_missing_executable_and_unconfigured_transport_are_warnings(
    enso_home: Paths, raw_config: dict
) -> None:
    raw_config["providers"]["grok"]["path"] = "/nonexistent/grok"
    raw_config["bindings"]["telegram:1"] = "default"
    config, problems, warnings = parse_config(raw_config, enso_home)
    assert config is not None, problems
    assert any("providers.grok.path" in w for w in warnings)
    assert any("transport telegram is not configured" in w for w in warnings)


def test_provider_path_expands_current_home(
    enso_home: Paths,
    raw_config: dict,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    executable = home / "tools" / "claude"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\n")
    executable.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    raw_config["providers"]["claude"]["path"] = "~/tools/claude"

    config, problems, warnings = parse_config(raw_config, enso_home)

    assert config is not None, problems
    assert not any("providers.claude.path" in warning for warning in warnings)
    assert config.providers["claude"].path == str(executable)


def test_relative_provider_path_is_stored_absolute(
    enso_home: Paths,
    raw_config: dict,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launch_dir = tmp_path / "launch"
    executable = launch_dir / "tools" / "claude"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\n")
    executable.chmod(0o755)
    monkeypatch.chdir(launch_dir)
    raw_config["providers"]["claude"]["path"] = "tools/claude"

    config, problems, warnings = parse_config(raw_config, enso_home)

    assert config is not None, problems
    assert not any("providers.claude.path" in warning for warning in warnings)
    monkeypatch.chdir(enso_home.workspace("default"))
    assert config.providers["claude"].path == str(executable)
    assert Path(config.providers["claude"].path).is_file()


def test_load_config_reads_env_home(enso_home: Paths, raw_config: dict) -> None:
    write_config(enso_home, raw_config)
    assert Paths.from_env() == enso_home
    assert load_config(enso_home).bindings["slack:C1"] == "default"


def test_load_config_fails_closed(enso_home: Paths) -> None:
    with pytest.raises(ConfigError, match="missing"):
        load_config(enso_home)
    enso_home.config.write_text("{not json")
    assert check_config(enso_home)[0] is None
    enso_home.config.write_text(json.dumps([]))
    with pytest.raises(ConfigError, match="JSON object"):
        load_config(enso_home)


@pytest.mark.parametrize(
    ("value", "both", "expect"),
    [
        ("slack:C1", False, ("slack", "C1")),
        ("C1", False, ("slack", "C1")),
        ("C1", True, "ambiguous"),
        ("telegram:123", False, "not configured"),
        ("telegram:123", True, ("telegram", "123")),
        ("slack:", False, "is not a Slack conversation id"),
        ("", False, "empty"),
        ("slack:D1", False, ("slack", "D1")),
        # DMs are bindings, not send targets; posting to one needs its D… id.
        ("slack:dm:U1", False, "is not a Slack conversation id"),
        ("slack:not-a-channel", False, "is not a Slack conversation id"),
        ("telegram:not-a-user-id", True, "is not a positive numeric Telegram user id"),
        ("discord:1", False, "unknown transport"),
    ],
)
def test_resolve_target(
    config: Config, config_both: Config, value: str, both: bool, expect
) -> None:
    chosen = config_both if both else config
    if isinstance(expect, tuple):
        assert chosen.resolve_target(value) == expect
    else:
        with pytest.raises(ValueError, match=expect):
            chosen.resolve_target(value)


def test_default_notify(enso_home: Paths, raw_config_both: dict) -> None:
    config, _, _ = parse_config(raw_config_both, enso_home)
    assert config is not None and config.default_notify() == ("slack", "C1")
    raw_config_both["transports"]["slack"]["notify"] = ""
    config, _, _ = parse_config(raw_config_both, enso_home)
    assert config is not None and config.default_notify() == ("telegram", "123")
    raw_config_both["transports"]["telegram"]["notify"] = ""
    config, _, _ = parse_config(raw_config_both, enso_home)
    assert config is not None and config.default_notify() is None


@pytest.mark.parametrize(
    "raw",
    [
        {"version": 1},
        {"version": 1, "workspaces": {"default": {"restricted": True}}, "transports": "invalid"},
    ],
)
def test_version_one_is_refused_once_without_parsing_legacy_fields(enso_home, raw):
    config, problems, warnings = parse_config(raw, enso_home)
    assert config is None and problems == [LEGACY_HOME_MESSAGE] and warnings == []
    write_config(enso_home, raw)
    before = enso_home.config.read_bytes()
    with pytest.raises(ConfigError) as refused:
        load_config(enso_home)
    assert refused.value.problems == [LEGACY_HOME_MESSAGE]
    result = CliRunner().invoke(app, ["config", "check", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["problems"] == [LEGACY_HOME_MESSAGE]
    assert enso_home.config.read_bytes() == before


def test_a_deeply_nested_document_is_rejected_once_like_any_other_bad_revision(
    enso_home: Paths, raw_config: dict, caplog: pytest.LogCaptureFixture
) -> None:
    """A document too deep for the JSON parser is a problem, not a ``RecursionError``."""
    write_config(enso_home, raw_config)
    good = load_config(enso_home)
    live = LiveConfig(good)
    enso_home.config.write_text("[" * 200_000)

    assert check_config(enso_home)[1] == [f"{enso_home.config} is nested too deeply"]
    with pytest.raises(ConfigError, match="nested too deeply"):
        load_config(enso_home)
    with caplog.at_level(logging.WARNING, logger="enso.config"):
        assert live.current() is good
        assert live.current() is good
    kept = [r.getMessage() for r in caplog.records if "last good configuration" in r.getMessage()]
    assert len(kept) == 1  # once per bad revision, not once per read

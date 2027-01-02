"""Read-only resolution for one new installation. No secret values in the plan."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import __version__, extensions, fleet, fleet_target, initialization
from .config import Paths, valid_workspace_name
from .transport_registry import TRANSPORTS

Data = dict[str, Any]
FIELDS = "template config chat workspaces extensions"
SHOPIFY = "shopify-coding@1"
THEME_CHECK = "shopify theme check --fail-level error"
CODING_WORKFLOWS = {"coding@1", "mobile@1", SHOPIFY}
BUILTINS = {"assistant@1", "coding@1", SHOPIFY}
WORKFLOWS = {"basic@1", "dev@1", *CODING_WORKFLOWS, "custom@1"}


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def obj(value: Any, fields: str = "") -> Data:
    if not isinstance(value, dict) or (fields and value.keys() - set(fields.split())):
        raise ValueError("expected an object with supported fields only: " + fields)
    return value


def unique(pairs: list[tuple[str, Any]]) -> Data:
    result: Data = {}
    for k, v in pairs:
        if k in result:
            raise ValueError("duplicate JSON key")
        result[k] = v
    return result


def read(path: Path) -> Data:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 131072:
        raise ValueError(f"missing, unsafe or oversized definition: {path.name}")
    raw = obj(json.loads(path.read_bytes(), object_pairs_hook=unique))
    if type(raw.get("version")) is not int or raw.pop("version") != 1:
        raise ValueError("expected version 1")
    return raw


def overlay(base: Data, changes: Data) -> Data:
    result = base.copy()
    for key, value in changes.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            result[key] = overlay(base[key], value)
        else:
            result[key] = value
    return result


def operator_root() -> Path:
    return Path.home() / ".config/enso"


def options(attached: bool) -> Data:
    if not attached:
        return {}
    fleet.inventory()
    path = fleet.directory() / "fleet.json"
    if not os.path.lexists(path):
        return {}
    data = obj(read(path), "defaults runtime")
    if data.get("runtime", __version__) != __version__:
        raise ValueError("fleet runtime differs from this CLI. Use the selected release.")
    return obj(data.get("defaults", {}), FIELDS + " destination")


def target(name: str, selected: Data, defaults: Data, attached: bool) -> fleet.Agent:
    dest = selected or obj(defaults.get("destination", {}), "provider ssh local")
    if not dest and not attached:
        dest = {"local": True}
    if len(dest) != 1:
        raise ValueError("choose one destination with --local, --ssh HOST or --provider exe.dev")
    if "local" in dest and dest["local"] is True:
        home = Paths.from_env().home.absolute()
        if attached and home.parent != Path.home():
            raise ValueError("fleet homes must be directly under the target user's home")
        return fleet.Agent(name, "local", home.name if attached else ".enso")
    if dest.get("provider") == "exe.dev":
        return fleet.Agent(name, name + ".exe.xyz", provider="exe.dev")
    if isinstance(dest.get("ssh"), str) and dest["ssh"] != "local":
        return fleet.Agent(name, dest["ssh"])
    raise ValueError("unsupported destination")


def ai(config: Data) -> Data:
    obj(config, "provider model effort timezone")
    provider = config.setdefault("provider", "claude")
    if provider not in ("claude", "codex"):
        raise ValueError("creation supports claude or codex")
    for item in initialization.provider_catalog()["providers"]:
        if item["id"] != provider:
            continue
        model = config.setdefault("model", item["default_model"])
        choices: list[str] = next((m["efforts"] for m in item["models"] if m["id"] == model), [])
        if (
            not choices
            or config.setdefault("effort", "high" if "high" in choices else choices[-1])
            not in choices
        ):
            raise ValueError("unknown AI model or effort for this provider")
        try:
            ZoneInfo(config.get("timezone", "UTC"))
        except ZoneInfoNotFoundError as exc:
            raise ValueError("unknown timezone") from exc
        return {k: config[k] for k in ("provider", "model", "effort")}
    raise ValueError("unknown AI provider")


def inputs(chat: Data) -> dict[str, str]:
    obj(chat, "transport owner notify botTokenRef appTokenRef")
    transport = chat.setdefault("transport", "slack")
    if transport not in TRANSPORTS:
        raise ValueError("choose slack or telegram")
    spec = TRANSPORTS[transport]
    result = {"bot_token": chat.setdefault("botTokenRef", transport + "-bot")}
    if transport == "slack":
        result["app_token"] = chat.setdefault("appTokenRef", "slack-app")
        pattern = r"[UW][A-Z0-9]+"
    else:
        if "appTokenRef" in chat:
            raise ValueError("Telegram does not use an app token")
        pattern = r"[1-9][0-9]*"
    if "owner" in chat and not re.fullmatch(pattern, chat["owner"]):
        raise ValueError("invalid chat owner")
    if "notify" in chat and not spec.canonical_target(chat["notify"]):
        raise ValueError("invalid notification destination")
    if not all(fleet.NAME.fullmatch(v) for v in result.values()) or len(
        set(result.values())
    ) != len(result):
        raise ValueError("use distinct lowercase secret references")
    return {k: "ENSO_CREATE_" + v.upper().replace("-", "_") for k, v in result.items()}


def projects(spec: Data) -> list[tuple[str, str, Data]]:
    return [
        (ws, key, project)
        for ws, w in spec["workspaces"].items()
        for key, project in w.get("projects", {}).items()
    ]


def validate_project(project: Data) -> None:
    obj(project, "name repository base workflow settings setup checks definition prompts")
    workflow = project.setdefault("workflow", "basic@1")
    if workflow not in WORKFLOWS:
        raise ValueError("unknown workflow")
    if workflow == SHOPIFY:
        project.setdefault("base", "main")
        project.setdefault("setup", "true")
        checks = obj(project.setdefault("checks", {}))
        if checks.setdefault("theme-check", THEME_CHECK) != THEME_CHECK:
            raise ValueError("shopify-coding requires the standard theme-check")
    if workflow == "custom@1":
        obj(project["definition"], "stages paths default_path hooks max_concurrency protect_tests")
        obj(project["prompts"])
    elif "definition" in project or "prompts" in project:
        raise ValueError("only custom@1 accepts definition and prompts")
    if "repository" in project or workflow in {"dev@1", *CODING_WORKFLOWS}:
        if not re.fullmatch(
            r"[A-Za-z0-9][\w.-]*/[A-Za-z0-9][\w.-]*", project.get("repository", ""), re.ASCII
        ):
            raise ValueError("expected repository owner/name")
        base = project.setdefault("base", "develop")
        if not re.fullmatch(r"[A-Za-z0-9][\w./-]*", base, re.ASCII) or ".." in base:
            raise ValueError("invalid project base")
    checks = obj(project.get("checks", {}))
    if not all(
        re.fullmatch("[a-z][a-z0-9-]*", k) and isinstance(v, str) and v.strip()
        for k, v in checks.items()
    ):
        raise ValueError("invalid check commands")
    if workflow == "dev@1" and set(checks) != {"lint", "tests"}:
        raise ValueError("dev@1 needs lint and tests checks")
    if workflow in CODING_WORKFLOWS and not checks:
        raise ValueError("coding projects need explicit build checks")
    if checks and workflow in {"basic@1", "custom@1"}:
        raise ValueError("use stage checks in a custom definition")
    if "base" in project and "repository" not in project:
        raise ValueError("base requires a repository")
    _settings(project, workflow)


def _shopify_settings(settings: Data) -> None:
    store = settings.get("shopifyStore", "")
    if not isinstance(store, str) or not re.fullmatch(
        r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.myshopify\.com)?", store
    ):
        raise ValueError(
            "settings.shopifyStore (SHOPIFY_FLAG_STORE) must identify one Shopify store"
        )
    settings["shopifyStore"] = store.split(".")[0] + ".myshopify.com"
    if settings.get("previewDatabase", "off") != "off":
        raise ValueError("Shopify themes share the live store and cannot isolate a database")
    for key, default in (("previewLimit", 5), ("themeLimit", 20)):
        value = settings.setdefault(key, default)
        if type(value) is not int or not 1 <= value <= 100:
            raise ValueError(f"{key} must be an integer from 1 to 100")
    if settings["themeLimit"] <= settings["previewLimit"]:
        raise ValueError("previewLimit must leave space for the live theme")
    for key in ("clientPreview", "githubConnected"):
        if type(settings.setdefault(key, False)) is not bool:
            raise ValueError(f"{key} must be a boolean")
    if settings.get("pickup") and not settings["githubConnected"]:
        raise ValueError("verify Shopify GitHub integration before enabling pickup")


def _settings(project: Data, workflow: str) -> None:
    settings = obj(
        project.get("settings", {}),
        "selection pickup activeTickets stageRuns signoff previewDatabase iosEvidence "
        "lore approvers channel"
        + (
            " shopifyStore previewLimit themeLimit clientPreview githubConnected"
            if workflow == SHOPIFY
            else ""
        ),
    )
    if settings and workflow not in CODING_WORKFLOWS:
        raise ValueError("coding settings require a coding workflow")
    for k, choices in {
        "selection": ["goals", "queue"],
        "signoff": ["material", "off", "always"],
        "previewDatabase": ["isolated", "off"],
        "iosEvidence": ["required"],
    }.items():
        if k in settings and settings[k] not in choices:
            raise ValueError(f"invalid {k}")
    if workflow == SHOPIFY:
        _shopify_settings(settings)
    if "iosEvidence" in settings and workflow != "mobile@1":
        raise ValueError("iosEvidence requires mobile@1")
    if type(settings.get("pickup", False)) is not bool:
        raise ValueError("pickup must be true or false")
    if "lore" in settings and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", settings["lore"]):
        raise ValueError("invalid Lore context")
    if (settings.get("pickup") or "selection" in settings) and not settings.get("lore"):
        raise ValueError("automatic selection needs a Lore context")
    if "approvers" in settings:
        ids = settings["approvers"]
        if (
            not isinstance(ids, list)
            or not ids
            or not all(re.fullmatch("[UW][A-Z0-9]+", x) for x in ids)
        ):
            raise ValueError("approvers must be Slack member IDs")
    for key in ("stageRuns", "activeTickets"):
        value = settings.get(key, 1)
        if type(value) is not int or value < 1:
            raise ValueError(f"invalid {key}")


def validate(spec: Data) -> None:
    obj(spec, "name " + FIELDS)
    ai(obj(spec.setdefault("config", {})))
    chat = obj(spec.setdefault("chat", {}))
    inputs(chat)
    workspaces = obj(spec.setdefault("workspaces", {}))
    workspaces.setdefault("default", {})
    channels: set[str] = set()
    for ws, w in workspaces.items():
        if not valid_workspace_name(ws):
            raise ValueError("invalid workspace")
        obj(w, "channels projects instructions")
        if not isinstance(w.get("channels", []), list) or not isinstance(
            w.get("instructions", ""), str
        ):
            raise ValueError("invalid workspace fields")
        for channel in w.get("channels", []):
            if (
                chat["transport"] != "slack"
                or not re.fullmatch("[CG][A-Z0-9]+", channel)
                or channel in channels
            ):
                raise ValueError("invalid or duplicate Slack channel")
            channels.add(channel)
        obj(w.get("projects", {}))
    keys: set[str] = set()
    for ws, key, project in projects(spec):
        fleet_target.scope(ws, key)
        if key in keys:
            raise ValueError("duplicate project key across workspaces")
        keys.add(key)
        if spec["template"] == SHOPIFY:
            project.setdefault("workflow", SHOPIFY)
        validate_project(project)
        if project["workflow"] in CODING_WORKFLOWS:
            bound = workspaces[ws].get("channels", [])
            if not bound or project.get("settings", {}).get("channel", bound[0]) not in bound:
                raise ValueError("coding requires a Slack channel bound to its own workspace")
    if spec["template"] in {"coding@1", SHOPIFY} and not keys:
        raise ValueError(f"{spec['template']} needs a project in workspaces.WORKSPACE.projects")
    obj(spec.setdefault("extensions", {}))


def packages(spec: Data, agent: fleet.Agent, attached: bool) -> dict[str, extensions.Package]:
    result = fleet.selected(agent) if attached else {}
    root = fleet.directory() if attached else operator_root()
    for name, setting in spec["extensions"].items():
        if not fleet.NAME.fullmatch(name):
            raise ValueError("invalid extension name")
        obj(setting, "workspace digest")
        package = extensions.inspect(root / "extensions" / name)
        if package.name != name or setting.get("digest", package.digest) != package.digest:
            raise ValueError("extension name or pinned digest mismatch")
        if "workspace" in setting and setting["workspace"] != package.manifest.get("workspace"):
            raise ValueError("extension workspace mismatch")
        result[name] = package
    occupied: set[tuple[str, str, str]] = set()
    from .creation_projects import validate_definition

    for ws, key, row in projects(spec):
        occupied.update((ws, "jobs", name) for name in validate_definition(ws, key, row))
    for package in result.values():
        if package.manifest.get("workspace", "default") not in spec["workspaces"]:
            raise ValueError("extension targets a missing workspace")
        for category in ("jobs", "skills"):
            for item in (package.root / category).glob("*"):
                target = (package.manifest["workspace"], category, item.name)
                if target in occupied:
                    raise ValueError("extension conflicts with a job or skill")
                occupied.add(target)
    return result


@dataclass
class Plan:
    agent: fleet.Agent
    attached: bool
    spec: Data
    packages: dict[str, extensions.Package]

    def preview(self) -> Data:
        from .creation_projects import script_version

        a = self.agent
        home = str(Paths.from_env().home.resolve()) if a.host == "local" else a.home
        return dict(
            version=1,
            name=a.name,
            host=a.host,
            home=home,
            provider=a.provider or None,
            fleet=str(fleet.directory().absolute()) if self.attached else None,
            runtime=__version__,
            template=self.spec["template"],
            config=self.spec["config"],
            chat={k: v for k, v in self.spec["chat"].items() if not k.endswith("Ref")},
            access="unattended provider tools for all bound conversations",
            required_env=list(inputs(self.spec["chat"]).values()),
            bindings={k: v.get("channels", []) for k, v in self.spec["workspaces"].items()},
            projects=[
                dict(
                    workspace=w,
                    key=k,
                    workflow=p["workflow"],
                    repository=p.get("repository"),
                    base=p.get("base"),
                    enabled=False,
                    bundle=script_version() if p["workflow"] in CODING_WORKFLOWS else None,
                    settings=p.get("settings", {}),
                    pickup=p.get("settings", {}).get("pickup", False),
                )
                for w, k, p in projects(self.spec)
            ],
            extensions={k: v.digest for k, v in self.packages.items()},
            definition=digest(self.spec),
            billable=bool(a.provider),
        )


def resolve(name: str, attached: bool, selected: Data, raw: Data, *, identity: str = "") -> Plan:
    defaults = options(attached)
    agent = target(name, selected, defaults, attached)
    obj(raw, "name " + FIELDS)
    if raw.get("name", name) != name:
        raise ValueError("agent name differs from definition")
    template = raw.get("template", defaults.get("template", "assistant@1"))
    base: Data = {}
    if not isinstance(template, str):
        raise ValueError("invalid template")
    if template == "shopify-coding":
        template = SHOPIFY
    if template not in BUILTINS:
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,47}@1", template):
            raise ValueError("invalid template")
        root = fleet.directory() if attached else operator_root()
        base = obj(read(root / "templates" / (template + ".json")), "config workspaces extensions")
    defaults.pop("destination", None)
    spec = overlay(overlay(base, defaults), raw)
    spec.update(name=name, template=template)
    validate(spec)
    if attached:
        agents = fleet.inventory()
        fleet.check_target(agents, agent)
        if name in agents and (
            not identity
            or (
                agents[name].identity != identity
                and not (agent.host == "local" and agents[name] == agent)
            )
        ):
            raise ValueError("agent name already enrolled")
    return Plan(agent, attached, spec, packages(spec, agent, attached))

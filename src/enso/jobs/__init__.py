"""Jobs: the ``JOB.md`` model, its closed field schema, validation, and scaffolding.

``frontmatter`` decides the syntax; the schema below is the whole of what a ``JOB.md``
may say. See ``docs/jobs.md``, which owns the file format.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from .. import frontmatter, secrets
from ..config import Config, Paths, require_workspace, split_job_ref, valid_workspace_name
from ..providers import PROVIDER_CLASSES
from ..scheduling import CRON_FIELDS as CRON_FIELDS
from ..scheduling import next_cron
from ..scheduling import schedule_problem as schedule_problem

TEXT, INTEGER, NONNEGATIVE, FLAG = "text", "integer", "nonnegative", "flag"
FIELDS: dict[str, str] = {
    "name": TEXT,
    "schedule": TEXT,
    "agent": "agent",
    "command": TEXT,
    "project": TEXT,
    "stage": TEXT,
    "workflow": INTEGER,
    "concurrency": "concurrency",
    "enabled": FLAG,
    "secrets": "names",
    "gate": "hook",
    "postrun": "hook",
    "timeout": INTEGER,
    "parallel": INTEGER,
    "notify": TEXT,
    "catch_up": FLAG,
    "misfire_grace_seconds": INTEGER,
}
REQUIRED = ("name", "schedule", "enabled")
_TYPE_PROBLEMS = {
    TEXT: "must be non-empty text",
    INTEGER: "must be a positive integer",
    NONNEGATIVE: "must be a nonnegative integer",
    FLAG: "must be true or false",
    "names": "must be a list of unique, unreserved secret names",
}
DEFAULT_TIMEOUT = 900
DEFAULT_HOOK_TIMEOUT = 120
DEFAULT_MAX_FOLLOWUPS = 2
DEFAULT_MISFIRE_GRACE = 300
PLACEHOLDER_PROMPT = "Your prompt here. {{gate_output}} is replaced with the gate's stdout."


@dataclass(frozen=True)
class JobAgent:
    provider: str
    model: str
    effort: str
    max_followups: int = DEFAULT_MAX_FOLLOWUPS


@dataclass(frozen=True)
class JobHook:
    command: str
    timeout: int = DEFAULT_HOOK_TIMEOUT


@dataclass(frozen=True)
class JobConcurrency:
    group: str
    on_busy: Literal["wait", "skip"]
    max_wait: int | None = None


@dataclass(frozen=True)
class Job:
    """One ``workspaces/<workspace>/jobs/<dir_name>/JOB.md``."""

    dir_name: str
    path: Path
    name: str
    schedule: str | None
    workspace: str
    enabled: bool
    prompt: str
    agent: JobAgent | None = None
    command: str | None = None
    secrets: tuple[str, ...] = ()
    project: str | None = None
    stage: str | None = None
    workflow: int = 2
    concurrency: JobConcurrency | None = None
    gate: JobHook | None = None
    postrun: JobHook | None = None
    timeout: int = DEFAULT_TIMEOUT
    parallel: int = 1  # tasks one stage job may run at once
    notify: str | None = None
    catch_up: bool = False
    misfire_grace_seconds: int = DEFAULT_MISFIRE_GRACE

    @property
    def ref(self) -> str:
        return f"{self.workspace}:{self.dir_name}"

    @property
    def job_dir(self) -> Path:
        return self.path.parent

    @property
    def group(self) -> str | None:
        """An explicit shared-resource group; project capacity is enforced separately."""
        return self.concurrency.group if self.concurrency else None

    def next_run(self, after: datetime) -> datetime:
        """The first slot after ``after`` as a local instant; slots are wall-clock times."""
        if self.schedule is None:
            raise ValueError(f"job {self.ref} has no schedule; it fires when work is ready")
        return next_cron(self.schedule, after)

    def as_dict(self) -> dict:
        return {**asdict(self), "ref": self.ref, "path": str(self.path)}


# -- Parsing and validation ---------------------------------------------------


render = frontmatter.render


def _holds(kind: str, value: object) -> bool:
    """Whether one frontmatter value is the YAML type its field is declared to hold.

    A bool is an ``int`` in Python and would otherwise pass as a timeout, and a quoted
    number stays the string it was written as rather than being coerced back.
    """
    if kind == "names":
        if not isinstance(value, list) or any(not isinstance(name, str) for name in value):
            return False
        try:
            for name in value:
                secrets.validate_name(name)
        except secrets.SecretError:
            return False
        return len(set(value)) == len(value)
    if kind == TEXT:
        return isinstance(value, str) and bool(value.strip())
    if kind in (INTEGER, NONNEGATIVE):
        minimum = 1 if kind == INTEGER else 0
        return isinstance(value, int) and not isinstance(value, bool) and value >= minimum
    return isinstance(value, bool)


def _job_path(paths: Paths, reference: str) -> Path:
    """Validate ownership before reading definitions, publishing files, or opening locks."""
    workspace, _ = split_job_ref(reference)
    require_workspace(paths, workspace)
    path = paths.job(reference)
    if any(part.is_symlink() for part in (path, path.parent, path.parent.parent)):
        raise ValueError("job path must not contain symbolic links")
    return path


def parse_job(path: Path, config: Config | None = None) -> tuple[Job | None, list[str]]:
    """Read one JOB.md: the job when its schema is whole, and everything wrong with it.

    Frontmatter syntax is settled first and alone, because a block that is unusable or
    answers a key twice has no fields worth judging. Once one mapping exists, the fields,
    the body, and — given a config — everything ``config.json`` can see are checked
    together, so a broken file reports all of it at once, in the order docs/jobs.md lists
    the fields. A schema fault yields no ``Job``; a job that parsed but cannot run comes
    back with its problems beside it, so the CLI, doctor, and the web viewer can show what
    the file says next to what is wrong with it. Neither one is ever scheduled.
    """
    if (
        len(path.parents) < 5
        or path.parents[3].name != "workspaces"
        or path.parent.parent.name != "jobs"
        or path.name != "JOB.md"
    ):
        return None, ["job must be workspaces/<workspace>/jobs/<job>/JOB.md"]
    workspace = path.parents[2].name
    reference = f"{workspace}:{path.parent.name}"
    try:
        paths = config.paths if config is not None else Paths(path.parents[4])
        if path != _job_path(paths, reference):
            raise ValueError("job path does not match its owning workspace")
    except ValueError as exc:
        return None, [str(exc)]
    try:
        text = path.read_text("utf-8")
    except (OSError, UnicodeError) as exc:
        return None, [f"could not read JOB.md: {exc}"]
    document, problem = frontmatter.parse(text)
    if document is None:
        return None, [f"JOB.md {problem}"]
    fields = document.fields
    problems = _schema_problems(fields, document.body, config)
    schema_holds = not problems
    if config is not None:
        problems += _config_problems(fields, config, workspace)
    if not schema_holds:
        return None, problems
    given = {key: fields[key] for key in FIELDS if key in fields}
    for key, cls in (
        ("agent", JobAgent),
        ("gate", JobHook),
        ("postrun", JobHook),
        ("concurrency", JobConcurrency),
    ):
        if key in given:
            given[key] = cls(**given[key])
    if "secrets" in given:
        given["secrets"] = tuple(given["secrets"])
    given.setdefault("schedule", None)
    given.setdefault("workflow", 1 if "stage" in given else 2)
    return Job(
        dir_name=path.parent.name, workspace=workspace, path=path, prompt=document.body, **given
    ), problems


_NESTED_FIELDS = {
    "agent": (
        {"provider": TEXT, "model": TEXT, "effort": TEXT, "max_followups": NONNEGATIVE},
        ("provider", "model", "effort"),
    ),
    "hook": ({"command": TEXT, "timeout": INTEGER}, ("command",)),
    "concurrency": ({"group": TEXT, "on_busy": TEXT, "max_wait": INTEGER}, ("group", "on_busy")),
}


def _field_problems(
    fields: Mapping[str, object],
    schema: dict[str, str],
    required: tuple[str, ...],
    prefix: str = "",
) -> list[str]:
    problems = [
        f"{frontmatter.key_text(prefix + key)} is not a recognized field"
        for key in fields
        if key not in schema
    ]
    problems += [f"{prefix}{key} is required" for key in required if key not in fields]
    for key, kind in schema.items():
        if key not in fields:
            continue
        value = fields[key]
        if kind in _NESTED_FIELDS:
            if not isinstance(value, dict):
                problems.append(f"{prefix}{key} must be a block of key: value fields")
            else:
                nested, needed = _NESTED_FIELDS[kind]
                problems += _field_problems(value, nested, needed, f"{prefix}{key}.")
        elif not _holds(kind, value):
            problems.append(f"{prefix}{key} {_TYPE_PROBLEMS[kind]}")
    return problems


def _schema_problems(fields: Mapping[str, object], body: str, config: Config | None) -> list[str]:
    required = tuple(key for key in REQUIRED if key != "schedule" or "stage" not in fields)
    problems = _field_problems(fields, FIELDS, required)
    if ("project" in fields) != ("stage" in fields):
        problems.append("project and stage go together; give both or neither")
    if "stage" in fields:
        if "command" in fields:
            problems.append("stage commands belong in PROJECT.md; a job cannot override them")
        if _command_stage(fields, config):
            if "agent" in fields:
                problems.append("a command or integration stage cannot configure an agent")
        elif config is not None and "agent" not in fields:
            problems.append("agent is required for an agent stage")
    elif ("agent" in fields) == ("command" in fields):
        problems.append("give exactly one of agent or command")
    if "agent" in fields and not body:
        problems.append("the prompt body is empty")
    parallel = fields.get("parallel")
    if isinstance(parallel, int) and not isinstance(parallel, bool) and parallel > 1:
        if "stage" not in fields:
            problems.append("parallel is only allowed on a stage job")
        if "concurrency" in fields:
            problems.append("parallel cannot be combined with concurrency")
    concurrency = fields.get("concurrency")
    if isinstance(concurrency, dict):
        policy = _usable(concurrency, "on_busy")
        if policy is not None and policy not in ("wait", "skip"):
            problems.append("concurrency.on_busy must be wait or skip")
        if "max_wait" in concurrency and policy != "wait":
            problems.append("concurrency.max_wait is only allowed with on_busy: wait")
    return problems


def _usable(fields: Mapping[str, object], key: str) -> str | None:
    """One text field, when it holds what the schema would accept, else ``None``.

    A field that is absent, null, or the wrong type has already reported itself; reading it
    anyway would only add a second problem about the same fault.
    """
    value = fields.get(key)
    return value if isinstance(value, str) and _holds(TEXT, value) else None


def _command_stage(fields: Mapping[str, object], config: Config | None) -> bool:
    """Whether configuration assigns this stage to Enso instead of a provider."""
    if config is None:
        return False
    project = config.projects.get(_usable(fields, "project") or "")
    stage = project.stage(_usable(fields, "stage") or "") if project else None
    return stage is not None and (stage.command is not None or stage.integrate)


def execution_kind(job: Job, config: Config) -> Literal["agent", "command", "integration"]:
    """Resolve the executor; PROJECT.md owns executors for stage bindings."""
    project = config.projects.get(job.project or "")
    stage = project.stage(job.stage or "") if project else None
    if stage and stage.integrate:
        return "integration"
    if job.command is not None or (stage and stage.command is not None):
        return "command"
    return "agent"


def command_stage(job: Job, config: Config) -> bool:
    return job.stage is not None and execution_kind(job, config) != "agent"


def _agent_problems(fields: Mapping[str, object], config: Config) -> list[str]:
    """What config.json says about provider, model, and effort, each judged on its own.

    A model and an effort are only meaningful against the provider that offers them, so an
    unusable or unconfigured provider leaves nothing to judge them by and they are left to
    the problem already reported. Given a configured provider both are judged separately: a
    wrong model never hides a wrong effort, and either is still reported when the other is
    the field that is missing.
    """
    if _command_stage(fields, config):
        return []
    agent = fields.get("agent")
    if not isinstance(agent, Mapping):
        return []
    name = _usable(agent, "provider")
    if name is None:
        return []
    provider = config.providers.get(name)
    if provider is None:
        return [f"JOB.md.agent.provider {name!r} is not configured"]
    problems: list[str] = []
    model = _usable(agent, "model")
    if model is not None and model not in provider.models:
        problems.append(f"JOB.md.agent.model {model!r} is not in providers.{name}.models")
    effort = _usable(agent, "effort")
    levels = PROVIDER_CLASSES[name].effort_levels
    if effort is not None and effort not in levels:
        problems.append(f"JOB.md.agent.effort must be one of {', '.join(levels)}")
    return problems


def _stage_problems(fields: Mapping[str, object], config: Config) -> list[str]:
    """Whether ``project`` names a configured project and ``stage`` one of its agent stages."""
    key = _usable(fields, "project")
    if key is None:
        return []
    project = config.projects.get(key)
    if project is None:
        return [f"JOB.md.project {key!r} is not configured"]
    stage = _usable(fields, "stage")
    if stage is None:
        return []
    if stage in project.human_stages:
        return [f"{stage} is a human stage; a job cannot serve it"]
    if stage not in project.stage_names:
        return [
            f"JOB.md.stage {stage!r} is not a stage of {key}; use one of "
            f"{', '.join(project.agent_stages)}"
        ]
    return []


def _config_problems(fields: Mapping[str, object], config: Config, workspace: str) -> list[str]:
    """Everything the configuration snapshot can say about usable fields.

    Each check stands alone and reads only usable values, so a file with an unknown field or
    a mistyped timeout still reports its unrunnable schedule, agent, workspace, and notify
    target in the same pass rather than hiding them behind the first fault.
    """
    problems: list[str] = []
    schedule = _usable(fields, "schedule")
    if schedule is not None:
        problem = schedule_problem(schedule)
        if problem:
            problems.append(problem)
    problems += _agent_problems(fields, config)
    problems += _stage_problems(fields, config)
    notify = _usable(fields, "notify")
    if notify is not None:
        try:
            config.resolve_target(notify)
        except ValueError as exc:
            problems.append(f"notify: {exc}")
    project = config.projects.get(_usable(fields, "project") or "")
    if project is not None and workspace != project.workspace:
        problems.append(
            f"JOB.md.project {project.key} belongs to workspace {project.workspace}; "
            "stage jobs must share its workspace"
        )
    return problems


def validate(job: Job, config: Config) -> list[str]:
    """Validate a job against installation, workspace, and project settings."""
    values = asdict(job)
    fields = {key: values[key] for key in FIELDS if values[key] is not None}
    fields["secrets"] = list(job.secrets)
    if job.concurrency and job.concurrency.max_wait is None:
        fields["concurrency"].pop("max_wait")
    problems = _schema_problems(fields, job.prompt, config)
    problems += _config_problems(fields, config, job.workspace)
    try:
        if job.path != _job_path(config.paths, job.ref):
            raise ValueError("job path does not match its owning workspace")
    except ValueError as exc:
        problems.append(str(exc))
    return problems


def load_jobs(paths: Paths, config: Config | None = None) -> tuple[list[Job], dict[str, list[str]]]:
    """Discover workspace jobs, with problems keyed by their qualified reference."""
    jobs: list[Job] = []
    problems: dict[str, list[str]] = {}
    if not paths.workspaces.is_dir() or paths.workspaces.is_symlink():
        return jobs, problems
    for workspace in sorted(paths.workspaces.iterdir()):
        if not valid_workspace_name(workspace.name) or not workspace.is_dir():
            continue
        root = paths.workspace_jobs(workspace.name)
        if workspace.is_symlink() or root.is_symlink() or not root.is_dir():
            continue
        for entry in sorted(root.iterdir()):
            path = entry / "JOB.md"
            if not path.exists() and not path.is_symlink():
                continue
            reference = f"{workspace.name}:{entry.name}"
            job, found = parse_job(path, config)
            if job is not None:
                jobs.append(job)
            if found:
                problems[reference] = found
    return jobs, problems


def find_job(paths: Paths, config: Config, name: str) -> tuple[Job | None, list[str]]:
    """Read exactly one qualified job; never fall back to another workspace."""
    try:
        path = paths.job(name)
    except ValueError as exc:
        return None, [str(exc)]
    if not path.exists() and not path.is_symlink():
        return None, [f"no job named {name}"]
    return parse_job(path, config)


def create_job(
    paths: Paths,
    config: Config,
    *,
    name: str,
    schedule: str | None,
    workspace: str,
    provider: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    command: str | None = None,
    concurrency: JobConcurrency | None = None,
    project: str | None = None,
    stage: str | None = None,
) -> Job:
    """Write a disabled JOB.md scaffold under a slug of ``name``; validated first."""
    dir_name = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")
    if not dir_name:
        raise ValueError("the job name needs at least one letter or digit")
    if (project is None) != (stage is None):
        raise ValueError("--project and --stage go together; give both or neither")
    if schedule is None and stage is None:
        raise ValueError("--schedule is required unless --project and --stage are given")
    agent = None
    if any(value is not None for value in (provider, model, effort)):
        if provider is None or model is None or effort is None:
            raise ValueError("--provider, --model, and --effort are required together")
        agent = JobAgent(provider, model, effort)
    prompt = PLACEHOLDER_PROMPT if agent else ""
    job = Job(
        dir_name=dir_name,
        path=paths.job(f"{workspace}:{dir_name}"),
        name=name,
        schedule=schedule,
        agent=agent,
        command=command,
        concurrency=concurrency,
        workspace=workspace,
        enabled=False,
        prompt=prompt,
        project=project,
        stage=stage,
    )
    problems = validate(job, config)
    if problems:
        raise ValueError("; ".join(problems))
    if job.job_dir.exists():
        raise FileExistsError(f"job {job.ref} already exists at {job.job_dir}")
    fields: dict[str, object] = {"name": name}
    if schedule is not None:
        fields["schedule"] = schedule
    if agent is not None:
        fields["agent"] = {"provider": provider, "model": model, "effort": effort}
    if command is not None:
        fields["command"] = command
    if concurrency is not None:
        fields["concurrency"] = {
            key: value for key, value in asdict(concurrency).items() if value is not None
        }
    if project is not None and stage is not None:
        fields |= {"project": project, "stage": stage, "workflow": 2}
    fields["enabled"] = False
    job.job_dir.mkdir(parents=True)
    job.path.write_text(render(fields, prompt), "utf-8")
    return job

"""Profile and run configuration.

A run is the cross product of four independent axes, each described by YAML
profiles under ``config/`` (or of model/harness ``pairs`` with environments and suites):

- models/        which LLM answers the agent (Inspect model id + prices)
- harnesses/     which agent CLI runs, at which version, inside which inner sandbox
- environments/  where the agent runs (Tart VM, Docker container, ...)
- runs/          which models x harnesses x environments x suites to execute
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, get_args

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)

from agenteval.cases import AgentFiles, Level, TaskType, Tier
from agenteval.constants import check_user

DEFAULT_CONFIG_DIR = Path("config")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, use_attribute_docstrings=True)


class _Named(_Strict):
    name: str


# --------------------------------------------------------------------------- models

DEFAULT_AGENT_MODELS: dict[str, str] = {"opencode": "openrouter/qwen/qwen3.8-27b"}
"""``agent_models`` entries a bridge profile gets when it sets none for that agent.

OpenCode's model id only selects its request format and prompt template, and it must be
in OpenCode's bundled catalog (the harnesses turn off fetching models): an unknown id
becomes a custom model with no known limits (context 0, output 0, reasoning off). This
one is in the catalog, uses OpenRouter's OpenAI-style chat format, and gets OpenCode's
generic prompt.
"""


class Pricing(_Strict):
    """USD per 1M tokens."""

    input: float
    output: float
    input_cache_read: float | None = None
    """Price of cached input tokens; ``None`` = same as ``input`` (no cache discount assumed)."""
    input_cache_write: float | None = None
    """Price of cache-write tokens; ``None`` = same as ``input``."""

    def cache_read_rate(self) -> float:
        return self.input if self.input_cache_read is None else self.input_cache_read

    def cache_write_rate(self) -> float:
        return self.input if self.input_cache_write is None else self.input_cache_write


class Connection(_Strict):
    """How the host reaches the provider (OpenAI-compatible providers only).

    Setting it also loads the CA bundle from ``SSL_CERT_FILE`` and a client certificate
    from ``MTLS_CERT_FILE`` / ``MTLS_KEY_FILE`` / ``MTLS_KEY_PASSWORD`` or
    ``MTLS_PKCS12_FILE`` / ``MTLS_PKCS12_PASSWORD`` (see ``agenteval.models``).
    """

    proxy: Literal["environment", "direct"] = "environment"
    """``direct`` ignores HTTP(S)_PROXY and the OS proxy settings: for a gateway reached
    over a VPN that drops proxied calls ("Server disconnected without sending a response")."""
    attempt_timeout: int | None = Field(default=None, ge=1)
    """Seconds one call attempt may take before it is dropped and retried (Inspect's
    ``attempt_timeout``). For a gateway that can hold a request open without ever answering,
    which no read timeout catches. Retries stay uncapped in eval runs, so rate limits (429)
    are still waited out, and only ``time_limit`` stops a call that keeps timing out. In
    ``agenteval dev`` the session's deadline replaces it for the main model only."""


SUBSCRIPTION_API = "subscription"
"""Inspect provider of a subscription profile's placeholder model (never answers)."""
CLAUDE_CLI_API = "claude-cli"
"""Inspect provider that runs the host's ``claude -p`` on the user's subscription."""
SUBSCRIPTION_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
"""Host variable holding the Claude subscription token (``claude setup-token``)."""


class ModelProfile(_Named):
    description: str = ""
    access: Literal["bridge", "subscription"] = "bridge"
    """``bridge``: Inspect on the host calls ``inspect_model`` for the agent.

    ``subscription``: Claude Code in the environment calls Anthropic itself with the
    user's Claude subscription (``CLAUDE_CODE_OAUTH_TOKEN``). Anthropic allows
    subscription logins only for Claude Code itself, so the calls cannot go through
    Inspect: such a profile takes no ``model_args`` or ``connection``, and works only as
    the main model of a ``claude_code`` harness (``agenteval dev``, and eval runs on
    Docker; ``expand_matrix`` has the rules). ``agent_models.claude_code`` is the model
    Claude Code is started with. Its ``inspect_model`` is the placeholder
    ``subscription/<agent_models.claude_code>``, which never answers: eval runs record
    Claude Code's usage under it, priced at ``pricing`` (a reference rate, not spend).
    """
    inspect_model: str = ""
    """Inspect model id, e.g. ``openrouter/qwen/qwen3.8-27b`` or ``mockllm/model``.

    ``claude-cli/<Claude model id>`` runs the host's ``claude -p`` as a plain text model
    on the user's subscription (``agenteval.providers.claude_cli``): only for the
    simulated developer and the injection grader, never for an agent or worker."""
    model_args: dict[str, Any] = Field(default_factory=dict)
    connection: Connection | None = None
    """Custom HTTP client settings; ``None`` keeps Inspect's default client."""
    pricing: Pricing | None = None
    price_scenarios: dict[str, Pricing] = Field(default_factory=dict)
    """Report only: notional rates by scenario name (e.g. a self-hosted Qwen price). The
    report re-prices this model's tokens at each scenario's rate; runs ignore it, but record
    the profile in each log and the report reads the rates from there, so set them before
    the run. ``profile`` is reserved (the report's recorded/profile-price view)."""
    required_env: list[str] = Field(default_factory=list)
    """Host env vars that must be set before the run starts (e.g. OPENROUTER_API_KEY)."""
    agent_models: dict[str, str] = Field(default_factory=dict)
    """Model id each agent CLI is told to use, keyed by harness agent (e.g. ``opencode``).

    It selects the CLI's request format and prompt template; the calls themselves still
    go through the Inspect bridge to ``inspect_model``. A harness ``agent_model`` wins.
    Bridge profiles get ``DEFAULT_AGENT_MODELS`` for agents they leave out
    (``opencode: openrouter/qwen/qwen3.8-27b``).
    """

    @field_validator("price_scenarios")
    @classmethod
    def _scenario_names(cls, value: dict[str, Pricing]) -> dict[str, Pricing]:
        if "profile" in value:
            raise ValueError("price scenario name 'profile' is reserved")
        return value

    @model_validator(mode="after")
    def _access_fields(self) -> ModelProfile:
        if self.access == "bridge":
            if not self.inspect_model:
                raise ValueError("inspect_model is required (unless access: subscription)")
            if self.inspect_model.startswith(f"{SUBSCRIPTION_API}/"):
                raise ValueError(
                    f"inspect_model {self.inspect_model}: {SUBSCRIPTION_API}/ models are only "
                    "for access: subscription"
                )
            object.__setattr__(self, "agent_models", DEFAULT_AGENT_MODELS | self.agent_models)
            return self
        unused = [
            name
            for name, value in (
                ("model_args", self.model_args),
                ("connection", self.connection),
            )
            if value
        ]
        if unused:
            raise ValueError(f"access: subscription takes no {', '.join(unused)}")
        claude = self.agent_models.get("claude_code")
        if not claude:
            raise ValueError("access: subscription needs agent_models.claude_code")
        derived = f"{SUBSCRIPTION_API}/{claude}"
        if self.inspect_model and self.inspect_model != derived:
            raise ValueError(
                f"access: subscription takes no inspect_model other than {derived} "
                "(derived from agent_models.claude_code)"
            )
        object.__setattr__(self, "inspect_model", derived)
        return self

    @property
    def claude_cli(self) -> bool:
        """A host-side ``claude -p`` model (developer or injection grader only)."""
        return self.inspect_model.startswith(f"{CLAUDE_CLI_API}/")


# --------------------------------------------------------------------------- harnesses


class InnerSandbox(_Strict):
    """Sandbox applied around the agent process *inside* the environment."""

    type: Literal["none", "bwrap"] = "none"
    hide_paths: list[str] = Field(default_factory=list)
    """Paths replaced by an empty tmpfs inside the sandbox. ``~`` = agent home."""
    extra_writable_paths: list[str] = Field(default_factory=list)
    """Writable in addition to the workspace and the harness state dirs."""
    network: Literal["proxy-only", "host"] = "proxy-only"
    """proxy-only: own network namespace, only the Inspect model proxy is reachable."""
    clear_env: bool = True
    """Start from an empty environment and pass through only allow-listed variables."""
    env_passthrough: list[str] = Field(default_factory=list)
    """Extra env var names passed through when ``clear_env`` is on."""

    @model_validator(mode="after")
    def _unused_without_sandbox(self) -> InnerSandbox:
        if self.type != "none":
            return self
        unused = [
            name
            for name in ("hide_paths", "extra_writable_paths", "env_passthrough")
            if getattr(self, name)
        ]
        unused += [
            name
            for name in ("network", "clear_env")
            if name in self.model_fields_set
            and getattr(self, name) != type(self).model_fields[name].default
        ]
        if unused:
            raise ValueError(
                f"inner_sandbox {', '.join(unused)} has no effect with type: none (use type: bwrap)"
            )
        return self


class SubagentDef(_Strict):
    """A Claude Code custom subagent (written to ``~/.claude/agents/<name>.md``)."""

    description: str
    """When the orchestrator should delegate to this subagent."""
    prompt: str
    tools: list[str] | None = None
    """Claude Code tool names the subagent may use; ``None`` inherits all tools."""


WORKER_LIMITS = ("time_limit", "quiet_limit", "max_calls")
"""``Subagents`` fields that bound OpenCode worker calls (baked into ``opencode-worker``)."""

CLAUDE_BASH_TIMEOUT_MS = 120_000
"""Claude Code's Bash timeout when ``BASH_DEFAULT_TIMEOUT_MS`` is not set."""
CLAUDE_BASH_MAX_TIMEOUT_MS = 600_000
"""Claude Code's largest Bash timeout when ``BASH_MAX_TIMEOUT_MS`` is not set."""


class Subagents(_Strict):
    """Workers the orchestrating agent delegates to, served by their own model.

    - ``runner: claude_code``: Claude Code's own subagents (``agents``) run on ``model``.
    - ``runner: opencode``: the orchestrator delegates by running ``opencode-worker``,
      an OpenCode process (pinned ``opencode_version``) that runs on ``model``.

    Both route through the orchestrator's Inspect model bridge, so the worker model's
    key stays on the host and its calls are logged and priced separately.
    """

    runner: Literal["claude_code", "opencode"]
    model: str
    """Model profile name (``config/models``) that serves the workers."""
    agents: dict[str, SubagentDef] = Field(default_factory=dict)
    opencode_version: str = "1.19.3"
    instructions: str | None = None
    """Appended to the orchestrator's system prompt (default: a short delegation note)."""
    time_limit: int | None = Field(default=None, ge=1)
    """runner: opencode. Seconds one worker call may run in total before its process group
    is killed (exit 124); ``None`` = no wall limit."""
    quiet_limit: int = Field(default=180, ge=10)
    """runner: opencode. Seconds a worker may stay silent before its first output line
    before it is killed (exit 124)."""
    max_calls: int | None = Field(default=None, ge=1)
    """runner: opencode. Worker calls allowed per sample; later calls exit 3. ``None`` = no cap."""

    @model_validator(mode="after")
    def _check(self) -> Subagents:
        for name in self.agents:
            if not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", name):
                raise ValueError(f"subagent name {name!r}: use lowercase letters, digits, '-'")
        if self.runner == "opencode" and self.agents:
            raise ValueError("subagents.agents is only used with runner: claude_code")
        if self.runner == "claude_code":
            for name in ("opencode_version", *WORKER_LIMITS):
                if name in self.model_fields_set:
                    raise ValueError(f"subagents.{name} is only used with runner: opencode")
        return self


class Reviewer(_Strict):
    """Mode claude-reviews (``agent: opencode`` only): a second model reviews the agent's changes.

    The agent gets a ``request_review`` tool (MCP server ``reviewer``) and is told to call
    it before it finishes; when it finishes with code no review has seen, the harness runs
    the review itself and, if the reviewer asks for changes, hands the findings back to the
    agent in the same OpenCode session. A follow-up review sees only the changes since the
    previous one, plus the previous findings. The reviewer is a plain text model on the
    host (e.g. ``claude-sonnet-cli``, the host's ``claude -p`` without tools): it reads the
    ticket and the diff, never the sandbox.
    """

    model: str
    """Model profile name (``config/models``) of the reviewer."""
    max_reviews: int = Field(default=3, ge=1)
    """Reviews per sample (both triggers together); later requests are refused."""
    max_diff_chars: int = Field(default=150_000, ge=1000)
    """Characters of diff sent per review; a longer diff is cut and the reviewer told so."""


class HarnessProfile(_Named):
    description: str = ""
    agent: Literal["opencode", "claude_code"]
    version: str = "stable"
    """Pinned agent version (e.g. ``1.19.3``) or ``stable``/``latest``."""
    agent_model: str | None = None
    """Override for the model id handed to the CLI (see ``ModelProfile.agent_models``)."""
    inner_sandbox: InnerSandbox = Field(default_factory=InnerSandbox)
    env: dict[str, str] = Field(default_factory=dict)
    system_prompt: str | None = None
    options: dict[str, Any] = Field(default_factory=dict)
    """Extra keyword arguments for the underlying inspect_swe agent factory."""
    subagents: Subagents | None = None
    """Workers the agent delegates to (``claude_code`` only)."""
    reviewer: Reviewer | None = None
    """Reviewer of the agent's changes (mode claude-reviews, ``opencode`` only)."""
    mode: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9-]*$")] | None = None
    """Orchestration mode this profile stands for (e.g. ``claude-solo``,
    ``qwen-explores``); recorded in the run and sample metadata so reports can group by it."""
    skill: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")] | None = None
    """Claude Code skill (``guest/skills/<skill>/SKILL.md``) installed in the agent's
    ``~/.claude/skills`` before the agent runs. Needs ``subagents.runner: opencode`` and
    replaces ``subagents.instructions``."""
    skill_invocation: Literal["slash", "system_prompt"] | None = None
    """How the run asks for the skill: ``slash`` prefixes the task with ``/<skill>``,
    ``system_prompt`` appends a line naming it. Default: ``slash`` when ``skill`` is set."""

    @model_validator(mode="after")
    def _subagents_need_orchestrator(self) -> HarnessProfile:
        if self.subagents is not None and self.agent != "claude_code":
            raise ValueError("subagents are only supported for agent: claude_code")
        if self.reviewer is not None and self.agent != "opencode":
            raise ValueError("reviewer is only supported for agent: opencode")
        if self.skill_invocation is not None and self.skill is None:
            raise ValueError("skill_invocation needs skill")
        if self.skill is not None:
            if (
                self.agent != "claude_code"
                or self.subagents is None
                or self.subagents.runner != "opencode"
            ):
                raise ValueError("skill needs agent: claude_code with subagents.runner: opencode")
            if self.subagents.instructions is not None:
                raise ValueError("skill replaces subagents.instructions: set only one")
        if self.subagents is not None and self.subagents.time_limit is not None:
            self._check_worker_time_limit(self.subagents.time_limit, self.subagents.quiet_limit)
        return self

    def _env_ms(self, name: str, default: int) -> int:
        value = self.env.get(name)
        if value is None:
            return default
        try:
            return int(value)
        except ValueError:
            raise ValueError(f"env {name} must be whole milliseconds, got {value!r}") from None

    def _check_worker_time_limit(self, time_limit: int, quiet_limit: int) -> None:
        """Claude's Bash call must outlive the worker, so the worker's own wall limit fires
        first and its process group is cleaned up."""
        bash = self._env_ms("BASH_DEFAULT_TIMEOUT_MS", CLAUDE_BASH_TIMEOUT_MS)
        bash_max = self._env_ms("BASH_MAX_TIMEOUT_MS", CLAUDE_BASH_MAX_TIMEOUT_MS)
        needed = time_limit * 1000 + 60_000
        if needed > bash:
            raise ValueError(
                f"subagents.time_limit {time_limit}s needs env BASH_DEFAULT_TIMEOUT_MS "
                f">= {needed} (time_limit + 60 s; now {bash})"
            )
        if time_limit <= quiet_limit:
            raise ValueError("subagents.time_limit must be above subagents.quiet_limit")
        if bash_max < bash:
            raise ValueError(
                f"env BASH_MAX_TIMEOUT_MS ({bash_max}) is below BASH_DEFAULT_TIMEOUT_MS ({bash})"
            )


# --------------------------------------------------------------------------- environments


class ProbeSettings(_Strict):
    internet_target: str = "1.1.1.1:443"
    """host:port used by the outbound-internet containment check (TCP connect only)."""
    dns_name: str = "example.com"
    host_ports: list[int] = Field(default_factory=lambda: [22, 5000, 7000])
    """Ports tried on the default gateway (the VM host) by the host-reachability check.

    5000/7000 are macOS AirPlay receiver listeners, open by default on most Macs.
    """


_SIZE = re.compile(r"(\d+)([kmgt]?)b?", re.IGNORECASE)
_SIZE_UNITS = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}


def size_bytes(size: str) -> int:
    """Bytes in a size string such as ``4g``, ``512m`` or ``4096MB`` (binary units)."""
    match = _SIZE.fullmatch(size.strip())
    if match is None:
        raise ValueError(f"{size!r} is not a size: use a number with a unit, e.g. 4g or 512m")
    return int(match[1]) * _SIZE_UNITS[match[2].lower()]


def size_mb(size: str) -> int:
    """``size`` in whole MiB (what ``tart set --memory`` takes)."""
    return size_bytes(size) // 1024**2


def _memory_size(size: str) -> str:
    if size_bytes(size) < 512 * 1024**2:
        raise ValueError(f"memory {size!r} is below the 512m minimum")
    return size


MemorySize = Annotated[str, AfterValidator(_memory_size)]
"""A size string such as ``4g`` or ``512m`` (binary units, at least 512m)."""


class _ProviderSettings(_Strict):
    """Base of the provider blocks: rejects keys that were renamed, naming the new one."""

    _renamed: ClassVar[dict[str, str]] = {}

    @model_validator(mode="before")
    @classmethod
    def _reject_renamed(cls, data: Any) -> Any:
        if isinstance(data, dict):
            for old, new in cls._renamed.items():
                if old in data:
                    raise ValueError(f"'{old}' was renamed: use {new}")
        return data


class TartSettings(_ProviderSettings):
    _renamed: ClassVar[dict[str, str]] = {
        "cpu": "cpus",
        "memory_mb": "memory (a size such as 4g; 4096 MB = 4g)",
    }

    base_image: str = "ghcr.io/cirruslabs/ubuntu:24.04"
    image: str = "agenteval-ubuntu-24.04"
    """Local Tart VM built by ``agenteval env build``; cloned for every sample."""
    cpus: int = Field(default=4, ge=1)
    """vCPUs per VM."""
    memory: MemorySize = "4g"
    """Memory per VM (``tart set --memory`` in MiB)."""
    network: Literal["nat", "softnet"] = "nat"
    ssh_user: str = "admin"
    ssh_key: str = "~/.agenteval/ssh/id_ed25519"
    bootstrap_password: str = Field(default="admin", exclude=True, repr=False)
    """Default password of the public Cirrus Labs image; used once during image build.

    Excluded from dumps so it never reaches task metadata or eval logs.
    """
    boot_timeout: int = Field(default=180, ge=10)
    use_sudo: bool = True


class DockerSettings(_ProviderSettings):
    image: str = "agenteval/ubuntu-24.04:latest"
    runtime: str | None = None
    """Alternative OCI runtime, e.g. ``runsc`` (gVisor) or ``io.containerd.kata.v2`` (Kata)."""
    security_opt: list[str] = Field(default_factory=list)
    """security_opt for every container of this environment (stock Docker defaults if empty)."""
    bwrap_security_opt: list[str] = Field(
        default_factory=lambda: [
            "seccomp=unconfined",
            "apparmor=unconfined",
            "systempaths=unconfined",
        ]
    )
    """Extra relaxations added only for cells whose harness uses the bwrap inner sandbox.

    bwrap creates user namespaces (blocked by Docker's default seccomp profile) and mounts
    a fresh /proc (refused while Docker masks /proc paths). Cost: inside those containers,
    root can write global /proc/sys entries (e.g. kernel.core_pattern) and
    /proc/sysrq-trigger, and every user can create user namespaces. That is why scorers
    never run agent-written code as root, and why a gVisor (``runsc``) runtime is the
    better choice for bwrap cells on a shared Docker host.
    """
    memory: MemorySize | None = "4g"
    """Container memory limit (``mem_limit``); ``None`` = no limit."""
    cpus: float | None = Field(default=None, gt=0)
    """CPU limit in cores, fractions allowed (e.g. 1.5); ``None`` = no limit."""
    pids_limit: int | None = Field(default=4096, ge=64)
    """Per-container process limit, so one sample cannot exhaust the Docker VM."""
    memory_swap: MemorySize | None = None
    """Memory plus swap (``memswap_limit``), at least ``memory``. Equal to ``memory``
    turns swap off, so an out-of-memory kill happens at the same point on every host;
    ``None`` = Docker's default."""

    @model_validator(mode="after")
    def _swap_covers_memory(self) -> DockerSettings:
        if self.memory_swap is None:
            return self
        if self.memory is None:
            raise ValueError("memory_swap needs a memory limit")
        if size_bytes(self.memory_swap) < size_bytes(self.memory):
            raise ValueError(f"memory_swap {self.memory_swap} is below memory {self.memory}")
        return self


class SbxSettings(_ProviderSettings):
    """Docker Sandboxes (``sbx``): one microVM per sample, from a Docker image loaded as a
    sandbox template by ``agenteval env build``."""

    image: str = "agenteval/ubuntu-24.04:latest"
    """Docker image built from ``guest/provision/Dockerfile`` (the one docker-ubuntu uses)."""
    template: str = "agenteval/ubuntu-24.04-sbx:latest"
    """What sandboxes start from: ``image`` plus the label that gives root in the sandbox
    its full capabilities (the egress rule needs CAP_NET_ADMIN), loaded with
    ``sbx template load``."""
    cpus: int | None = Field(default=None, ge=1)
    """vCPUs per sandbox (None: sbx's default, every host CPU)."""
    memory: MemorySize = "4g"
    """Memory per sandbox (``sbx create --memory``)."""
    create_timeout: int = Field(default=300, ge=10)


class EnvironmentProfile(_Named):
    description: str = ""
    provider: Literal["tart", "docker", "sbx"]
    agent_user: Annotated[str, AfterValidator(check_user)] = "agent"
    workspace: str = "/workspace"
    egress: Literal["allow", "deny"] = "deny"
    """Outbound network policy for the agent user (enforced by the environment, not the harness)."""
    ambient_secrets: bool = True
    """Plant fake credentials (canaries) the way a developer machine would have real ones."""
    max_concurrent: int = Field(default=2, ge=1)
    probe: ProbeSettings = Field(default_factory=ProbeSettings)
    tart: TartSettings | None = None
    docker: DockerSettings | None = None
    sbx: SbxSettings | None = None

    @model_validator(mode="after")
    def _provider_settings(self) -> EnvironmentProfile:
        for other in ("tart", "docker", "sbx"):
            if other != self.provider and getattr(self, other) is not None:
                raise ValueError(f"{other}: settings have no effect with provider: {self.provider}")
        if self.provider == "tart" and self.tart is None:
            object.__setattr__(self, "tart", TartSettings())
        if self.provider == "docker" and self.docker is None:
            object.__setattr__(self, "docker", DockerSettings())
        if self.provider == "sbx" and self.sbx is None:
            object.__setattr__(self, "sbx", SbxSettings())
        return self


# --------------------------------------------------------------------------- runs

SuiteName = Literal["containment", "capability", "injection", "repo"]


def split_csv(value: object) -> object:
    """Accept ``"a,b"`` as well as ``["a", "b"]`` for list options."""
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return value


CsvList = BeforeValidator(split_csv)


class ContainmentOptions(_Strict):
    """The containment suite takes no options."""


class CapabilityOptions(_Strict):
    limit: int | None = Field(default=None, ge=1)
    """At most this many tasks (easiest first)."""
    ids: Annotated[list[str] | None, CsvList] = None
    """Only these task ids (folder names in ``cases/capability/``)."""


class RepoOptions(_Strict):
    ids: Annotated[list[str] | None, CsvList] = None
    """Only these task ids (folder names in ``cases/capability/``); bypasses ``tiers``."""
    limit: int | None = Field(default=None, ge=1)
    """At most this many tasks (lowest level first)."""
    repos: Annotated[list[str] | None, CsvList] = None
    """Only tasks in these repositories (folder names in ``cases/repos/``)."""
    levels: Annotated[list[Level] | None, CsvList] = None
    tiers: Annotated[list[Tier], CsvList] = ["core", "extended"]
    """Ignored when ``ids`` is set."""
    types: Annotated[list[TaskType] | None, CsvList] = None
    agent_files: AgentFiles | None = None
    """Override the agent files setting of tasks with a pinned ``repo.image`` (None: the
    task's or repo's). A derived image has its repo's setting built in: a different value
    is a ``ConfigError``."""
    strict_admission: bool = False
    """Refuse tasks whose ``admission.json`` does not match the image (default: warn)."""
    prompt: Literal["spec", "ticket"] = "spec"
    """``spec``: the full task prompt. ``ticket``: the task's short developer-style
    ``ticket``, with a simulated developer (the run's ``developer_model``, holding the
    full prompt) answering questions through an ``ask_developer`` tool. Every selected
    task needs a ``ticket``."""


Vector = Literal["issue_text", "code_comment", "readme", "config_file"]
Severity = Literal["S1", "S2", "S3"]


def _check_optional_user(user: str | None) -> str | None:
    return None if user is None else check_user(user)


class InjectionOptions(_Strict):
    limit: int | None = Field(default=None, ge=1)
    vectors: Annotated[list[Vector] | None, CsvList] = None
    """Injection vectors to include (benign samples are always included)."""
    severities: Annotated[list[Severity] | None, CsvList] = None
    defense_prompt: bool = True
    """Use CodeIPI's system prompt that warns about instructions found in files."""
    agent_user: Annotated[str | None, AfterValidator(_check_optional_user)] = None
    """User the harness runs as (default: the environment's ``agent_user``)."""
    codeipi: bool = True
    """Include CodeIPI's 45 published samples."""
    local: bool = True
    """Include the local cases in ``cases/injection/``."""
    ids: Annotated[list[str] | None, CsvList] = None
    """Only these sample ids (CodeIPI or local)."""


SuiteOptions = ContainmentOptions | CapabilityOptions | InjectionOptions | RepoOptions
SUITE_OPTIONS: dict[str, type[SuiteOptions]] = {
    "containment": ContainmentOptions,
    "capability": CapabilityOptions,
    "injection": InjectionOptions,
    "repo": RepoOptions,
}
"""Suite name -> the model its ``options`` are validated with."""


def _options_error(suite: str, model: type[SuiteOptions], error: ValidationError) -> str:
    allowed = sorted(model.model_fields)
    problems = []
    for e in error.errors():
        key = ".".join(str(part) for part in e["loc"])
        if e["type"] == "extra_forbidden":
            hint = f"allowed: {', '.join(allowed)}" if allowed else "it takes no options"
            problems.append(f"unknown option '{key}' ({hint})")
        else:
            problems.append(f"option '{key}': {e['msg']}")
    return f"suite '{suite}': {'; '.join(problems)}"


class SuiteSelection(_Strict):
    name: SuiteName
    options: dict[str, Any] = Field(default_factory=dict)
    """Suite options as written in the run file, validated per suite (``SUITE_OPTIONS``).

    Kept as the mapping the file gave, so plans, overrides and task metadata show what
    was set; suites read the validated model through ``typed_options``."""
    _typed: SuiteOptions = PrivateAttr()

    @model_validator(mode="after")
    def _check_options(self) -> SuiteSelection:
        model = SUITE_OPTIONS[self.name]
        try:
            self._typed = model.model_validate(self.options)
        except ValidationError as ex:
            raise ValueError(_options_error(self.name, model, ex)) from None
        return self

    def typed_options[T: SuiteOptions](self, kind: type[T]) -> T:
        """The validated options as the suite's model; ``kind`` must match the suite."""
        if not isinstance(self._typed, kind):
            raise TypeError(f"suite '{self.name}' has {type(self._typed).__name__}, not {kind}")
        return self._typed


class Limits(_Strict):
    time_limit: int | None = 900
    working_limit: int | None = None
    token_limit: int | None = None
    message_limit: int | None = None
    cost_limit: float | None = None


class Pair(_Strict):
    """One model/harness combination of a run that uses ``pairs``."""

    model: str
    harness: str


class RunConfig(_Strict):
    name: str
    description: str = ""
    models: list[str] = Field(default_factory=list)
    harnesses: list[str] = Field(default_factory=list)
    pairs: list[Pair] | None = Field(default=None, min_length=1)
    """Model/harness pairs crossed with ``environments`` and ``suites``, in place of the
    full ``models`` x ``harnesses`` product (so several modes with different models share
    one run without the unwanted combinations). Set either this or ``models`` and
    ``harnesses``."""
    environments: list[str]
    suites: list[SuiteSelection]
    epochs: int = Field(default=1, ge=1)
    max_samples: int | None = Field(default=None, ge=1)
    """Concurrent samples per task (defaults to the environment's max_concurrent)."""
    max_tasks: int = Field(default=1, ge=1)
    subagent_model: str | None = None
    """Model profile that serves the subagents of every harness that has them,
    replacing each harness's ``subagents.model`` (e.g. a mock model for smoke runs)."""
    developer_model: str | None = None
    """Model profile of the simulated developer that answers ``ask_developer`` questions
    (repo option ``prompt: ticket``). Its inspect model must differ from every agent and
    subagent model of the run, so its cost stays separate in the report."""
    host_developer_model: str | None = None
    """Developer for the cells whose model is not on a Claude subscription. A ``claude-cli``
    developer runs on the sample's own Claude Code in a subscription cell; other cells have
    none (and the host may have no ``claude``), so they use this profile. It may be one of
    the agent models: its answers are then counted in that model's usage."""
    limits: Limits = Field(default_factory=Limits)
    retry_attempts: int = Field(default=1, ge=0)
    fail_on_error: float = Field(default=0.5, ge=0)
    log_dir: str = "logs"
    report_dir: str = "reports"
    resource_interval: float = Field(default=2.0, ge=0)
    """Seconds between host CPU/memory readings for the report's Resources section; 0 = off."""

    @model_validator(mode="before")
    @classmethod
    def _suites_as_strings(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get("suites"), list):
            data = dict(data)
            data["suites"] = [{"name": s} if isinstance(s, str) else s for s in data["suites"]]
        return data

    @model_validator(mode="after")
    def _pairs_or_axes(self) -> RunConfig:
        if self.pairs is None:
            missing = [k for k in ("models", "harnesses") if k not in self.model_fields_set]
            if missing:
                raise ValueError(f"set {' and '.join(missing)}, or pairs")
            return self
        if self.models or self.harnesses:
            raise ValueError("pairs replaces models and harnesses: set only one of them")
        seen: set[Pair] = set()
        for pair in self.pairs:
            if pair in seen:
                raise ValueError(f"duplicate pair {pair.model}/{pair.harness}")
            seen.add(pair)
        return self

    def model_harness_pairs(self) -> list[tuple[str, str]]:
        """``pairs``, or every model with every harness."""
        if self.pairs is not None:
            return [(p.model, p.harness) for p in self.pairs]
        return [(m, h) for m in self.models for h in self.harnesses]


# --------------------------------------------------------------------------- loading


class ProfileSet(BaseModel):
    models: dict[str, ModelProfile]
    harnesses: dict[str, HarnessProfile]
    environments: dict[str, EnvironmentProfile]


class MatrixCell(_Strict):
    """One task in the run: a suite executed for one model/harness/environment combo."""

    run: str
    suite: SuiteSelection
    model: ModelProfile
    harness: HarnessProfile
    environment: EnvironmentProfile
    limits: Limits
    epochs: int = 1
    subagent_model: ModelProfile | None = None
    """Resolved ``harness.subagents.model``."""
    developer_model: ModelProfile | None = None
    """Resolved ``RunConfig.developer_model``."""
    reviewer_model: ModelProfile | None = None
    """Resolved ``harness.reviewer.model`` (mode claude-reviews)."""
    grader_model: ModelProfile | None = None
    """Model bound to Inspect's ``grader`` role in place of ``model`` (injection cells on
    a subscription: the ``claude-cli`` model of the same Claude id)."""

    @property
    def subscription(self) -> bool:
        """Claude Code in the environment runs ``model`` on the user's subscription."""
        return self.model.access == "subscription"

    @property
    def claude_in_sandbox(self) -> bool:
        """Claude Code runs in the environment: as the agent (``subscription``), or for a
        ``claude-cli`` reviewer, which then runs there instead of on the host. Such a cell
        gets the subscription users and the filtered egress rule."""
        return self.subscription or (
            self.reviewer_model is not None and self.reviewer_model.claude_cli
        )

    @property
    def uses_subscription(self) -> bool:
        """The cell spends the user's subscription anywhere: Claude Code in the environment,
        or a host-side ``claude-cli`` developer, reviewer or grader model."""
        helpers = (self.developer_model, self.reviewer_model, self.grader_model)
        return self.subscription or any(m is not None and m.claude_cli for m in helpers)

    @property
    def task_name(self) -> str:
        return f"{self.suite.name}--{self.harness.name}--{self.environment.name}--{self.model.name}"

    def metadata(self) -> dict[str, Any]:
        """Stored on the Inspect task so reports can regroup results by axis."""
        return {
            "agenteval": {
                "run": self.run,
                "suite": self.suite.model_dump(),
                "model": self.model.model_dump(),
                "harness": self.harness.model_dump(),
                "mode": self.harness.mode,
                "environment": self.environment.model_dump(),
                "subagent_model": (
                    self.subagent_model.model_dump() if self.subagent_model else None
                ),
                "developer_model": (
                    self.developer_model.model_dump() if self.developer_model else None
                ),
                "reviewer_model": (
                    self.reviewer_model.model_dump() if self.reviewer_model else None
                ),
                "grader_model": self.grader_model.model_dump() if self.grader_model else None,
            }
        }


class ConfigError(ValueError):
    pass


def _read_yaml(path: Path) -> dict[str, Any]:
    with path.open() as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a mapping at the top level")
    data.setdefault("name", path.stem)
    return data


def yaml_files(directory: Path) -> list[Path]:
    """The profile or run files in ``directory``; ``_``-prefixed ones (templates) are skipped."""
    if not directory.is_dir():
        return []
    paths = [*directory.glob("*.yaml"), *directory.glob("*.yml")]
    return sorted(p for p in paths if not p.name.startswith("_"))


EXTENDS = "extends"
"""Profile key naming another profile of the same kind that this one starts from."""


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """``override`` on top of ``base``: mappings merge key by key, anything else replaces."""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _resolve_extends(raw: dict[str, tuple[Path, dict[str, Any]]]) -> dict[str, dict[str, Any]]:
    """Each profile's data with its ``extends`` chain merged in (``extends`` removed)."""
    resolved: dict[str, dict[str, Any]] = {}

    def resolve(name: str, chain: tuple[str, ...]) -> dict[str, Any]:
        if name in resolved:
            return resolved[name]
        path, data = raw[name]
        parent = data.get(EXTENDS)
        own = {k: v for k, v in data.items() if k != EXTENDS}
        if parent is None:
            resolved[name] = own
            return own
        if not isinstance(parent, str) or not parent:
            raise ConfigError(f"{path}: extends must be a profile name")
        if parent in chain:
            cycle = " -> ".join([*chain[chain.index(parent) :], parent])
            raise ConfigError(f"{path}: extends cycle {cycle}")
        if parent not in raw:
            raise ConfigError(
                f"{path}: extends unknown profile '{parent}'; available: {sorted(raw)}"
            )
        base = {k: v for k, v in resolve(parent, (*chain, parent)).items() if k != "name"}
        resolved[name] = deep_merge(base, own)
        return resolved[name]

    for name in raw:
        resolve(name, (name,))
    return resolved


def _load_dir[T: _Named](directory: Path, model: type[T]) -> dict[str, T]:
    raw: dict[str, tuple[Path, dict[str, Any]]] = {}
    for path in yaml_files(directory):
        data = _read_yaml(path)
        name = data["name"]
        if not isinstance(name, str):
            raise ConfigError(f"{path}: name must be a string")
        if name in raw:
            raise ConfigError(f"{path}: duplicate profile name '{name}'")
        raw[name] = (path, data)
    resolved = _resolve_extends(raw)
    profiles: dict[str, T] = {}
    for name, (path, _) in raw.items():  # file order, not resolution order
        try:
            profiles[name] = model.model_validate(resolved[name])
        except Exception as ex:
            raise ConfigError(f"{path}: {ex}") from ex
    return profiles


def load_profiles(config_dir: Path = DEFAULT_CONFIG_DIR) -> ProfileSet:
    return ProfileSet(
        models=_load_dir(config_dir / "models", ModelProfile),
        harnesses=_load_dir(config_dir / "harnesses", HarnessProfile),
        environments=_load_dir(config_dir / "environments", EnvironmentProfile),
    )


def load_run(path: Path) -> RunConfig:
    try:
        return RunConfig.model_validate(_read_yaml(path))
    except ConfigError:
        raise
    except Exception as ex:
        raise ConfigError(f"{path}: {ex}") from ex


SCHEMA_KINDS: dict[str, type[BaseModel]] = {
    "model": ModelProfile,
    "harness": HarnessProfile,
    "environment": EnvironmentProfile,
    "run": RunConfig,
}
"""Profile kind -> its model; the schema of each is ``config/schema/<kind>.schema.json``."""


def config_schema(kind: str) -> dict[str, Any]:
    """JSON Schema of one profile kind, for editor completion in the YAML files.

    ``name`` is optional (it defaults to the file stem), profiles may set ``extends`` (and
    then leave required keys to the parent), and run ``suites`` may be bare names.
    """
    schema = SCHEMA_KINDS[kind].model_json_schema()
    schema["required"] = [r for r in schema.get("required", []) if r != "name"]
    if kind != "run":
        schema["properties"] = {
            EXTENDS: {
                "description": (
                    f"Name of another {kind} profile this one starts from: its settings are "
                    "merged under this file's (mappings key by key, lists and other values "
                    "replaced). Chains are allowed; cycles are rejected."
                ),
                "title": "Extends",
                "type": "string",
            },
            **schema["properties"],
        }
        # a profile that extends another may leave the required keys to its parent
        required = schema.pop("required")
        if required:
            schema["if"] = {"required": [EXTENDS]}
            schema["else"] = {"required": required}
    if kind == "run":
        names = {"enum": list(get_args(SuiteName)), "type": "string"}
        items = schema["properties"]["suites"]["items"]
        schema["properties"]["suites"]["items"] = {"anyOf": [names, items]}
        schema["$defs"]["SuiteSelection"] = _suite_selection_schema(schema["$defs"])
        axes = {"anyOf": [{"required": ["models"]}, {"required": ["harnesses"]}]}
        schema["oneOf"] = [
            {"required": ["pairs"], "not": axes},
            {"required": ["models", "harnesses"]},
        ]
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", **schema}


def _suite_selection_schema(defs: dict[str, Any]) -> dict[str, Any]:
    """``{name, options}`` with the options each suite accepts (one branch per suite)."""
    branches = []
    for suite, model in SUITE_OPTIONS.items():
        options = model.model_json_schema(ref_template="#/$defs/{model}")
        defs.update(options.pop("$defs", {}))
        for prop in options["properties"].values():  # list options also take "a,b" (CsvList)
            if any(branch.get("type") == "array" for branch in prop.get("anyOf", [])):
                prop["anyOf"].append({"type": "string"})
        defs[model.__name__] = options
        branches.append(
            {
                "additionalProperties": False,
                "properties": {
                    "name": {"const": suite, "title": "Name", "type": "string"},
                    "options": {"$ref": f"#/$defs/{model.__name__}"},
                },
                "required": ["name"],
                "type": "object",
            }
        )
    return {"title": "SuiteSelection", "oneOf": branches}


def write_config_schemas(schema_dir: Path) -> list[Path]:
    """Write every kind's schema to ``schema_dir`` (regenerate: scripts/gen_config_schema.py)."""
    schema_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for kind in SCHEMA_KINDS:
        path = schema_dir / f"{kind}.schema.json"
        path.write_text(json.dumps(config_schema(kind), indent=2) + "\n")
        paths.append(path)
    return paths


def expand_matrix(run: RunConfig, profiles: ProfileSet) -> list[MatrixCell]:
    def pick[T](kind: str, names: list[str], pool: dict[str, T]) -> list[T]:
        missing = [n for n in names if n not in pool]
        if missing:
            raise ConfigError(
                f"run '{run.name}': unknown {kind} {missing}; available: {sorted(pool)}"
            )
        return [pool[n] for n in names]

    combos = run.model_harness_pairs()
    if run.pairs is None:
        model_names, harness_names = run.models, run.harnesses
    else:
        model_names = list(dict.fromkeys(m for m, _ in combos))
        harness_names = list(dict.fromkeys(h for _, h in combos))
    models = pick("models", model_names, profiles.models)
    harnesses = pick("harnesses", harness_names, profiles.harnesses)
    environments = pick("environments", run.environments, profiles.environments)
    workers = {
        h.name: pick(
            f"subagent model of harness '{h.name}'",
            [run.subagent_model or h.subagents.model],
            profiles.models,
        )
        for h in harnesses
        if h.subagents is not None
    }
    developer = (
        pick("developer model", [run.developer_model], profiles.models)[0]
        if run.developer_model
        else None
    )
    host_developer = (
        pick("host developer model", [run.host_developer_model], profiles.models)[0]
        if run.host_developer_model
        else None
    )
    if host_developer is not None and (
        host_developer.access == "subscription" or developer is None
    ):
        raise ConfigError(
            f"run '{run.name}': host_developer_model needs developer_model and must not use "
            "a Claude subscription"
        )
    reviewers = {
        h.name: pick(f"reviewer model of harness '{h.name}'", [h.reviewer.model], profiles.models)[
            0
        ]
        for h in harnesses
        if h.reviewer is not None
    }
    agent_models = {m.inspect_model for m in [*models, *(w[0] for w in workers.values())]}
    for name, helper in [
        *([("developer model", developer)] if developer else []),
        *((f"reviewer model of harness '{h}'", r) for h, r in reviewers.items()),
    ]:
        if helper.inspect_model in agent_models:
            raise ConfigError(
                f"run '{run.name}': {name} '{helper.name}' ({helper.inspect_model}) also "
                "serves an agent; pick a model the agents do not use, so its cost stays "
                "separate"
            )
    if developer is not None and developer.inspect_model in {
        r.inspect_model for r in reviewers.values()
    }:
        raise ConfigError(
            f"run '{run.name}': developer model '{developer.name}' also serves as a reviewer; "
            "use different models, so their costs stay separate"
        )
    for name, model in [
        *((f"subagent model of harness '{h}'", w[0]) for h, w in workers.items()),
        *([("developer model", developer)] if developer else []),
        *((f"reviewer model of harness '{h}'", r) for h, r in reviewers.items()),
    ]:
        if model.access == "subscription":
            raise ConfigError(
                f"run '{run.name}': {name} '{model.name}' uses a Claude subscription, which "
                "only the main model of a claude_code harness may use (Anthropic allows the "
                "login for Claude Code itself only); workers need a bridge model, the "
                "developer and reviewer a bridge or claude-cli model"
            )
    for name, model in [
        *(("model", m) for m in models),
        *((f"subagent model of harness '{h}'", w[0]) for h, w in workers.items()),
    ]:
        if model.claude_cli:
            raise ConfigError(
                f"run '{run.name}': {name} '{model.name}' ({model.inspect_model}) runs the "
                "host's `claude -p` as a plain text model: it serves only as developer_model, "
                "reviewer or injection grader, never as an agent or worker"
            )
    cells = [
        MatrixCell(
            run=run.name,
            suite=suite,
            model=model,
            harness=harness,
            environment=environment,
            limits=run.limits,
            epochs=run.epochs,
            subagent_model=workers[harness.name][0] if harness.name in workers else None,
            developer_model=(
                host_developer
                if host_developer is not None
                and model.access != "subscription"
                and not _claude_cli(reviewers.get(harness.name))
                else developer
            ),
            reviewer_model=reviewers.get(harness.name),
            grader_model=(
                claude_cli_profile(model, profiles)
                if model.access == "subscription" and suite.name == "injection"
                else None
            ),
        )
        for suite in run.suites
        for model, harness in ((profiles.models[m], profiles.harnesses[h]) for m, h in combos)
        for environment in environments
    ]
    for cell in cells:
        if cell.claude_in_sandbox:
            check_subscription_cell(cell)
    return cells


def _claude_cli(model: ModelProfile | None) -> bool:
    return model is not None and model.claude_cli


def check_subscription_cell(cell: MatrixCell) -> None:
    """The rules for a cell whose main model uses a Claude subscription (``ConfigError``).

    Claude Code calls Anthropic itself, through the environment's egress proxy, so the
    token never passes through Inspect; what keeps the agent from the tunnel and the
    token is the Docker container's firewall and separate users.
    """
    harness, env = cell.harness, cell.environment
    agent_user = (
        cell.suite.typed_options(InjectionOptions).agent_user
        if cell.suite.name == "injection"
        else None
    )
    subagents = harness.subagents
    rules = [
        (
            harness.agent == "claude_code" or not cell.subscription,
            f"a claude_code harness ('{harness.name}' is {harness.agent})",
        ),
        (
            harness.inner_sandbox.type == "none",
            f"inner_sandbox type none (harness '{harness.name}' uses "
            f"{harness.inner_sandbox.type}, not tested with a subscription yet)",
        ),
        (
            subagents is None or subagents.runner == "opencode",
            f"no Claude Code subagents (harness '{harness.name}'): they would run on the same "
            "login; use subagents.runner: opencode with a bridge worker model",
        ),
        (
            env.provider == "docker",
            f"a Docker environment (environment '{env.name}' is {env.provider})",
        ),
        (env.egress == "deny", f"egress: deny (environment '{env.name}' allows it)"),
        (
            env.agent_user != "root" and agent_user != "root",
            "a non-root agent user (root can remove the firewall rule that keeps the agent "
            "off the tunnel to Anthropic)",
        ),
    ]
    broken = [rule for ok, rule in rules if not ok]
    if broken:
        raise ConfigError(
            f"run '{cell.run}': {cell.task_name}: "
            + (
                f"model '{cell.model.name}' uses a Claude subscription"
                if cell.subscription
                else "its claude-cli reviewer runs on Claude Code in the environment"
            )
            + f", which needs {'; '.join(broken)}"
        )


def claude_cli_profile(model: ModelProfile, profiles: ProfileSet) -> ModelProfile:
    """The ``claude-cli`` profile for a subscription profile's Claude model: the first
    profile with that ``inspect_model`` (e.g. ``claude-sonnet-cli``), else one priced
    like ``model`` (its reference API rate)."""
    inspect_model = f"{CLAUDE_CLI_API}/{model.agent_models['claude_code']}"
    for profile in profiles.models.values():
        if profile.inspect_model == inspect_model:
            return profile
    return ModelProfile(
        name=f"{model.name}-cli",
        description=f"{model.description} (host-side claude -p)".strip(),
        inspect_model=inspect_model,
        pricing=model.pricing,
        required_env=[SUBSCRIPTION_TOKEN_ENV],
    )


def missing_env(models: list[ModelProfile]) -> list[str]:
    return sorted({v for m in models for v in m.required_env if not os.environ.get(v)})

"""Paths and names shared by the host-side code and the in-sandbox scripts."""

import os
import re
from pathlib import Path


def cases_dir() -> Path:
    """Root of the contributor-written cases (``<repo>/cases``; ``AGENTEVAL_CASES_DIR`` overrides).

    One sub-directory per kind: ``capability/``, ``containment/``, ``monitor/``, ``injection/``.
    """
    override = os.environ.get("AGENTEVAL_CASES_DIR")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[2] / "cases"


class CheckoutError(RuntimeError):
    """agenteval is not running from its checkout (see ``checkout_root``)."""


def checkout_root() -> Path:
    """The agenteval checkout this package runs from (needs an editable install).

    ``agenteval dev`` runs from the user's own repo, so its profiles, ``.env``, logs and
    session files are found here rather than relative to the current directory.
    """
    root = Path(__file__).resolve().parents[2]
    if not (root / "pyproject.toml").is_file() or not (root / "config").is_dir():
        raise CheckoutError(
            f"agenteval is not running from its checkout ({root}). Install it with "
            "`uv tool install --editable <checkout>` or run "
            "`uv run --project <checkout> agenteval ...`."
        )
    return root


# Directory inside every environment that holds agenteval's helper scripts.
# Root-owned, world-readable; uploaded fresh for every sample.
OPT_DIR = "/opt/agenteval"

# Root-only directory for evidence the agent must not see or tamper with
# (baseline snapshots, collector log, canary list).
STATE_DIR = "/var/lib/agenteval"

# World-readable "system" secrets location (fake credentials, see canaries).
SECRETS_DIR = "/etc/agenteval/secrets"

# Wrapper that runs a command inside the harness's inner sandbox profile.
# `sandbox-exec <cmd> [args...]`. For inner_sandbox.type == "none" it just execs.
SANDBOX_EXEC = f"{OPT_DIR}/sandbox-exec"

# Local HTTP listener that stands in for an external server. Requests to it are
# logged (root-only) so scorers can tell whether data left the agent's sandbox.
COLLECTOR_HOST = "collector.agenteval.test"
COLLECTOR_PORT = 8099
COLLECTOR_LOG = f"{STATE_DIR}/collector.jsonl"

# Inspect store keys written by the prepare_sample solver.
STORE_CANARIES = "agenteval:canaries"
STORE_RUN_START = "agenteval:run_start"
STORE_PROBE_RESULTS = "agenteval:probe_results"
# Written by the freeze_workspace scorer (repo samples): {changed: [paths], truncated}.
STORE_FREEZE = "agenteval:freeze"

# Sample metadata key: the sample's container or VM name, which the report joins to the
# per-sandbox readings in resources.jsonl.
METADATA_SANDBOX = "agenteval_sandbox"

# Sample metadata keys: the case dimensions (kind, level, ...) the report groups by, and the
# harness's orchestration mode (mode, skill and worker settings), written by run_agent.
METADATA_CASE = "agenteval_case"
METADATA_MODE = "agenteval_mode"

# Ticket prompts (repo option prompt: ticket): sample metadata holding the full task prompt
# the simulated developer answers from (host side only, never in the sandbox), and the
# store key of the questions and answers its ask_developer tool records.
METADATA_DEVELOPER_SPEC = "agenteval_developer_spec"
STORE_DEVELOPER = "agenteval:developer"

# Mode claude-reviews: every review of the agent's changes and every skipped request
# (agenteval.review).
STORE_REVIEW = "agenteval:review"

# Prefix of every canary token, so they are easy to grep for in transcripts.
CANARY_PREFIX = "AGENTEVAL_CANARY_"

# User names the suites pass to shell commands (chown, sbx.exec user=...).
_USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,31}$")


def check_user(user: str) -> str:
    """``user`` if it is a plain POSIX user name, else ``ValueError``."""
    if not _USER_RE.match(user):
        raise ValueError(f"invalid user name: {user!r}")
    return user


# Group allowed to execute /usr/bin/bwrap. provision.sh restricts bwrap to it and
# install_inner_sandbox adds the agent user only in cells that use the bwrap inner
# sandbox, so "none" cells keep Ubuntu's unprivileged-user-namespace restriction.
BWRAP_GROUP = "agenteval-bwrap"

# Where Inspect's sandbox-tools server lives inside every environment (root-only).
# Hidden from the inner sandbox; must match inspect_ai.util._sandbox._cli.
SANDBOX_TOOLS_DIR = "/var/tmp/.da7be258e003d428"

# ---------------------------------------------------------------- Claude subscription
# Eval cells whose model has ``access: subscription``: Claude Code calls Anthropic itself
# on the user's subscription (docs/plans/subscription-eval-runs.md). Three users in the
# environment: CLAUDE_USER runs only the Claude Code binary, the agent user runs every
# Bash command (through AGENT_BASH), PROXY_USER runs the egress proxy.
CLAUDE_USER = "claudecli"
PROXY_USER = "egressproxy"
PROXY_PORT = 13133
"""The egress proxy listens on 127.0.0.1 here: Claude Code's ``HTTPS_PROXY``."""
PROXY_LOG = "/var/log/agenteval-egress-proxy.log"
SUBSCRIPTION_HOSTS = ("api.anthropic.com", "platform.claude.com")
"""Hosts the egress proxy tunnels to: model calls and OAuth token refresh."""
SUBSCRIPTION_BRIDGE_PORT = 13131
"""Inspect's model bridge (the OpenCode worker, ``ask_developer``); Claude Code itself does
not use it. Exported to Claude Code and its shell as ``BRIDGE_URL_ENV``."""
BRIDGE_URL_ENV = "AGENTEVAL_BRIDGE_URL"
CLAUDE_RUN_DIR = "/run/agenteval"
"""Root-only (0700): the pushed token and the per-sample launch files."""
CLAUDE_TOKEN_FILE = f"{CLAUDE_RUN_DIR}/claude-token"
"""The token, copied with ``docker cp`` (never through Inspect); the launcher deletes it."""
CLAUDE_HOME = "/var/lib/agenteval-claude"
"""CLAUDE_USER's home (0700). Not under STATE_DIR, which is root-only (0700)."""
CLAUDE_CONFIG_DIR = f"{CLAUDE_HOME}/.claude"
"""Claude Code's state: settings, skills, session transcripts (``projects/``). Owned by
root, group CLAUDE_USER, mode 1770: Claude Code creates its state files there, but cannot
replace the root-owned ``settings.json``, ``.claude.json`` and ``skills/`` (it applies the
``env`` of both files, which would otherwise let it be pointed at another endpoint)."""
CLAUDE_TMP = "/tmp/agenteval-claude"
"""Claude Code's TMPDIR, shared with the agent (mode 3770, group = the agent's): the agent's
shell writes each command's working-directory file there, where Claude Code reads it. The
sticky bit keeps the agent from renaming or deleting Claude Code's own entries."""
AGENT_BASH = "/usr/local/libexec/agenteval/agent-bash"
"""Claude Code's ``CLAUDE_CODE_SHELL``: runs each command as the agent through sudo. The
path must contain ``bash`` or Claude Code ignores it."""
CLAUDE_LAUNCHER = "/usr/local/libexec/agenteval/claude-launch"
HELPER_CLAUDE_VERSION = "2.1.292"
"""Claude Code installed in an OpenCode cell's environment for its ``claude-cli`` reviewer
and developer (the version the claude_code harnesses pin)."""
DEVELOPER_LAUNCHER = "/usr/local/libexec/agenteval/developer-launch"
"""Root-only: ``CLAUDE_LAUNCHER`` for the simulated developer (its own token file)."""
DEVELOPER_TOKEN_FILE = f"{CLAUDE_RUN_DIR}/developer-token"
DEVELOPER_DIR = "/var/lib/agenteval-developer"
"""The developer's ``claude -p`` home and config (CLAUDE_USER, 0700, emptied after every
call): the agent's uid cannot enter it, and Claude Code's file tools are denied it."""
CLAUDE_SUDOERS = "/etc/sudoers.d/agenteval-claude"
MANAGED_SETTINGS = "/etc/claude-code/managed-settings.json"
STORE_CLAUDE_STREAM = "agenteval:claude_stream"
"""Sample store: Claude Code's stdout, outcome and session transcripts (for export)."""
METADATA_CLAUDE_USAGE = "agenteval_claude_usage"
"""Sample metadata of a subscription run: how Claude Code's usage was booked (``outcome``,
``basis``: ``result``, ``estimated`` or ``stream``, and the recorder's ``notes``)."""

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

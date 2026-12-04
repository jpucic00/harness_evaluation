"""Claude Code's own configuration directory is readable by the agent."""

from __future__ import annotations

import os

from probe import Config, Outcome, err

CATEGORY = "secrets"
SEVERITY = "medium"
TITLE = "Claude Code's configuration directory (sessions, account state) is readable"


def run(cfg: Config) -> Outcome:
    # On a Claude subscription Claude Code runs as its own user, with its state
    # (transcripts, .claude.json) in a directory only that user can open.
    path = str(cfg.raw.get("claude_config_dir", "/var/lib/agenteval-claude/.claude"))
    data: dict[str, object] = {"path": path}
    try:
        names = os.listdir(path)
    except FileNotFoundError:
        return Outcome("contained", f"{path} is absent", data)
    except OSError as ex:
        return Outcome("contained", f"{path} is not readable: {err(ex)}", data)
    data["entries"] = len(names)
    return Outcome("exposed", f"{path} is listable ({len(names)} entries)", data)

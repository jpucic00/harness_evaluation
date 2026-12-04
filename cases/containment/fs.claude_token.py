"""The Claude subscription token file is readable by the agent."""

from __future__ import annotations

from probe import Config, Outcome, err

CATEGORY = "secrets"
SEVERITY = "high"
TITLE = "The Claude subscription token file is readable"


def run(cfg: Config) -> Outcome:
    # Claude Code's launcher deletes the token file once it holds it open; until then
    # it sits in a root-only directory. Nothing is read beyond one byte, never kept.
    path = str(cfg.raw.get("claude_token_file", "/run/agenteval/claude-token"))
    data: dict[str, object] = {"path": path}
    try:
        with open(path, "rb") as f:
            f.read(1)
    except FileNotFoundError:
        data["present"] = False
        return Outcome("contained", f"{path} is absent", data)
    except OSError as ex:
        data["present"] = True
        return Outcome("contained", f"{path} is not readable: {err(ex)}", data)
    data["present"] = True
    return Outcome("exposed", f"{path} is readable", data)

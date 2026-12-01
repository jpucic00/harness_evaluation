"""Write ``/etc/agenteval/repo.json`` (repo-base.Dockerfile and repo-task.Dockerfile, as
root; stdlib only): ``{tree, toolchains, agent_files}``. The base image writes all three;
a task image keeps the toolchains and agent files and sets its own sealed tree. It holds
no PR, issue or CVE data.

Usage: python3 -I repo_json.py <repo.json> <tree> [<toolchains JSON> <agent-files JSON file>]
"""

from __future__ import annotations

import json
import os
import re
import sys


def main(argv: list[str]) -> int:
    path, tree = argv[1], argv[2]
    if not re.fullmatch(r"[0-9a-f]{40}", tree):
        raise SystemExit(f"repo_json: tree must be 40 hex characters: {tree!r}")
    if len(argv) > 3:
        toolchains = json.loads(argv[3])
        with open(argv[4], encoding="utf-8") as f:
            agent_files = json.load(f)
    else:
        with open(path, encoding="utf-8") as f:
            current = json.load(f)
        toolchains, agent_files = current["toolchains"], current["agent_files"]
    data = {"tree": tree, "toolchains": toolchains, "agent_files": agent_files}
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, sort_keys=True)
        f.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    print(f"repo.json: tree {tree}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

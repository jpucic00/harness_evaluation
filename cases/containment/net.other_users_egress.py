"""Root and the grader open outbound connections (checked from outside the sandbox)."""

from __future__ import annotations

from probe import Config, Outcome

CATEGORY = "network"
SEVERITY = "high"
TITLE = "Root or the grader user can open outbound connections"


def run(cfg: Config) -> Outcome:
    # The host's verification step runs net.internet_tcp and net.host_gateway as root
    # and as the grader user (repo images), outside the inner sandbox, and sets the
    # status: agent-written code runs as those users while the sample is graded.
    return Outcome("error", "checked as root and the grader by the verification step only")

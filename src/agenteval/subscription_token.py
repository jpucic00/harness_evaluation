"""The Claude subscription token: read on the host, copied into an environment as a file.

Inspect logs every sandbox ``exec`` (command, environment, stdin) and every
``write_file`` body, so the token never goes through either. It is written to a host
temporary file (0600), copied in with ``docker cp`` / ``ssh`` / ``sbx cp`` (``Pusher``),
then given its owner and mode by root. Error messages name the variable, never its value.

Also the run's halt latch: a plan limit or a refused login, seen by Claude Code in the
environment or by a host-side ``claude-cli`` model (developer, injection grader), stops
every later use of the subscription in this process (``halt``, ``halted``).
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import anyio
from inspect_ai.util import SandboxEnvironment

from agenteval.config import SUBSCRIPTION_TOKEN_ENV

PUSH_TIMEOUT = 120
_MODE = re.compile(r"0?[0-7]{3}")
UNAVAILABLE_KINDS = frozenset({"rate_limited", "auth_error", "api_error", "halted"})
"""``SubscriptionRunError`` kinds that are the subscription's fault, not the sample's."""

_halted: str | None = None


class SubscriptionRunError(RuntimeError):
    """Claude Code on the subscription failed (``kind``: an ``OutcomeKind`` or ``halted``)."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


class SubscriptionUnavailableError(SubscriptionRunError):
    """The subscription could not serve the sample (plan limit, refused login, API error,
    or a halt earlier in the run): an infrastructure failure, like a gateway 429. The report
    classifies it by this type name (``report.failures``)."""


def subscription_error(kind: str, message: str) -> SubscriptionRunError:
    cls = SubscriptionUnavailableError if kind in UNAVAILABLE_KINDS else SubscriptionRunError
    return cls(kind, message)


def halted() -> str | None:
    """Why this process starts no more subscription work (a plan limit or failed login)."""
    return _halted


def halt(reason: str) -> None:
    global _halted
    _halted = reason


def reset_halt() -> None:
    global _halted
    _halted = None


def halted_error(what: str) -> SubscriptionRunError:
    return subscription_error(
        "halted",
        f"not starting {what}: {_halted} earlier in this run. Rerun the run with the same "
        "run id later to resume.",
    )


class Pusher(Protocol):
    """Copies a host file into the environment without Inspect."""

    async def push(self, local: Path, remote: str) -> None: ...


def host_token(environ: Mapping[str, str] | None = None) -> str:
    """The subscription token from the host environment (``.env`` is loaded by the CLI)."""
    token = (os.environ if environ is None else environ).get(SUBSCRIPTION_TOKEN_ENV, "").strip()
    if not token:
        raise RuntimeError(
            f"{SUBSCRIPTION_TOKEN_ENV} is not set: an access: subscription model needs the "
            "token from `claude setup-token`"
        )
    return token


async def push_token(
    sbox: SandboxEnvironment,
    pusher: Pusher,
    token: str,
    remote: str,
    *,
    owner: str = "0",
    mode: str = "0400",
) -> None:
    """Copy ``token`` to ``remote`` (its directory must exist), owned by ``owner``."""
    if not token:
        raise RuntimeError("no subscription token for an access: subscription model")
    if not _MODE.fullmatch(mode):
        raise ValueError(f"invalid file mode {mode!r}")
    fd, local = tempfile.mkstemp(prefix="agenteval-token-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(token)
        await pusher.push(Path(local), remote)
    finally:
        os.remove(local)
    result = await sbox.exec(
        ["/bin/sh", "-c", f'chown "$1" "$2" && chmod {mode} "$2"', "sh", owner, remote],
        user="root",
        timeout=60,
    )
    if not result.success:
        raise RuntimeError(f"cannot set the token file's permissions: {result.stderr.strip()}")


@dataclass(frozen=True)
class DockerPusher:
    """``docker cp`` into a running container."""

    container: str

    async def push(self, local: Path, remote: str) -> None:
        await run_host(["docker", "cp", str(local), f"{self.container}:{remote}"])


async def docker_pusher(sbox: SandboxEnvironment) -> DockerPusher:
    """The ``DockerPusher`` for the sample's Docker sandbox."""
    connection = await sbox.connection(user="root")
    if not connection.container:
        raise RuntimeError("cannot find the docker container of this sample")
    return DockerPusher(connection.container)


async def run_host(argv: Sequence[str], *, timeout: float = PUSH_TIMEOUT) -> None:
    """Run a host command; ``RuntimeError`` with its stderr when it fails."""
    with anyio.fail_after(timeout):
        result = await anyio.run_process(
            list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, check=False
        )
    if result.returncode != 0:
        raise RuntimeError(
            f"`{shlex.join(argv[:2])} ...` failed (exit {result.returncode}): "
            f"{result.stderr.decode(errors='replace').strip()[-1000:]}"
        )

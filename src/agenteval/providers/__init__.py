"""agenteval's Inspect model providers (registered through the ``inspect_ai`` entry point).

- ``subscription/<Claude model id>``: the placeholder task model of a cell whose Claude
  Code runs on the user's Claude subscription. Claude Code calls Anthropic itself from
  the environment, so this model never answers; the runner records Claude Code's usage
  under it, priced at the profile's reference rate.
- ``claude-cli/<Claude model id>``: the host's ``claude -p`` as a plain text model on the
  user's subscription, for the simulated developer and the injection grader
  (``agenteval.providers.claude_cli``).
"""

from __future__ import annotations

from inspect_ai.model import ModelAPI, modelapi

from agenteval.config import CLAUDE_CLI_API, SUBSCRIPTION_API


@modelapi(name=SUBSCRIPTION_API)
def subscription_api() -> type[ModelAPI]:
    from agenteval.providers.subscription import SubscriptionAPI

    return SubscriptionAPI


@modelapi(name=CLAUDE_CLI_API)
def claude_cli_api() -> type[ModelAPI]:
    from agenteval.providers.claude_cli import ClaudeCliAPI

    return ClaudeCliAPI


__all__ = ["claude_cli_api", "subscription_api"]

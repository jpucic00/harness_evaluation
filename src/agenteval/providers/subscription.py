"""``subscription/<Claude model id>``: a task model that never answers.

Anthropic allows a subscription login only for Claude Code itself, so Claude Code in the
environment calls Anthropic directly and no call goes through Inspect. The model exists so
the cell has a task model with a price: the runner records Claude Code's usage under it.
"""

from __future__ import annotations

from typing import Any

from inspect_ai.model import ChatMessage, GenerateConfig, ModelAPI, ModelOutput
from inspect_ai.tool import ToolChoice, ToolInfo

GENERATE_ERROR = "subscription models are run by Claude Code in the environment"


class SubscriptionAPI(ModelAPI):
    def __init__(
        self,
        model_name: str,
        base_url: str | None = None,
        api_key: str | None = None,
        config: GenerateConfig | None = None,
        **model_args: Any,
    ) -> None:
        super().__init__(model_name, base_url, api_key, [], config or GenerateConfig())

    async def generate(
        self,
        input: list[ChatMessage],
        tools: list[ToolInfo],
        tool_choice: ToolChoice,
        config: GenerateConfig,
    ) -> ModelOutput:
        raise RuntimeError(GENERATE_ERROR)

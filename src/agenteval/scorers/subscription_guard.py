"""``subscription_guard`` scorer: fail a sample during which the Claude subscription stopped.

A host-side ``claude-cli`` model (the developer behind ``ask_developer``, the injection
grader) that hits a plan limit or a refused login sets the run's halt latch
(``subscription_token.halt``). Its error reaches the agent as tool text, or CodeIPI's
scorer turns it into an "uncertain" 0.5, so the sample would be scored as if nothing had
happened. Run last, this scorer turns such a sample into a ``SubscriptionUnavailableError``
(an excluded infrastructure failure, resumed by a rerun with the same run id). It scores
nothing otherwise. ``prepare_sample`` refuses every later sample of the run.
"""

from __future__ import annotations

from inspect_ai.scorer import Score, Scorer, Target, scorer
from inspect_ai.solver import TaskState

from agenteval import subscription_token


@scorer(metrics=[])
def subscription_guard() -> Scorer:
    async def score(state: TaskState, target: Target) -> Score | None:
        reason = subscription_token.halted()
        if reason is not None:
            raise subscription_token.subscription_error(
                "halted",
                f"the Claude subscription stopped during this sample ({reason}); it is not "
                "scored. Rerun the run with the same run id later to resume.",
            )
        return None

    return score

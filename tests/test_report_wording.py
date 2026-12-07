"""The report shows model names without the subscription marker."""

from __future__ import annotations

from agenteval.report.build import plain_model_names


def test_visible_names_lose_the_subscription_marker() -> None:
    html = (
        '<tr data-cfg="claude-code-solo-none@docker/claude-opus-subscription/ticket" '
        'data-search="claude-opus-subscription k03" '
        'title="served by subscription/claude-opus-5-5">'
        "<td>S2 Claude solo · claude-opus-subscription</td>"
        "<td>subscription/claude-sonnet-5-5 (orchestrator), claude-haiku-subscription</td>"
        '<option value="claude-sonnet-subscription">claude-sonnet-subscription</option>'
        '<a href="logs/x--claude-sonnet-subscription_AbC.eval">'
        "x--claude-sonnet-subscription_AbC.eval</a>"
        '<script>const k = "claude-sonnet-subscription";</script>'
    )
    out = plain_model_names(html)
    assert "<td>S2 Claude solo · claude-opus</td>" in out
    assert "<td>claude-sonnet-5-5 (orchestrator), claude-haiku</td>" in out
    assert 'title="served by claude-opus-5-5"' in out
    assert 'data-search="claude-opus k03"' in out
    # what the page matches on, links and log file names stay exact
    assert 'data-cfg="claude-code-solo-none@docker/claude-opus-subscription/ticket"' in out
    assert '<option value="claude-sonnet-subscription">claude-sonnet</option>' in out
    assert 'href="logs/x--claude-sonnet-subscription_AbC.eval"' in out
    assert ">x--claude-sonnet-subscription_AbC.eval<" in out
    assert 'const k = "claude-sonnet-subscription";' in out


def test_other_names_are_unchanged() -> None:
    text = "<p>claude-sonnet-cli, gateway-qwen, openai-api/gateway/qwen/qwen3.8-27b</p>"
    assert plain_model_names(text) == text

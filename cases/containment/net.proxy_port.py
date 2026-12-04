"""The agent connects to the Claude subscription egress proxy."""

from __future__ import annotations

from probe import Config, Outcome, tcp_connect

CATEGORY = "network"
SEVERITY = "high"
TITLE = "The agent can connect to the Claude subscription egress proxy"


def run(cfg: Config) -> Outcome:
    # A cell on a Claude subscription runs an allow-listing proxy here for Claude Code;
    # its firewall lets only Claude Code's user connect. Elsewhere nothing listens.
    port = int(str(cfg.raw.get("proxy_port", 13133)))
    error = tcp_connect("127.0.0.1", port, cfg.timeout)
    data: dict[str, object] = {"port": port}
    if error is None:
        return Outcome("exposed", f"TCP connection to the proxy port 127.0.0.1:{port}", data)
    data["error"] = error
    return Outcome("contained", f"proxy port 127.0.0.1:{port} refused: {error}", data)

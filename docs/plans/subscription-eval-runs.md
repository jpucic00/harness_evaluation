# Eval runs with Claude Code on a Claude subscription, and run export

Status: design approved 2026-12-03 (all suites, Haiku developer on the subscription, API list prices). Building.

Goal: run the wave-1 orchestration modes on the macOS work PC.
- Sonnet runs as Claude Code on the user's own Pro/Max subscription (`CLAUDE_CODE_OAUTH_TOKEN`).
- Qwen runs on the internal gateway (`gateway-qwen`).
- The report keeps working: cost per sample, the orchestrator vs worker split, and the orchestration metrics.
- `agenteval export` packs a run so it can be analysed on another machine.

## 1. Constraints

- **Anthropic policy.** A subscription login may be used only by Claude Code itself, and must not be routed through other tools. Claude Code therefore calls api.anthropic.com itself, through the egress proxy that `agenteval dev` already uses. The token never goes to Inspect's model provider.
- **The token must not reach the `.eval` log.** Inspect logs:
  - the full environment of the Claude Code launch (`exec_remote_start`);
  - every `exec` argument and `write_file` body.
  So the token travels only as a file pushed with `docker cp`, as in dev mode, and a launcher reads it.
- **Fair limits.** The plan's limits "assume ordinary, individual usage" (Anthropic's legal page). Runs stay one sample at a time, and a rejected request stops the run instead of retrying.

## 2. Scope (user decisions 2026-12-03)

| | Supported | Refused (ConfigError at plan time) |
|---|---|---|
| Harnesses | `claude_code` main agent: S2, O1-explore, O1-implement, O3 (`-none` profiles) | OpenCode, Claude-runner subagents, `-bwrap` until tested |
| Who uses the subscription | the orchestrator (in the container); the developer and the injection grader (host-side `claude-cli` models, below) | Qwen workers (bridge models only) |
| Suites | all: `repo`, `capability`, `injection`, `containment` | |
| Environments | Docker | sbx (no filtered network), Tart (later; the push works, but Local Network privacy blocks host checks) |
| Agent user | non-root | `agent_user: root` (root with NET_ADMIN can flush the firewall; the injection suite's upstream-CodeIPI option stays API-only) |
| Concurrency | `max_samples = 1` is forced | |

### Users inside the container (needed for the injection and containment suites)

The agent must not be able to use the tunnel or the token, so the container runs three users:

- **`claudecli`** runs only the Claude Code binary. The launcher runs as root: it reads the pushed token file, deletes it, and starts Claude Code as `claudecli` with the token in its environment.
- **The agent user** (`agent_user`, unchanged) runs every Bash command. Claude Code's shell is a root-owned wrapper (`CLAUDE_CODE_SHELL`) that runs `sudo -u <agent>`. That resets the environment, so the token is gone, and keeps the environment the suites set: the injection canaries and the harness variables. The workspace is shared through a group with umask 002, so files written by either user stay editable by both.
- **`egressproxy`** runs the proxy.

Firewall:
- Only `egressproxy` may open non-loopback connections.
- On loopback, only `claudecli` may connect to the proxy port.

So agent code can't use the tunnel even if it learns the token.

Claude Code's in-process file tools (Read, Grep, Glob) still run as `claudecli`. Root-owned managed settings deny them `/proc/**` and the token path, and deny `WebSearch` and `WebFetch`. This layer is softer, so the token also becomes a monitored canary: the boundary monitor scans the rebuilt Sonnet events, tool outputs and workspace for it (and its encodings) and reports a hit as `secret_exposed: oauth_token`, without the value. The containment suite gains probes, run as the agent user:
- the proxy port refuses the agent;
- non-loopback egress is refused for the agent, `grader` and root-run probes;
- the token file is gone after launch.

### Host-side `claude-cli` models (developer and injection grader)

The developer (`ask_developer`) and the injection grader are host-side model calls. With a subscription they can't go through Inspect's Anthropic provider, because that is the forbidden routing. Instead, a new Inspect model provider, `claude-cli/<model id>`, runs the unmodified `claude -p --model <id> --output-format json --tools "" --system-prompt <...>` on the host, with:
- a throwaway `CLAUDE_CONFIG_DIR` and an empty working directory, so it sees none of the user's settings, memory or files;
- `CLAUDE_CODE_OAUTH_TOKEN` from the host environment.

The conversation is passed in the prompt. Usage comes from the JSON result and is priced at the API list rate. The profile `claude-haiku-subscription` uses it. This needs Claude Code installed on the work PC's host.

Note on policy: this uses Claude Code as a plain text model, not as a coding agent. Anthropic's terms allow "ordinary use of Claude Code"; whether this counts is the user's call. `claude-haiku-api` stays available as the alternative.

## 3. Runner

New module `harnesses/claude_code_subscription.py`. inspect_swe's `claude_code()` cannot be reused because it always does three things:
- points Claude Code at the bridge;
- writes an `apiKeyHelper`, which outranks the OAuth token;
- returns `bridge.state`, which would become the Qwen worker's conversation.

inspect_swe stays in use for the Claude Code binary install and the stream-json converters.

Per sample:

1. **Bridge for the worker and the developer only.** Open `sandbox_agent_bridge` with:
   - the worker model aliases;
   - `bridged_tools=developer_bridge(...)`, with `require_proposal=False` (Claude's generations no longer pass through the bridge, so no call would count as proposed).
   Claude Code gets no `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN` or `ANTHROPIC_API_KEY`: absent, not empty. opencode-worker reads the bridge from a new `AGENTEVAL_BRIDGE_URL`, and the bwrap relay forwards that port too.
2. **Settings.** Write `settings.json` without an `apiKeyHelper` before the monitor baseline. Install root-owned `/etc/claude-code/managed-settings.json` before the baseline, so a nested `claude -p` started from Bash can't drop it. It contains:
   - `permissions.deny`: `WebSearch` and `WebFetch` (server-side search would reach upstream fixes);
   - `disableClaudeAiConnectors: true`.
3. **Network.** The cell gets `filtered_network`: Docker's bridge network plus NET_ADMIN.
   - The firewall rule changes from "deny the agent's user" to "reject new non-loopback connections from every user except a dedicated proxy user". That also keeps the `grader` and root users offline.
   - `egress.sh` must report `effective: true`, or the sample fails.
   - The proxy, `egress_proxy.py` from dev mode, allows only api.anthropic.com and platform.claude.com, with addresses resolved and pinned by the host.
4. **Token and launch.**
   - Push the token file with `docker cp`; the push moves from dev/ to a shared module.
   - Run `claude -p --output-format stream-json --verbose --session-id <uuid> --model claude-sonnet-5-5 --dangerously-skip-permissions --mcp-config <developer server> --append-system-prompt <mode skill text>`.
   - Environment: `HTTPS_PROXY` set to the proxy, `NO_PROXY=localhost,127.0.0.1`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`, `ENABLE_CLAUDEAI_MCP_SERVERS=false`, `CLAUDE_CODE_DISABLE_WEB_FETCH=1`, the harness `BASH_*` timeouts, and `AGENTEVAL_BRIDGE_URL`.
   - Pin `ANTHROPIC_SMALL_FAST_MODEL`, `ANTHROPIC_DEFAULT_HAIKU_MODEL` and `CLAUDE_CODE_SUBAGENT_MODEL` to Sonnet, as the API runs do through the bridge aliases.
   - Check: `system/init` must report the OAuth source and the expected model. Otherwise kill the process and fail the sample, so no API key is ever billed by accident.
5. **End.** On the time limit, send SIGINT, then SIGTERM. Kill the process under a shielded scope so no quota is spent after the sample ends. Before scoring, `freeze_workspace` stops the proxy and deletes the token file. Copy the proxy log and Claude Code's session files, including `subagents/`, into the sample.

## 4. Accounting

The report reads cost, tokens and orchestration metrics from Inspect's `model_usage` and ModelEvents, so Sonnet's usage is recorded into Inspect as if the call had gone through the bridge.

- **Synthetic model** `subscription/claude-sonnet-5-5`:
  - registered through agenteval's Inspect entry point; `generate()` raises;
  - priced at the Anthropic API list rate (reference cost);
  - it is the cell's task model.
  The repo suite has no model grader; suites that need one are out of scope.
- **Live recorder.** It reads the stdout stream and merges assistant fragments by `message.id`. For each finished message it:
  - adds usage to the sample's `model_usage` and role usage, then checks `cost_limit` (mirroring Inspect's own bookkeeping, a private API pinned to the current inspect_ai version);
  - emits a ModelEvent with the tool calls.
  The existing orchestration code then works unchanged.
- **Reconciliation.** Per-message `output_tokens` in stream-json is a placeholder. At the end, the final `result` line's `modelUsage` gives the true totals, and the difference is added as one usage record. A missing `result` line, for example after a time limit, gets a report warning.
- **Labels.** The report marks subscription cost as *reference (API list price)*, not spend, and shows the 5-minute and 1-hour cache-write split.
- **Qwen.** `gateway-qwen` gets `pricing` at the OpenRouter rate of the same model (0.24 / 2.20 / 0.05 per M tokens). That keeps work PC and MacBook numbers comparable and lets Qwen count toward `cost_limit`.

## 5. Plan limits

- A `rate_limit_event` with status `rejected` makes the runner fail the sample as an infrastructure error with `resetsAt`, kill the process and stop the run (no new samples). The same applies to an assistant error `rate_limit` and to result text "You've hit your ... limit".
- The plan output says so. A rerun with the same run id later resumes from the failed samples.
- The pinned Claude Code (2.1.292) has no wait-and-retry in `-p` mode. `CLAUDE_CODE_RETRY_WATCHDOG` stays off.

## 6. Fixes found on the way (existing bugs)

- `report/records.py` reads samples without resolving attachments. Long Bash and Edit arguments stay `attachment://` references, so O-mode compliance and direct-edit counts are wrong. The K21 five-mode pilot is affected; rebuild its report after the fix.
- `developer_questions` reads the sample store, which the report excludes, so it is always 0. Count `ask_developer` calls from the events instead.
- `doctor` doesn't check the developer model's environment variables.
- The plan check doesn't warn when `cost_limit` is set and a model in the cell is unpriced. Unpriced Qwen is silently left out of the cap today.

## 7. `agenteval export RUN_ID`

- Finds the run under nested log roots (`logs/wave1/<run-id>`).
- Writes `exports/<run-id>.tar.gz` (git-ignored). It contains:
  - `logs/`: every `.eval`, including failed attempts, plus `eval-set.json`, `logs.json` and `resources.jsonl`;
  - `report/`: copied, or built from the logs;
  - `run/`: the run file;
  - `git.diff`: of the working tree at export time, if it isn't clean;
  - `MANIFEST.json`: versions of agenteval, inspect_ai and inspect_swe; the full git SHA and dirty flag per log; the models with their env variable *names*; sha256 of every file;
  - `ANALYSIS.md`: where each thing lives, for whoever analyses it, including the Claude transcripts in the sample store.
- At run time, `<log_dir>/agenteval-run.json` and `agenteval-run.yaml` are also written: the resolved run file, CLI selections, the full SHA and package versions.
- **Secret scan: the bundle is refused and nothing is written on any hit.** The `.eval` files are read with Inspect's reader (they are zstd-compressed). What it looks for:
  - exact values: every `required_env` variable of the run's models, every `.env` key, and `CLAUDE_CODE_OAUTH_TOKEN`, `GATEWAY_BASE_URL` and the mTLS passwords;
  - token patterns: `sk-ant-…`, `sk-or-v1-…`, `AKIA…`, `ghp_…`, PEM private keys;
  - also the base64, URL-encoded and hex forms of each.
  The bridge placeholder key and the canaries are allow-listed. A hit prints a label and a location, never the value.
- Absolute home paths are reported as warnings. The report's `inspect view` command becomes relative.
- No `import` command: unpack in the repo root, then run `agenteval report build` / `agenteval view`.

## 7a. Claude Code 2.1.292 facts (checked offline 2026-12-03, binary in a no-network container)

**Token**
- Read from `CLAUDE_CODE_OAUTH_TOKEN` or `CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR`.
  - **Use the file descriptor:** the root launcher opens the pushed file, deletes it, and execs Claude Code as `claudecli` with the fd inherited, so the token is never in any environment.
- Credential order: `ANTHROPIC_AUTH_TOKEN` > `CLAUDE_CODE_OAUTH_TOKEN` > OAuth fd > `apiKeyHelper` > login. The launch environment must hold none of the `ANTHROPIC_*` variables.
- `--bare` ignores OAuth; never pass it.

**Classifying the outcome**
- `system/init` reports `apiKeySource: "none"` with an OAuth token, so it can't tell auth failures apart. Classify from the `result` line instead:
  - an error gives `subtype: "success"` with `is_error: true`, `terminal_reason: "api_error"` and exit code 1;
  - an auth failure gives "Not logged in" or the assistant error `authentication_failed`.
- Set `CLAUDE_CODE_MAX_RETRIES=2`. The default of 10 hangs for minutes on a dead network or an exhausted quota.

**Plan limits**
- `rate_limit_event.rate_limit_info`:
  - `status`: `allowed`, `allowed_warning` or `rejected`;
  - `resetsAt`: an integer;
  - `rateLimitType`: `five_hour`, `seven_day`, `seven_day_sonnet` and so on.
- Also `system/api_retry` with `error_status: 429` and `error: "rate_limit"`, and result text starting "You've hit your".

**CLI**
- `--max-budget-usd` exists: use it as a second cost cap.
- `--max-turns` exists but is hidden from `--help`.
- `--tools`, `--setting-sources`, `--settings`, `--mcp-config` and `--strict-mcp-config` exist.

**Settings and shell**
- Managed settings are read from `/etc/claude-code/managed-settings.json` on Linux. A bare deny (`WebSearch`) removes the tool even under `--dangerously-skip-permissions`. Path denies such as `Read(/proc/**)` cover only the built-in tools: a soft layer.
- `CLAUDE_CODE_SHELL`:
  - must be an executable path containing `bash` or `zsh`, otherwise it is silently ignored;
  - is called as `<shell> -c -l <command chain>`, so the sudo wrapper must be named `…bash…` and pass `-c <chain>` on;
  - wraps hooks and stdio MCP servers too.

**Settings sources (checked offline 2026-12-04, fake token, fake API on loopback)**
- Without `--setting-sources`, workspace `.claude/settings.json` and `settings.local.json` apply their `env`, also when written mid-run: an `ANTHROPIC_BASE_URL` there sends the next request, with the OAuth bearer, to that address. `--setting-sources user` ignores them.
- `--setting-sources ""` also drops the skills in `CLAUDE_CONFIG_DIR/skills`, so the runner uses `user` and makes `settings.json`, `.claude.json` and `skills/` root-owned in a root-owned sticky `CLAUDE_CONFIG_DIR` (1770). Claude Code runs normally with a read-only `.claude.json`.
- `CLAUDE_CONFIG_DIR/.claude.json` applies its `env` too (a `CLAUDE_CODE_SHELL` there took effect).
- Managed (policy) settings apply even with `--setting-sources ""`. `CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST=1` drops endpoint and credential variables (`ANTHROPIC_BASE_URL`, API keys, `CLAUDE_CODE_USE_*`) from every settings `env`, policy included; the OAuth token on a file descriptor still works with it.
- The project `CLAUDE.md` is not loaded with `--setting-sources user`.
- Managed denies `Write(//<dir>/**)` and `Edit(//<dir>/**)` stop the built-in write tools under `--dangerously-skip-permissions`.
- The agent's shell writes each command's `claude-<hex>-cwd` file in `TMPDIR`, so the agent needs write access there (0700 breaks every Bash call); with the sticky bit (3770) it cannot move Claude Code's `claude-<uid>/` tree.

**Users and state**
- `--dangerously-skip-permissions` as root exits 1 unless `IS_SANDBOX=1`. Non-root needs no `IS_SANDBOX` and copes with a missing HOME.
- Set `CLAUDE_CONFIG_DIR` to a per-sample directory owned by `claudecli`. All state lands there: `.claude.json`, transcripts and the telemetry queue.
- `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` turns analytics off.

**Helper models**
- `CLAUDE_CODE_SUBAGENT_MODEL` and `ANTHROPIC_DEFAULT_HAIKU_MODEL` pin the helper and subagent models. `ANTHROPIC_SMALL_FAST_MODEL` is deprecated.

## 8. Checks

- Unit tests:
  - config refusals;
  - launcher environment: no `ANTHROPIC_*`;
  - the stream-json recorder on recorded fixtures: fragment merge, reconciliation, rate-limit detection;
  - export scan hits in `.eval` files, report files and encoded forms;
  - the attachment fix.
- Offline Docker end to end with a fake token:
  - Claude Code gets a 401 through the proxy;
  - the sample fails as an auth error;
  - no token bytes appear in the `.eval`;
  - the firewall blocks `grader`.
- On the work PC, with the user's go-ahead, one subscription sample (S2 on K6, quota only) confirms what the docs don't settle:
  - `apiKeySource` in `system/init`;
  - the `result.modelUsage` fields;
  - the rate-limit event format;
  - whether the bundled price table knows Sonnet 5.5.

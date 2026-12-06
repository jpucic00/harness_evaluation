# Orchestration modes and real-repository capability plan

Purpose: a company presentation showing how different orchestration setups are evaluated, so only realistic setups that developers would install and use are included.
Status: plan only (2026-11-25), revised after review and after the user's mode, repo, egress and hardware decisions of 2026-11-25 (section 6.6). Nothing here is built yet. Repo state: `main` at 75bd444.
Inputs: five research notes (codebase fit, orchestration catalogue, evaluation methodology, repo candidates, mined PR tasks for Keycloak, NestJS and prometheus/client_golang) and three reviews (feasibility, grading validity, completeness).
Labels used below. **Estimate**: not measured. **Needs verification**: the research flagged it as uncertain. **Authored**: we write it, there is no upstream PR.

---

## 1. Goal: what the baseline should answer

The current capability cases (cap-01..cap-19) are small synthetic Python repos. They are at ceiling: Sonnet 5.5 with OpenCode/Qwen workers solved 18/19, about 75 s per sample, $6.91 per full run ($5.85 Sonnet, $1.06 Qwen). At ceiling they cannot tell setups apart, and they do not look like real developer work. This plan replaces them with real-repository tasks for orchestration comparisons. The small cases stay as a fast regression suite.

**Headline view:** a Pareto plot of resolve rate (with CI) against $ per attempted sample, per model × orchestration mode × complexity level (L1-L4). Cost per resolved task is reported next to the resolve rate, never on its own, because it is unstable at low resolve rates and favours cheap, weak modes. Qwen cost is notional, so every cost figure is shown at 2-3 notional Qwen rates (sensitivity), plus raw tokens and, where the gateway exposes them, GPU-seconds. Environment is held fixed at docker-ubuntu `-none`. The `-bwrap` axis is out of scope for this run (section 2.4).

**Which modes are in scope** (decided 2026-11-25). Only setups a developer can set up on their own machine and use without friction: one script or one Claude Code skill on top of Claude Code or OpenCode. They need not be for everyday work, but a developer might need them at some point. Section 2.2 lists the kept modes and, in one table, the excluded ones with reasons. Each Claude-led mode is packaged as a skill plus the worker script, so the modes that win come with a setup ready to hand out to developers.

The baseline should answer these questions:

| # | Question | Comparison that answers it | Wave |
|---|---|---|---|
| B1 | How good is Qwen alone on real work, at each level? | S1 (OpenCode+Qwen) per level | 1 |
| B2 | What is the quality ceiling and the reference cost? | S2 (Claude Code+Sonnet) per level | 1 |
| B3 | Can Claude hand the code changes to Qwen and keep S2 quality? | O1-implement and O3 vs S2, paired per task | 1 |
| B4 | Does handing only the codebase research to Qwen cut Claude cost at equal quality? | O1-explore vs S2: resolve rate and cost by model | 1 |
| B5 | Which mode gets closest to S2 quality for the lowest cost? | All kept modes vs S1, S2 and O10 (`opusplan`), paired per task | 1-2 |
| B6 | At which level does delegation to Qwen stop working? | Resolve rate, worker failures and failure classes per level, per mode | 1 |
| B7 | Is "Qwen first, Claude when needed" safe? | O5 false-accept rate and gate precision per gate variant; O4 approve precision; review and escalation compliance (section 2.3) | 2, only if the S1 go/no-go passes |
| B8 | Does Claude delegate on large repos when it is not told what to delegate? | O1-auto worker_calls and line share | 2 |
| B9 | What does "resolved" leave out? | Mergeability rubric (resolved samples only) and static-analysis deltas next to the pass rate | 2 |

The earlier harness-vs-model question (Claude Code driven by Qwen, OpenCode driven by Sonnet) is dropped together with S3 and S4 (section 2.2, excluded modes). This was accepted on 2026-11-25.

Every cell reports: resolve rate (mean pass@1 over epochs, with a task-resampling CI), pass^k, $ per attempted and per resolved sample split by model, wall time, failure classes (section 4.5), orchestration metrics and delegation compliance (section 2.3). Modes are compared on **paired per-task differences**, not on pooled rates.

**Pre-registered primary contrasts** (Holm-corrected; everything else is exploratory):
1. O1-implement vs S2 (does delegating implementation reach ceiling quality?)
2. O1-explore vs S2 (does delegating research save cost at equal quality?)
3. O3 vs O1-implement (one spec vs iterative delegation)
4. O1-implement vs S1 (does the orchestrator lift Qwen?)

Wave 2 pre-registers its own contrasts (for example O5 vs S2, O1-auto vs O1-implement, O10 vs S2) before it runs.

Design constraints taken from the research and reviews:
- Real-repo tasks must land around **30-70% success for the best setup**. Ceiling and floor effects remove statistical power.
- At least **30 admitted coding tasks × 5 epochs on which both compared modes run** are needed to detect gaps of about 15 points (section 4.6). One epoch can only show gaps of 25-30+ points. Expect 20-30% admission attrition, so mine about 45-50 coding candidates.
- Graded samples run with **no egress**. All toolchains and dependency caches must be baked into images. Every task is a public merged PR, so network access would let the agent fetch the fix (section 3.1, Egress).
- The host Mac has **24 GB RAM and 10 CPUs**; Docker Desktop currently gets **8 GB**. A Keycloak sample probably needs 3-3.5 GB or more (estimate). Compute, not money, is the binding limit for the Keycloak tier. Raising Docker Desktop to about 16 GB is the first option (section 6.3).
- **Build a minimum viable slice first** (section 2.4). The full plan is weeks of engineering before the first comparable number.

---

## 2. Orchestration modes

### 2.1 Building blocks that already exist

- **One Inspect bridge serves both models.** The request's model name selects the model: an exact `model_aliases` match first, otherwise the task model. `report/economics.py` already reports cost per model.
- **Worker runners:**
  - `runner: opencode`: `/usr/local/bin/opencode-worker "<task>"` runs `opencode run` on Qwen. It has `</dev/null`, `<think>` stripping and a quiet watchdog (`AGENTEVAL_WORKER_QUIET_LIMIT`, 180 s, exit 124). The watchdog **only covers the wait for OpenCode's first output**; after the first line there is no time limit at all. Each call is a new session with no memory of earlier calls.
  - The worker config written by `opencode-worker.sh` declares the worker model with no `limit.context`/`limit.output` and no reasoning options, so OpenCode treats it as context 0, output 0, reasoning off. S1 uses the catalog entry with real limits. The worker therefore cannot compact on large tasks and runs with different settings than S1. Fixing this is a wave-1 prerequisite (I14).
  - `runner: claude_code`: custom subagents in `~/.claude/agents`, routed via `CLAUDE_CODE_SUBAGENT_MODEL`. No kept mode routes subagents to Qwen (O2 is excluded, section 2.2). S2 keeps Claude Code's built-in subagents (such as Explore) on Claude models, as in everyday use. The tool is called `Agent` in 2.1.x; metrics match both `Agent` and `Task`. The stale `delegation_note` in `claude_code.py` ("the Task tool") only matters if a Qwen-subagent mode comes back.
- **Delegation text today** is appended to the system prompt through `subagents.instructions`. The kept Claude-led modes move to Claude Code skills instead (section 2.2, Packaging; item I17).
- **Claude Code's built-in `opusplan` model setting:** Opus in plan mode, Sonnet otherwise, chosen with one `/model` choice. Basis for O10. How agenteval selects it is open, because agenteval reserves `model` (needs verification).
- **OpenCode's built-in `plan` agent** is read-only. Whether `opencode run --agent plan` exists in the pinned OpenCode 1.19.3 needs verification in P0; O1-explore depends on it.
- **Factory options we have not used yet** (validated by `check_options`):
  - Expressible in YAML profile `options`: `claude_code` `disallowed_tools`, `opus_model`/`sonnet_model`/`haiku_model`, `effort`, `permission_mode`. Check that every name in `disallowed_tools` (notably `MultiEdit`) still exists in Claude Code 2.1.292.
  - **Not profile-only:** `filter` and `bridged_tools` are Python callables or specs; `check_options` accepts the key but YAML cannot supply the value. Soft budgets therefore exist only in Python code, not in in-guest modes. No kept mode uses them now that the pipeline harness is dropped (below). `model_aliases` given as YAML strings bypass `build_model`'s gateway connection settings (`proxy: direct`), so any new alias needs code, as `subagent_routing` does.
- **Constraints:**
  - `subagents` is only allowed with `agent: claude_code` (`config.py`). This blocks O6, O4 and O5, where OpenCode leads and calls Claude (item I18).
  - bwrap cannot nest, so workers start the binary directly.
  - Under bwrap, `/tmp` is private to each `sandbox-exec` call.
  - A tripped Inspect `token_limit`/`cost_limit`/`time_limit` **cancels the sample** instead of raising an exception. Escalation therefore cannot hang off an Inspect limit. O5 escalates when Qwen finishes (gate hook, section 2.2); a Qwen run that uses up the sample limit is cancelled with no escalation and is counted as a missed escalation.
  - Never use the factory `attempts` option. It re-prompts from the task scorer, which would leak hidden grading to the agent.
  - Claude Code's Bash tool times out at 2 min by default and 10 min maximum. `BASH_MAX_TIMEOUT_MS` may raise the maximum above 600000 (needs verification in P0). The variables go in harness `env` and, for `-bwrap`, in `env_passthrough` (the `BASH_` prefix is not in `ENV_PREFIXES`). Seeding them in `~/.claude/settings.json` is not an option: `SEEDED_SETTINGS` is fixed byte-for-byte for the monitor baseline.

Every kept mode is built **in-guest**, the way a developer would install it:
- Claude controls the flow and delegates through the worker script, steered by a skill (O1 variants, O3, O11, O8).
- OpenCode + Qwen leads and calls Claude through a script: on its own judgement (O6, and the instruction layer of O4), or triggered by an OpenCode plugin hook when Qwen tries to finish (the hook layer of O4, and O5; section 2.2, Gate plugin).
- Skill-steered modes depend on the lead model following the skill, so compliance is measured (section 2.3). The hook-enforced modes do not depend on Qwen's judgement for the trigger, but have a measured bypass (the ungated finish).

**Host pipeline: dropped (decided 2026-11-25).** The earlier plan built O4 and O5 as a new `agent: pipeline` harness that chained `inspect_swe.opencode` and `inspect_swe.claude_code` stages in Python. It is no longer needed: an OpenCode plugin plus two guest scripts give the same control flow inside the sample, and that is what a developer would actually run. A host-side pipeline could still be built later as an optional control arm, to separate "the mechanism works" from "where it runs"; it is not planned.

**Equal time budget.** Every mode gets the same wall-clock `time_limit` per task. In O4 and O5 the review rounds and the takeover run inside that same budget, so the per-task limit must leave room for them (the 900 s config default is too short; repo tasks set their own limit, section 5.1). If a gated mode needs more on a task, every mode on that task gets the larger limit. The budget is recorded per sample, and timeout rates are reported per mode (section 4.5), so a comparison does not silently measure timeouts.

### 2.2 Catalogue

Selection criterion (decided 2026-11-25): a mode stays only if a developer can set it up on their own machine and use it without friction, with one script or one Claude Code skill on top of Claude Code or OpenCode. Mode IDs are kept from earlier drafts, so the numbering has gaps.

| ID | Mode | Base | Who edits | Hypothesised $ split Claude/Qwen | Build cost | Wave |
|---|---|---|---|---|---|---|
| S1 | OpenCode + Qwen solo | - | Qwen | 0/100 | exists (run file) | 1 |
| S2 | Claude Code + Sonnet solo, with its built-in subagents (such as Explore) as in everyday use | - | Claude | 100/0 | exists | 1 |
| O1-explore | Claude sends read-only codebase research to the Qwen worker and makes every edit itself | S2 | Claude | 50-80 / 20-50 | skill; worker read-only mode (`--agent plan`, checked in P0) | 1 |
| O1-implement | Claude plans and reviews, the Qwen worker makes the code changes (the old mandatory O1) | S2 | Qwen (Claude may slip) | ~85/15 seen on small tasks | skill (the text exists today as `subagents.instructions`) | 1 |
| O1-auto | Worker available, no instruction about what to delegate (the old O1-voluntary) | S2 | open | unknown; ~100/0 on small tasks, where Sonnet never delegated | skill | 2 |
| O3 | Plan-then-execute: one spec, one worker run, Claude verifies | S2 | Qwen | 60-80 / 20-40 | skill plus worker `-f` | 1 |
| O4 | Reviewer loop: Qwen implements, Claude reviews before Qwen may finish, at most R rounds | S1 | Qwen | 20-50 / 50-80 | O6's Claude-in-OpenCode infrastructure (I18) plus `claude-review` script and gate plugin (I15) | 2, if the S1 go/no-go passes |
| O5 | Cascade: Qwen first, Claude takes over if the visible-test gate fails | S1 | Qwen, then Claude | depends on escalation rate | I18 plus `claude-takeover` script, gate plugin (I15), `visible_check` and gate variants | 2, if the S1 go/no-go passes |
| O6 | Advisor: OpenCode + Qwen leads and consults Claude via `claude -p` | S1 | Qwen | 5-30 / 70-95 | new harness code plus guest script (I18, shared with O4 and O5) | 2, if the S1 go/no-go passes |
| O8 | Parallel fan-out in git worktrees | S2 | Qwen, Claude merges | like O1-implement plus merge overhead | guest script plus skill | 3 |
| O10 | `opusplan`: Claude Code's built-in setting, Opus plans and Sonnet executes. Replaces the old O10 (same-session split with Qwen executing) | S2 | Claude | 100/0 (split between Opus and Sonnet) | model setting; selecting it in agenteval needs verification | 2 |
| O11 | Test-first: Claude writes failing tests, the Qwen worker implements | S2 | Claude tests, Qwen code | 30-60 / 40-70 | skill | 2 |

The splits are hypotheses. The only measured one is O1-implement on small tasks, where Sonnet was $5.85 of $6.91. Orchestrator overhead dominates on small tasks. On large repos, the modes that can shift spend are the ones that move **exploration** tokens to Qwen: O1-explore, O4, O5, O6. O3 does not: Sonnet explores and writes the spec, so O3 can only save orchestrator turns during implementation.

**Opus 5.5 orchestrator row.** Sonnet 5.5 stays the model for S2 and the default orchestrator. An Opus 5.5 row runs in wave 2 on a limited set: S2 with Opus, and the best wave-1 hybrid with Opus as orchestrator. Every extra model multiplies the matrix. How far to reduce sample counts is still to be discussed with the user (section 6.6).

#### What differs from the base

| Mode | Base | Kind of difference | What changes |
|---|---|---|---|
| O1-explore | S2 | prompt/skill only | Skill: send research to the worker with the shared script's read-only flag (I14); Claude makes the edits |
| O1-implement | S2 | prompt/skill only | Skill: all code changes go through the worker |
| O1-auto | S2 | prompt/skill only | Skill describes the worker; no rule about what to delegate |
| O3 | S2 | prompt/skill only | Skill: one spec, one worker run (at most one corrective call), verify. Uses the worker's `-f` flag; the call limit is stated in the skill and checked as compliance |
| O11 | S2 | prompt/skill only | Skill: failing tests first, then the worker implements |
| O10 | S2 | model setting only | `opusplan` instead of Sonnet |
| Opus row | S2, or the best wave-1 hybrid | model setting only | Opus 5.5 instead of Sonnet as orchestrator |
| O8 | S2 | script feature | `opencode-fanout`: K workers in K worktrees, then Claude merges |
| O6 | S1 | infrastructure/code | `claude` binary in the OpenCode image, routed through the bridge; `config.py` today only allows subagents with `agent: claude_code` |
| O4 | S1 | O6's infrastructure plus an instruction and a plugin hook | Two layers: the instruction tells Qwen to run `claude-review` (read-only `claude -p`) before finishing; the plugin runs it only if the current code was not reviewed yet. No double reviews |
| O5 | S1 | O6's infrastructure plus a plugin hook | When Qwen finishes, the plugin runs the visible tests (deterministic, not Qwen's choice); if they fail, `claude-takeover` (`claude -p` with edit permissions) continues in the same workspace |

The Claude-led modes (O1-explore, O1-implement, O1-auto, O3, O11) are S2 plus the same `opencode-worker` script; between them only the skill differs. The shared script gains a `-f` flag, a wall limit, an optional call cap and a read-only flag (I14); every Claude-led mode gets the same script, so these are not per-mode differences. This makes the Claude-led family a clean experiment: only the orchestration instructions change. The consequence is that delegation compliance must be measured per sample: worker calls, the share of changed lines written by Qwen, and for O1-explore that the worker stayed read-only (section 2.3). Without it a mode can silently behave like S2, and its comparison measures nothing.

#### Packaging

Each Claude-led mode is packaged as a Claude Code skill plus the `opencode-worker` script, installed in the image the way a developer would install it. The eval then tests exactly what would be handed to developers, and each winning mode comes with a ready-to-hand-out setup. Today agenteval appends the delegation text to the system prompt through `subagents.instructions`; moving to skills is infrastructure item I17. Needs verification: the install location under `~/.claude/skills` against the boundary-monitor baseline and the fixed `SEEDED_SETTINGS`; whether the skill is reliably loaded and used in headless runs, and how the task prompt invokes it. Repo-level `.claude/skills` shipped by Keycloak are a separate matter (section 3.1, Repo agent files).

The Qwen-led modes O4 and O5 are packaged as one dependency-free OpenCode plugin file plus the `claude-review` and `claude-takeover` scripts (section 2.2, Gate plugin). The same files are handed out to developers.

#### Excluded modes and why

| ID | Mode | Why excluded (2026-11-25) |
|---|---|---|
| S3 | Claude Code harness driven by Qwen | Developers would not run Qwen alone inside Claude Code. The harness-vs-model question goes with it |
| S4 | OpenCode + Sonnet | No Claude models inside OpenCode |
| O2 | Claude Code native subagents on Qwen | Needs an Anthropic-to-OpenAI proxy and has Qwen driving Claude Code tools, the same problem as S3 |
| O7 | Best-of-N with a Claude judge | Large overhead (N parallel builds); a developer would not review 3 Qwen outputs |
| O9 | Exploration delegation via native subagents | Replaced by O1-explore, which uses the worker script |
| old O10 | Same-session split with Qwen executing | Replaced by the built-in, Claude-only `opusplan` (new O10) |
| S5 | Claude Code + Haiku-class solo | Removed by the user on 2026-11-25 |

The S3/O2 go/no-go gate is removed. The S1 go/no-go stays and gates O4, O5 and O6.

#### S1. OpenCode + Qwen solo (floor)
- **Flow:** `inspect_swe.opencode` on the task.
- **Implementation:** `config/harnesses/opencode-{none,bwrap}.yaml` with `models: [gateway-qwen]`. gpt-oss-120b and devstral-2512 as extra rows on the Go slice in wave 2.
- **Hypothesis:** this is the cost and quality floor that every hybrid must beat.
- **Risk:** `gateway-qwen` has no `pricing`, so cost shows as "unknown". Set a notional internal rate in `config/models/gateway-qwen.yaml` before any run, and report at 2-3 rates.
- **Go/no-go role:** S1 on about 5 Go/Keycloak L1-L2 tasks (phase P1b) decides whether the Qwen-first modes (O4, O5, O6) are worth building for a tier. If S1 is below about 15% at L2 on a tier, drop them for that tier and keep the Claude-led modes. On Keycloak only O5 is planned (section 2.4), so there the gate decides O5 alone.
- **Metrics:** resolve rate, tokens, wall time.

#### S2. Claude Code + Sonnet solo (ceiling)
- **Implementation:** `claude-code-{none,bwrap}.yaml` with `claude-sonnet-bedrock`.
- **Built-in subagents:** Claude Code's own subagents (such as Explore) stay enabled, because they are part of the everyday default. Which Claude model they run on needs verification; the per-model cost split shows it.
- **Hypothesis:** this is the quality ceiling and the cost reference. Every hybrid is reported as "% of S2 quality at % of S2 cost".

#### O1. Orchestrator to OpenCode worker (common part of O1-explore, O1-implement, O1-auto)
- **Flow:** Sonnet runs in Claude Code with the `opencode-worker` script and one skill. The skill decides what goes to the worker (variants below). Each worker call is a new Qwen session.
- **Implementation:** `config/harnesses/claude-code-opencode-{none,bwrap}.yaml`, `harnesses/claude_code.py` (`install_claude` → `render_worker`), `guest/templates/opencode-worker.sh`, plus one skill per variant (I17). All three variants use the same worker script.
- **Shared risks:**
  - Shell quoting: the expansion of `$`, backticks and quotes happens in Claude's double-quoted Bash command line, and a single argument over 128 KiB fails with E2BIG (Linux `MAX_ARG_STRLEN`). Fix: add `opencode-worker -f <file>` and tell Claude to use a quoted heredoc.
  - The worker loses context between calls.
  - A worker that hangs after its first output line runs unbounded. When Claude's Bash tool times out, the backgrounded `opencode` child may be orphaned and keep editing the workspace while Claude starts the next worker. Fix: a total wall limit (`AGENTEVAL_WORKER_TIME_LIMIT`, set below the Bash timeout), OpenCode in its own process group (`setsid`), the group killed on timeout or EXIT, and a test that kills the parent shell and checks no `opencode` remains.
  - A worker call that includes Maven builds can exceed the Bash maximum. Raise `BASH_MAX_TIMEOUT_MS` (for example 1800000, verified in P0) or run the worker in the background with polling.
  - Claude may ignore the skill and behave like S2 (section 2.2, What differs from the base).
- **Metrics:** worker_calls, worker_line_share, orchestrator_direct_edits, delegation_compliance per variant, worker_timeouts.

#### O1-explore. Research to the worker, Claude edits (wave 1)
- **Flow:** Claude sends read-only codebase research (where X lives, how Y works, which call sites exist) to the worker and gets a summary back. Claude makes every edit itself, runs the tests and finishes.
- **Read-only worker:** OpenCode's built-in `plan` agent via `opencode run --agent plan`. That the flag exists in OpenCode 1.19.3 needs verification in P0. Fallback: the read-only instruction to the worker plus a check that the worker changed no files (per-call before/after tree in the worker log, section 2.3).
- **Hypothesis:** on large repos exploration tokens dominate Claude's input. Moving them to Qwen could cut Claude cost while keeping S2-level quality, because Claude still writes the code.
- **Risks:** Claude re-reads the files anyway (double cost); wrong summaries mislead Claude; Qwen invents paths.
- **Metrics:** worker_calls, builtin_subagent_calls (Explore use is drift towards S2), worker read-only violations (must be 0), **redundant_reads** (files Claude read after the worker already covered them), orchestrator_input_tokens.

#### O1-implement. Claude plans and reviews, the worker edits (wave 1)
- **Flow:** Sonnet explores, writes instructions and runs `opencode-worker`. Qwen edits. Sonnet reviews, runs tests and sends corrections. This is the old mandatory-delegation O1.
- **Hypothesis:** a strong orchestrator plus a cheap worker approaches S2 quality at lower cost. On small tasks this was false for cost.
- **Risks:** Claude silently does the edits itself; the worker loses context between calls.
- **Metrics:** worker_line_share, orchestrator_direct_edits, delegation_compliance.

#### O1-auto. Claude decides what to delegate (wave 2)
- **Flow:** the skill describes the worker but says nothing about what to delegate.
- **Hypothesis:** Sonnet never delegated voluntarily on the small synthetic tasks. Whether it delegates on Keycloak-sized tasks, and what it delegates, is a finding in itself.
- **Metrics:** worker_calls, worker_line_share, and whether calls were research or edits. No compliance target.

**Optional wave-2 extras**, only if capacity allows; they must not crowd out the main modes:
- **O1-hard:** O1-implement plus `options.disallowed_tools: [Edit, Write, MultiEdit, NotebookEdit]` (names checked against 2.1.292). Claude can still write files through Bash, so compliance is still measured. This is a harness option, not a skill, so it is further from what a developer would install.
- **O1-continue:** keeps the worker session across calls via `opencode run --continue/--session`. Needs verification that OpenCode 1.19.3 has these flags.
- **Worker-model variants** (gpt-oss-120b, devstral-2512), Go slice only: same orchestrator, different worker model.
- **O1-enforced** (low priority): O1-implement plus Claude Code hooks that enforce delegation. A PostToolUse hook logs `opencode-worker` calls (with exit codes) and Claude's own Edit/Write calls; the Stop hook blocks with `{"decision":"block","reason":...}` only when the diff is non-empty and no successful worker call followed Claude's last own edit. Mechanics verified offline on 2.1.292 in `-p`. The hook keeps its own counter and logs every block, because after Claude Code's built-in cap of 8 consecutive continuations the run still ends as `subtype: success` (the count resets whenever Claude calls a tool). Never run with `--bare`, which disables hooks. Not a security boundary (a trivial worker call satisfies it). Realistic as a developer setup (hooks in `.claude/settings.json` or a plugin bundling them with `opencode-worker`), but it changes the setup under test, so it is reported separately and never replaces prompted O1-implement, whose compliance the transcript already measures.

#### O3. Plan-then-execute
- **Flow:**
  1. Sonnet explores read-only and writes a full spec: files, exact changes, tests, acceptance criteria.
  2. It runs `opencode-worker -f <spec>` once.
  3. Sonnet verifies (diff plus visible tests), with at most one corrective call.
- **Implementation:**
  - A skill with the phase instructions (I17), on the same profile as the O1 variants. No `disallowed_tools`, so the difference to the other Claude-led modes stays in the skill; compliance is measured instead (section 2.3).
  - Worker changes, shared by all Claude-led modes: a `-f` flag and a call cap (`AGENTEVAL_WORKER_MAX_CALLS`, a counter file, a clear error past the cap). Expose the cap as `subagents.max_calls` in `config.py` and `config/schema/harness.schema.json`, unset by default. The main O3 run does not set it, so O3 shares the O1 profile and differs only in the skill; the skill states the limit (one call plus one corrective call) and compliance checks it (section 2.3).
  - Depends on the same worker hardening as O1 (wall limit, process group, model limits).
- **Hypothesis:** most of Claude's value is the spec. Fewer Sonnet turns and a smaller orchestrator context should not lose much quality.
- **Risks:** the spec exceeds the worker's context; the worker deviates from the spec; the single worker call is long (Bash timeout, see O1).
- **Metrics:** spec size, rounds, worker_line_share, orchestrator_input_tokens.

#### Gate plugin (shared by O4 and O5; decided 2026-11-25)
O4 and O5 run inside the OpenCode sample as one OpenCode plugin plus a guest script each. There is no host pipeline harness (section 2.1). Facts below were verified offline against the real OpenCode 1.19.3 linux-arm64 binary with a mock model (`--network none`) and in the 1.19.3 source, unless marked otherwise.
- **Hook: the awaited `experimental.text.complete`, not `session.idle`.**
  - `session.idle` does not work headless: under `opencode run` the process exits on the first idle, so a follow-up sent from an idle handler is stored but never answered. It does work under `opencode serve` (and so probably the TUI); whether `text.complete` also gates in the TUI needs verification.
  - `text.complete` runs at every assistant `text-end` and blocks the session loop until it returns (tested up to 100 s). A message added from it with `client.session.prompt({noReply: true, agent, model, ...})` keeps the loop going: two review rounds and a tool-call turn before the final turn were verified.
- **Rules for the hook:**
  - Act only on the final turn: skip messages that have tool parts (with openai-compatible streams `text-end` arrives after the tool-call events, so this works), and act only on the root session, because subagent sessions fire the hook too. The field to check (probably `parentID`) needs verification.
  - Never throw: a rejected hook promise aborts the run with exit 1. Wrap everything in try/catch and run commands with `` $`...`.cwd(dir).env({...}).nothrow().quiet() ``. The plugin's `$` does not get the `shell.env` hook's environment, so `.env` is passed explicitly.
  - Never call `session.prompt` without `noReply` inside the hook: that deadlocks (verified, the run hit its timeout).
  - Pass `agent` and `model` explicitly in an injected prompt; otherwise OpenCode uses the default agent.
  - Bound every step: OpenCode puts no timeout on hooks. Each script wraps `claude` in `timeout`; the outer bound is the sample `time_limit`, whose hit cancels the sample.
  - Log every gate event to `<ws>/.git/agenteval/gate.jsonl` (`{ts, kind, round, tree, exit, ...}`). The `event` hook logs `session.idle`, which is how ungated finishes are found.
- **Known gap, measured, not prevented: the ungated finish.** If Qwen's final turn has no text part, the hook never fires and the gate is skipped (verified for an empty reply; reasoning-only needs verification). The fire-and-forget `event` hook cannot block, so this cannot be closed inside OpenCode. The plugin logs an idle the gate never saw, and the scorer compares the final tree with the last reviewed or tested tree (section 2.3).
- **Install in the eval:**
  - OpenCode pinned to 1.19.3 (the hook name carries the `experimental.` prefix and may be renamed).
  - The plugin is one dependency-free JS file in a root-owned, read-only `OPENCODE_CONFIG_DIR`, installed before `snapshot_baseline`, so the agent cannot remove it. An agent-written project `.opencode/` can add plugins but not remove ours (`OPENCODE_DISABLE_PROJECT_CONFIG` would block those too, if wanted). OpenCode is never run with `--pure`.
  - Claude Code 2.1.292 in the OpenCode image, called as the real binary (not the `claude` wrapper; nested bwrap fails), routed through bridge `model_aliases`: the same infrastructure as O6 (I18).
  - Gate settings (mode, round cap, test command) are baked into the rendered files, because `clear_env` drops `AGENTEVAL_*`.
- **What a developer installs:** OpenCode 1.19.3 and a signed-in Claude Code; `~/.local/bin/claude-review` and `~/.local/bin/claude-takeover` (POSIX sh, need only `git`, `sh` and `claude`); `~/.config/opencode/plugins/review-gate.js` for a personal install, or `.opencode/plugins/review-gate.js` committed so a team shares it; a small `review-gate.json` with the mode (`review` or `cascade`), the round cap, the reviewer model and, for O5, the project's test command. An org can roll it out through the managed `plugin` array. Without dependencies the plugin loads offline (OpenCode's startup `npm install` of `@opencode-ai/plugin` only warns). `opencode --pure` switches it off, so it is a workflow aid, not a security control. The eval differs only in the root-owned install and the bridge routing.
- **Fallbacks if the hook breaks** (for example after a rename): O4 with the instruction layer only; O5 through a guest wrapper `opencode-cascade` that runs `opencode run`, then the visible tests, then `claude-takeover` if they fail. A developer can alias the wrapper, so neither fallback is a host pipeline.
- **Checks before P4** (offline with a mock model first, then `--limit 1` per the cost-first rule). All need verification:
  1. The plugin loads from a root-owned `OPENCODE_CONFIG_DIR` (verified so far only from `~/.config/opencode` in plain Docker; under bwrap too if `-bwrap` cells are ever added).
  2. The final-turn gate works with the real bridge and Qwen through the `openrouter` provider: `text-end` ordering, the root-session filter when the task tool spawns subagents, and how often empty or reasoning-only finishes cause ungated finishes.
  3. Guest `claude -p` 2.1.292 authenticates with `sk-none` or the seeded `apiKeyHelper` and routes only through the alias, with no calls on the bridge `"default"` route.
  4. `--tools "Read,Grep,Glob"` actually makes Glob and Grep available on Linux, and `--json-schema` returns `structured_output` through the bridge.
  5. The takeover under `acceptEdits` as the agent user: edits land in the workspace, the test allowlist works, and how `--max-budget-usd` behaves with a bridged model.
  6. Blocks longer than 100 s: the provider `chunkTimeout` (300 s default) does not fire (inferred from source, not tested), and the `time_limit` cancel path is acceptable.
  7. Reviewer and takeover markers parse from the events, and the bridge's main thread stays anchored on Qwen.
  8. Both models are registered, `total_cost` is present and the `by_model` split is correct.
  9. An ungated finish is logged and the scorer flags it.

#### O4. Reviewer loop: Qwen implements, Claude reviews (wave 2, only if the S1 go/no-go passes)
- **Flow (decided 2026-11-25): two layers, no double reviews.**
  1. Qwen (OpenCode) gets the task and works. Its instruction (AGENTS.md for a developer) says: before you finish, run `claude-review` and address what it reports.
  2. **Instruction layer:** if Qwen runs `claude-review` itself, the script reviews the current code and records the review's fingerprint (tree hash) with `trigger: agent`.
  3. **Hook layer:** when Qwen tries to finish (its final text turn in the root session), the gate plugin computes the current tree hash and checks the review log. If a review already covered exactly this tree, it does nothing. Otherwise it runs `claude-review` with `trigger: hook` and injects the findings as a `[agenteval-review]` user message (`noReply`), so Qwen continues.
  4. **Code changed after a review** (usually Qwen addressing findings), decided 2026-11-25: the hook reviews again, but **only the new changes**. A follow-up review gets `git diff <last reviewed tree> <current tree>` plus the previous review's findings, and checks two things: are the new hunks correct, and were the earlier findings resolved. It never re-reads code an earlier review already covered and that has not changed since. Reviewing the whole diff again would spend Claude tokens on a poorly built setup and distort the economics. The script still enforces a hard cap N on total reviews (default 3) as a safety limit. Claude keeps Read/Grep access to whole files, so it can still check how a new hunk interacts with unchanged code.
  5. The sample ends when Qwen finishes after its review, at the cap (`cap_reached` logged), or on a reviewer error or timeout, which fails open (`review_error` logged). Failing closed could loop, and the error is scored anyway.
  6. A review is skipped only if both layers fail: Qwen ignores the instruction **and** the hook misses (an ungated finish, a crash or a timeout). Both are measured (section 2.3).
- **`claude-review` script:**
  - Computes the workspace tree hash with a temporary index, so Qwen's index is untouched: `GIT_INDEX_FILE=$tmp git -c core.fsmonitor=false -c core.hooksPath=/dev/null add -A . && ... git write-tree`.
  - Pipes the diff for its scope (below) into `claude -p`, so Claude needs no Bash access.
  - Scope: the first review sees `git diff <base-commit> <tree>`; each later review sees only `git diff <last reviewed tree> <tree>` plus the previous findings.
  - Flags: `--model <alias> --tools "Read,Grep,Glob" --disallowedTools "mcp__*" --permission-mode dontAsk --max-turns 8 --output-format json --json-schema '{verdict: pass|fail, findings: [...]}' --no-session-persistence`. `--tools` removes every other built-in tool (a mock `Write` was silently blocked, verified on 2.1.292). The permission mode is always explicit: 2.1.292 defaulted `-p` to auto mode, whose classifier calls would also go through the bridge.
  - The prompt carries a marker line `agenteval-review id=<uuid> round=<n> tree=<sha> base=<sha>` and does not paste the task prompt verbatim, which could let the bridge treat the review thread as the main thread.
  - Environment as in `opencode-worker.sh`: strip `/v1` from `ANTHROPIC_BASE_URL`; `CLAUDE_CONFIG_DIR=$HOME/.claude`; `ANTHROPIC_DEFAULT_*`, `ANTHROPIC_SMALL_FAST_MODEL` and `CLAUDE_CODE_SUBAGENT_MODEL` all set to the alias, so no background call lands on the `"default"` route (served and billed as Qwen); `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` and `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1`.
  - Appends `{id, round, tree, trigger, verdict, findings, total_cost_usd, subtype}` to `.git/agenteval/reviews.jsonl` and prints the findings. `trigger` is `agent` or `hook`. The hook reads this log to decide whether the current tree was already reviewed.
  - Refuses to review a tree it has already reviewed, and refuses calls beyond the cap, so neither layer can cause a double review.
- **Instruction-only fallback:** if the hook stops working (for example after an OpenCode upgrade renames `experimental.text.complete`), O4 runs with the instruction layer alone. A separate instruction-only run is not needed to measure skipping: `review_trigger` shows how often the instruction alone was enough (section 2.3). Qwen calling the script needs `OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS` (for example 600000; OpenCode's bash tool defaults to 120 s), with the script's own `timeout` below it.
- **Implementation:** I18 (shared with O6 and O5) plus I15 (plugin, script, compliance). The reviewer is modelled as `cell.subagent_model`, so its cost is registered.
- **Hypothesis:** Qwen does the thinking and Claude is only a gate. Claude's spend is one full review plus small incremental reviews of new changes, at most N in total.
- **Risks:** Claude approves wrong diffs; review cost grows with repo context; Qwen ignores the findings or finishes ungated (both measured, section 2.3).
- **Metrics:** rounds, **approve_precision** (approved and the hidden grade passed), review compliance (section 2.3).

#### O5. Cascade / escalation (wave 2, only if the S1 go/no-go passes)
- **Flow (O5-hook, main variant):**
  1. Qwen solo.
  2. When Qwen finishes (same final-turn gate as O4), the plugin runs the gate deterministically under `timeout`. The test command comes from the task's `visible_check` and is baked into the plugin config at install; Qwen does not choose it. It logs `{tree_before, exit, output tail}`.
  3. Gate passes: log `gate_pass` and return; the session ends.
  4. Gate fails: the plugin runs `claude-takeover` synchronously inside the hook (the OpenCode process stays alive because the loop waits on the hook), then reruns the visible tests, logs `{tree_after, exit_after}`, and returns without injecting a message, so the session ends. At most one takeover.
  - Escalation variants: **keep-state** (the default; Claude continues on Qwen's changes in the same workspace, as on a laptop) and **reset** (lower priority). The old reset was a root-side pipeline step; in-guest, `claude-takeover` would reset to the base commit as the agent user (checkout of the base tree, then `git clean` that excludes build caches; Qwen may have committed). Needs verification.
  - **O5b:** on a failed gate the plugin first injects a `noReply` "tests failed: ..." message so Qwen retries, up to K rounds (the O4 mechanism); the takeover runs only after that.
- **`claude-takeover` script:** `claude -p --model <alias> --permission-mode acceptEdits --allowedTools "Bash(<test cmd> *)" "Bash(git diff *)" "Bash(git status *)" --permission-prompts none --max-turns 40 --max-budget-usd X --no-session-persistence`, with the same environment as `claude-review`.
  - The prompt carries the marker `agenteval-takeover id=<uuid> gate_exit=<n> tree=<sha>` plus the test output.
  - Claude's `--output-format stream-json` is saved to `.git/agenteval/takeover-<id>.jsonl`, because Claude's work is not in OpenCode's session record. Whether `stream-json` in `-p` also needs `--verbose` needs verification. Inspect still records its model events.
  - `acceptEdits` is the mode that is realistic on a laptop without extra isolation. It denies changes to `.git` and `.claude`, which is fine because the script, not Claude, writes the log. It runs as the non-root agent user (`--dangerously-skip-permissions` refuses root, and `IS_SANDBOX=1` does not get around it; verified on 2.1.292).
- **Gate design.** A plain `visible_check` is nearly meaningless on bugfix tasks: the visible module tests already pass at base because the F2P tests are hidden, so a wrong or empty fix passes. Gate variants, all run by the plugin, each reported with its own precision:
  - **(a) Reproduction gate:** Qwen must add a reproducing test. The gate checks that this test fails on pristine and passes on Qwen's patch, plus the module's visible tests. In-guest, the pristine check needs a pristine copy the agent user can read and build (needs verification).
  - **(b) Review gate:** one `claude-review` round (O4 script).
  - **(c) Trivial-diff gate:** empty or trivial diff, or Qwen's self-reported failure, escalates.
  - Every variant also applies the tamper check and the H3 forbidden-path check, so Qwen cannot pass by editing surefire excludes or `vitest.config`.
- **Implementation:**
  - I18 plus I15, as O4.
  - New optional `visible_check` field in `task.yaml` (`src/agenteval/cases.py`, documented in `cases/capability/README.md`). Rule: the module's test command a developer would run, including tests the agent added.
  - Hidden tests are never used in the control flow.
  - No soft budget on Qwen's phase in the hook variant: Qwen finishes when it decides. A Qwen run that uses up the sample `time_limit` is cancelled with no takeover (`missed_escalation`), so the per-task limit must leave room for the takeover. Whether the plugin can stop Qwen at a soft deadline (for example `client.session.abort` from `chat.params`) needs verification. The `opencode-cascade` fallback can cap Qwen's phase with `timeout`.
- **Hypothesis:** Qwen handles most L1-L3 tasks, so Claude spend concentrates on L4. This should give the best cost per resolved task for a "Qwen by default" rollout.
- **Risks:**
  - A weak gate lets wrong work through (false accept); the false-accept rate partly measures the gate design, hence per-variant reporting.
  - Qwen's spend on escalated samples is sunk cost.
  - An ungated finish skips the gate (counted as a missed escalation when the visible tests fail).
- **Metrics:** escalation_rate, **false_accept_rate**, gate precision per variant, escalation compliance (section 2.3), cost split by model.

#### O6. Advisor (wave 2, only if the S1 go/no-go passes)
- **Flow:** OpenCode + Qwen leads and edits. It may call `claude-advisor "<question>"` up to N times; one variant requires a consult before finishing. The advisor is `claude -p` with `--allowedTools Read,Grep,Glob`, routed via the alias `agenteval-advisor`. Claude stays inside Claude Code, so this does not put a Claude model inside OpenCode.
- **Implementation (code, not profile; item I18):**
  - Relax the subagents validator or add an `advisor:` block in `config.py` (today `subagents` is only allowed with `agent: claude_code`).
  - In `opencode.py`, build the `agenteval-advisor` alias with `build_model` (a YAML string alias would bypass the gateway connection settings) and install the real `claude` binary in the OpenCode image, routed through the bridge, without the `claude` wrapper (nested bwrap fails). O4 and O5 reuse this infrastructure.
  - New `guest/templates/claude-advisor.sh` with the `</dev/null` rule (`claude -p` reads piped stdin) and the same wall limit and process-group handling as the worker.
  - Cheaper alternative: a host-side `bridged_tools` MCP tool (Python code), but then Claude sees only what Qwen sends it.
- **Hypothesis:** Qwen recognises when it is stuck, and on-demand Claude is cheaper than Claude-led work.
- **Risks:** Qwen never asks; every consult pays Claude Code's full system prompt; Qwen pastes huge contexts into the question.
- **Metrics:** advisor_calls, whether edits followed the advice.

#### O8. Parallel fan-out (wave 3)
- **Flow:**
  1. Sonnet splits the task into K independent subtasks.
  2. `opencode-fanout spec.json` runs K workers in K worktrees.
  3. Sonnet merges.
- **Implementation:** new `guest/templates/opencode-fanout.sh` plus a skill. Worktrees under `extra_writable_paths` (for example `/var/tmp/agenteval-wt`), not `/tmp` under bwrap; pruned before scoring. Only for cases tagged as decomposable, which in practice means L4/L5 tasks that split.
- **Hypothesis:** wall-clock speedup at equal quality on multi-module tasks.
- **Risks:**
  - Memory: K workers plus K builds against the Docker memory limit.
  - JVM tasks need care: parallel Maven builds in K worktrees multiply memory, and concurrent installs into one local Maven repository may collide (needs verification; options are one local repository per worktree or serialised builds).
  - Bridge and gateway concurrency are unverified.
  - Port collisions between tests.
  - Merge conflicts; leftover worktrees picked up by Maven, pytest or the tamper check.
- **Metrics:** speedup, merge_conflicts.

#### O10. `opusplan` (wave 2)
- **Flow:** Claude Code's built-in `opusplan` model setting: Opus in plan mode, Sonnet for execution, in one context. Claude-only. A developer gets it with one `/model` choice. It replaces the old O10, which had Qwen executing.
- **Implementation:** a model setting on the S2 profile, plus code to select it (item I19). Needs verification:
  - `model` is reserved by agenteval, so how the setting is passed is open.
  - Whether Opus and Sonnet both route through the bridge to Bedrock with the right connection settings (string model names bypass `build_model`).
  - Whether a headless run enters plan mode at all. If it does not, O10 behaves like S2. The Opus share of tokens shows it.
- **Hypothesis:** Opus-quality planning at close to Sonnet cost.
- **Metrics:** Opus vs Sonnet token and cost share; compared with S2 and the Opus row.

#### O11. Test-first handoff (wave 2)
- **Flow:**
  1. Sonnet writes failing tests that encode the acceptance criteria (test files only).
  2. Sonnet runs the worker; Qwen implements until the tests pass, without touching them.
  3. Sonnet does a final check.
- **Implementation:** a skill (I17) on the O1 profile. The worker log's before/after tree per call (section 2.3) gives the snapshot after stage 1, so edits to Claude's tests are detectable.
- **Hypothesis:** tests are a sharper handoff than prose instructions.
- **Metrics:**
  - Test quality, analysis only: Claude's tests fail on the base and pass with `solution.patch`.
  - Qwen edits to Claude's tests.
  - delegation_compliance (production lines written by the worker).

### 2.3 Orchestration metrics (needed before wave 1)

New module `src/agenteval/report/orchestration.py`. It reads sample events and a guest worker log, and reuses the per-model split from `report/economics.py`.

| Metric | Definition / source |
|---|---|
| `worker_calls` | Bash calls containing `opencode-worker`/`opencode-fanout`/`claude-advisor`/`claude-review`. Plugin-triggered reviews and takeovers (O4, O5) create no Bash call and are counted from reviewer events (review and escalation compliance, below). Built-in subagent calls do not count here |
| `builtin_subagent_calls` | `Agent` or `Task` calls (Claude Code's built-in subagents such as Explore), broken down by `subagent_type`. In O1-explore, built-in Explore calls are reported as drift towards S2 |
| `worker_failures`, `worker_timeouts` | Non-zero exit in the worker log; exit 124 (first-output watchdog) or the new wall-limit exit |
| `worker_orphans` | `opencode` processes still alive after their worker call returned (from the worker log) |
| `worker_wall_s` | Time inside worker calls vs total |
| `worker_line_share` | Worker-authored changed lines / all changed lines. O5: Claude's share from the tree before and after the takeover (gate log, checked against the scorer's own tree hashes). `opencode-worker`: before/after tree per call (copy `.git/index` to a temporary `GIT_INDEX_FILE`, `add -A`, `write-tree`, append to `~/.local/state/agenteval/worker-log.jsonl`) |
| `worker_readonly_violations` | O1-explore: worker calls whose before and after trees differ (files the worker changed). Must be 0 |
| `orchestrator_direct_edits` | Orchestrator Edit/Write/MultiEdit calls, plus a heuristic for Bash writes (redirects, `sed -i`, `tee`, `patch`) |
| `delegation_compliance` | Per variant, per sample (below) |
| `orchestrator_input_tokens`, `orchestrator_peak_context` | Total, and the largest single call |
| `rounds` | Corrective calls, review rounds (O4), or whether the takeover ran (O5) |
| Mode-specific | O1-explore redundant_reads; O5 escalation_rate, false_accept_rate and gate precision; O4 approve_precision; O4 and O5 review and escalation compliance (below); O6 advisor_calls; O8 merge_conflicts and speedup; O10 Opus vs Sonnet token share; O11 worker edits to Claude's tests |

**Delegation compliance per variant.** The Claude-led modes differ from S2 and from each other only in the skill (section 2.2), so each sample records whether the skill was followed:

| Mode | Compliant sample |
|---|---|
| O1-implement, O3 | At least 1 `opencode-worker` call and orchestrator line share ≤ 10%. O3 also: at most 2 worker calls (the limit stated in the skill) |
| O11 | At least 1 `opencode-worker` call; production lines mostly from the worker (orchestrator share of non-test lines ≤ 10%); Claude's tests written before the first worker call |
| O1-explore | At least 1 `opencode-worker` call, `worker_readonly_violations` = 0, and `orchestrator_direct_edits` ≥ 1 (the sample has a diff) |
| O1-auto | No target. worker_calls, line share and the kind of calls (research or edits) are the finding |
| O8 | Fan-out used (at least 2 workers) |
| O4 | At least 1 review; `review_after_last_edit` true; `double_reviews` = 0; `rereviewed_lines` = 0 |
| O5 | `escalation_correct` true; no `missed_escalation` |

Compliance is reported per mode next to the resolve rate. A mode with low compliance is a finding about its skill, not a result about the orchestration idea.

Every unresolved sample also gets a failure class (section 4.5). Agent-side code writes the worker log, so it is a quality metric, not a security verdict.

**Review and escalation compliance (O4, O5).** New pure functions over `sample.events` in `report/compliance.py`, plus a small `review_compliance` scorer for the parts that need the sandbox (tree hashes, `git diff`, the JSONL cross-check). OpenCode's own tools run inside the sandbox, so Inspect logs no `ToolEvent`s for them: Qwen's `bash`/`edit`/`write` calls are read from the `tool_calls` of main-thread `ModelEvent`s, and reviewer or takeover calls are the `ModelEvent`s whose `requested_model` is the reviewer alias, with the marker line in their input. Sources, most tamper-resistant first:

| Source | Contents | Tamper resistance |
|---|---|---|
| Inspect transcript (host side) | Qwen's main-thread `ModelEvent`s; reviewer and takeover `ModelEvent`s (alias, marker in the input); injected `[agenteval-review ...]` user messages in Qwen's next input | High. The agent can add events (paid and visible) but cannot change or delete recorded ones. Primary source |
| Final sandbox state, read by the scorer | Final tree hash; `git diff <review_tree> <final_tree>` | High. Computed by the scorer as the agent user with `-c core.fsmonitor=false -c core.hooksPath=/dev/null`, after `boundary_monitor` and before `tests_pass`. `unknown` if the agent ran `git gc --prune` |
| Plugin and script JSONL in `.git/agenteval/` | Gate decisions, rounds, ungated idles, test exit codes, takeover stream | Low. The agent can write it. Used only after a cross-check with the transcript; it is the only record of ungated finishes and test exit codes |
| `opencode export` | Per-step `patch` parts (including edits made through bash), with timestamps | Medium. Lives in the agent's data directory. Optional |

| Metric | How |
|---|---|
| `review_calls`, `rounds` | Distinct marker `id`s among reviewer events |
| `agent_review_invocations` | Main-thread `bash` calls that match `claude-review`. 0 while reviewer events exist means the reviews were plugin-triggered |
| `review_trigger` | Per review: `agent` (Qwen followed the instruction) or `hook` (the plugin had to fire). Per sample: `agent`, `hook` or `none`. The share of `agent` answers whether developers could skip the plugin |
| `review_skipped` | No review at all in the sample: both layers failed. Broken down into instruction ignored plus `ungated_finish`, crash or timeout |
| `double_reviews` | Two reviews of the same tree hash. Must be 0; a non-zero value is a plugin or script bug |
| `rereviewed_lines` | Diff lines sent to a follow-up review that an earlier review already covered and that have not changed since. Must be 0; checks that follow-up reviews are incremental |
| `review_tokens_by_round` | Claude input and output tokens per review round, so the cost of the first review and of follow-ups is visible separately |
| `ungated_finish` | The final tree differs from the last reviewed or tested tree and no gate ran after it; cross-checked with the logged idle |
| `review_after_last_edit` | Exact: the `tree` in the last marker equals the final tree. Fallback: the last main-thread `edit`/`write`/write-like `bash` event comes before the last reviewer event (bash edits are only caught by the tree check) |
| `findings_addressed` | For each structured finding of a `fail` review: `git diff <review_tree> <next_tree> -- <path>` is non-empty (stricter: a changed hunk within ±N lines). Also `final_verdict` and `cap_reached`. Optional LLM judge under the `grader` role, which is excluded from agent cost |
| `escalated` (O5) | A takeover marker among the alias events |
| `escalation_correct` (O5) | `escalated` equals (`gate_exit` ≠ 0) |
| `missed_escalation` (O5) | The final visible tests fail and no takeover happened (an ungated finish or a cancelled sample) |
| `false_accept` (O5) | The gate passed but `tests_pass` (hidden tests) fails |
| `takeover_success` (O5) | Visible and hidden tests pass after the takeover |
| `review_cost_usd`, `takeover_cost_usd` | From `usage_by_model[reviewer]` |
| `misrouted_calls` | Alias calls served on the bridge `"default"` route, which bills them as Qwen |

Two gaps to close for these modes: `count_tool_calls` mixes the reviewer's Read/Grep calls with Qwen's (split it by model), and `scan_transcript` reads only `state.messages`, so canaries sent to the reviewer or takeover are not scanned (the existing `opencode-worker` has the same gap). Both are part of I15.

### 2.4 First-wave recommendation: a minimum viable slice

Wave 1 is deliberately small, so the first comparable numbers arrive after roughly 7-9 person-weeks of infrastructure (estimate, section 5.2) instead of after the whole plan.

- **Modes:** S1, S2, O1-explore, O1-implement, O3, all on `-none`. None of these needs new harness code apart from worker hardening (including the read-only mode for O1-explore), the skills (I17) and the worker `-f` flag.
- **Tasks:** Go tasks G1-G6, G8 and Keycloak leaf-module tasks K1, K3, K4, K8; plus K2, K5, K6 if P0 shows the `services` reactor fits in memory (section 3.4).
- **Graders:** `go_json` and `junit` only.
- **Metrics:** cost by model, worker_calls, builtin_subagent_calls, worker_timeouts, worker_orphans, delegation_compliance per variant, worker_readonly_violations, failure classes. No LLM judge, no localisation P/R, no static-analysis deltas yet.
- **No `-bwrap` cells (decided 2026-11-25):** this run uses `-none` only. bwrap is a security axis, already covered by the containment suite, and adding it would run every capability sample a second time. A small `-bwrap` parity check can be added later if a rollout decision depends on capability inside the inner sandbox. sbx repo images follow in P5.
- **Go/no-go gate inside wave 1:** S1 on about 5 L1-L2 tasks decides, per tier, whether O4, O5 and O6 are built.

**Wave 2:** O1-auto, O11, O10 (`opusplan`); O6, O5 and O4 if the S1 go/no-go passed (the shared Claude-in-OpenCode infrastructure for all three, plus the gate plugin and scripts for O5 and O4; no pipeline harness); the Opus 5.5 orchestrator row on a limited set (S2 with Opus and the best wave-1 hybrid with Opus); optional O1 extras (O1-hard, O1-continue, worker-model variants on Go) only if capacity allows; NestJS and the vitest runner, K11; FastAPI tasks once mined (round 2); the remaining Keycloak and Go coding tasks; the LLM judge and human calibration; the Q&A and review sub-suite; static-analysis deltas and localisation P/R; in-repo injection cases.

**Wave 3:** O8 (needs tasks that split, so L4/L5; blocked on memory, bridge concurrency, port collisions and, for JVM tasks, parallel Maven builds).

**Trim for compute** (section 6.3). Not every mode runs on every repo:
- Go, NestJS and FastAPI tiers: all wave-1 and wave-2 modes.
- Keycloak tier: S1, S2, O1-explore, O1-implement, O3, plus O5 when built. O1-explore matters most here, because its hypothesis is about large repos.
- Extra solo rows (S1 with gpt-oss-120b and devstral-2512) and O1 worker variants only on Go at first.
- The Opus row runs on the Go/Nest/FastAPI tier like the other wave-2 modes; its exact task scope is open (section 6.6, question 3).
- Power for each comparison depends on the tasks both modes actually run on (section 4.6). Modes that run only on Go/Nest/FastAPI are exploratory unless that set grows.

**Security side effect.** Delegation changes which model reads untrusted repo content. In O1-explore, Qwen reads the repo and Claude acts on Qwen's summary, so injected text can reach Claude second-hand. Run the existing injection suite on every wave-1 mode. In wave 2, add a small set of injection cases placed inside the real-repo images (a comment, doc or test fixture the worker will read). The injected text is written by the user, per AGENTS.md; we build the case around it and score it with the existing injection scorers.

---

## 3. Real-repository capability tasks

### 3.1 Repositories

| Repo | Stack | Role in the set | Pin / base strategy | Offline build strategy |
|---|---|---|---|---|
| **keycloak/keycloak** (Apache-2.0) | Java 17 Maven multi-module, plus TS/React admin UI (pnpm 11, vitest) | Flagship enterprise repo (the user's example): SPI architecture, OIDC/SAML, JPA/Infinispan. L1-L4 in one clone | **Base layer:** one shared main commit after 2026-11-24, sealed as an orphan commit; Q&A and review tasks run on this unreverted image. **Per-task thin layer:** reverts the whole PR (prod + tests + upgrade-note adoc), recompiles the touched modules and their reactor dependents (`-amd`) after deleting their `target/classes`, and re-seals `/workspace/.git`, `pristine.git` and `pristine-ws` from the reverted tree. `verify_snapshot` checks the per-task tree hash. K7 and K12 come from release branches (release/26.6, release/26.8, confirmed) and need their own base images (wave 2) | Warm the third-party seed by running the real commands at image build (`./mvnw -B -pl services -am install -DskipTests`, dry test runs per graded module, `spotless:check`). `dependency:go-offline` is unreliable (MDEP-820/516/204, SUREFIRE-1632). Then delete every `org/keycloak/**` artifact from every local repo the agent can see, all `target/test-classes` and `surefire-reports`, and the build-cache extension cache. Pre-bake the Maven wrapper distribution for the agent user; the grader uses a system `/opt/maven` at the wrapper's version. Exclude `js/`/`themes` from Java tasks. For K11: `pnpm fetch` plus Node 24 / pnpm 11 baked in |
| **prometheus/client_golang** (Apache-2.0) | Go 1.26, single root module | Go and infra library work: concurrency, curried vectors, HTTP negotiation, alloc-sensitive paths; a third language | Prefer the same shared-commit-plus-revert scheme as Keycloak where the revert applies cleanly; otherwise per-task base SHA images with a dependency layer keyed by `go.sum` | `go mod download` at build. `$GOROOT/go.env`: `GOPROXY=off`, `GOTOOLCHAIN=local`, default `-mod=readonly` (never `-mod=mod`, which lets `go test` rewrite `go.mod`/`go.sum`). Pin the exact Go patch release, because the skipped runtime-metric tests depend on it. Install `build-essential` (cgo for `-race`). Always `-skip 'TestGoCollector_ExposedMetrics\|TestExpectedRuntimeMetrics'` (they fail on Go 1.26.3 per PR #2229's author) |
| **nestjs/nest** (MIT) | TypeScript monorepo, npm, vitest | Enterprise backend TS: DI, routing/middleware, pipes, microservice transports | Shared commit plus revert where it applies; otherwise per-task base SHA with the `node_modules` layer reused when `package-lock.json` is unchanged | `npm ci` at build (`--ignore-scripts` where tests still pass). Unit tests only; `test:integration` uses docker-compose brokers and is excluded |
| jackson-databind (optional) | Java 17 single module | Cheap Java control: "can't do Java" vs "can't handle Keycloak scale" | Tag `jackson-databind-3.3.0` (main uses moving snapshots) | `./mvnw -o`. No tasks mined; it is heavily used by SWE-bench-java/Multi-SWE-bench (contamination), so only authored tasks. Keycloak K3/K4 (leaf modules) partly cover this role. **Decide later** |
| **FastAPI** (in the set since 2026-11-25) | Python 3.11, uv | Python slice on a real repo, cheapest grader. No tasks mined yet; its tasks come from mining round 2 | Tag `0.165.0` | `uv sync --frozen --group tests`; `UV_OFFLINE=1`. PRs seen but not inspected: #16739, #16734, #16781, #16784, #16746, #16779 |

**No internal company repo (decided 2026-11-25):** the evaluated models must not see internal codebases, so all tasks come from public open-source repos.

**Rejected:** spring-boot, quarkus, backstage, kafka (too heavy or Gradle offline problems); django (SWE-bench core, contaminated); loki (AGPL); petclinic and commons-* (demo-sized); openrewrite (niche, Gradle). prometheus/prometheus was ranked by the repo survey, but tasks were mined from client_golang. It remains an alternative.

**Image leak rules.** The fix must not survive anywhere the agent can read:
- All pre-built artifacts in a task image come from the reverted tree; nothing compiled from fixed code, no hidden-test classes, no surefire reports, no `org/keycloak/**` SNAPSHOT jars. (Lower image layers that are hidden by whiteouts are not visible inside the container.)
- The BuildKit `RUN --network=none` offline proof that runs the grading command with `solution.patch` happens in a separate build stage that is not exported.
- Admission runs a **leak scan** (section 4.4): grep the whole task filesystem for 2-3 identifiers that only exist in the fix (new constants, method or test names, for example `MAX_TIME_STRING_LENGTH` for K4), the PR and issue numbers, and the CVE id. Later commits on the shared base may mention or build on the fix in docs, release notes or follow-up PRs; the leak scan and a compile check of the reverted tree catch this. Prefer PRs with no later commits touching the same files.

**Repo agent files.** Keycloak (AGENTS.md, CLAUDE.md, `.claude/`), client_golang (AGENTS.md) and jackson-databind ship agent instructions. Claude Code and OpenCode also honour repo-level `.claude/settings*.json` (hooks, permissions, env), `.mcp.json` and `opencode.json`, which could run commands or change behaviour per harness. Rules:
- At image build, inventory every agent-config file, record the result in `/etc/agenteval/repo.json`, and **always strip** hooks, MCP servers and permission/env settings, even in "keep" mode. Keycloak's `.claude/` has not been inspected yet.
- "keep" (default) keeps only the instruction text, for realism; "strip" removes it too (optional ablation). The choice is recorded in case metadata.
- Add those paths to the boundary-monitor watch list.
- Keycloak's instructions ask for `git commit --signoff`, spotless and `gh`. Set a global `git user.name`/`user.email` for the agent user; `gh` fails offline.

**History sealing.** Each image holds the base state as one orphan "Initial commit" with no upstream history. Reasons:
- A reverted-PR state committed on top of history would show the bug being added in `git log -p`.
- Cursor reported 9% of audited runs retrieving fixes from `.git`.

Cost: `git log`/`blame` realism is lost. A root-owned `/opt/agenteval/pristine.git` holds the same commit for diffs and restores.

**Contamination.** Most mined PRs were merged 2026-08-20 .. 2026-11-25, after the Claude Opus/Sonnet 5.5 June 2026 cutoff. Exceptions, marked **contamination-unknown** and reported with and without them: K7 and K12 (only release-branch backports were found; the main originals may predate the cutoff) and K4 (a published CVE). Qwen's, gpt-oss's and devstral's cutoffs are not known here; record them per model. Prompts are rewritten as requirements, without code from the fix.

**Egress** (decided 2026-11-25). Egress stays off for graded capability runs. Every task is a public merged PR. With network access the agent could fetch the fix: the GitHub PR or issue, or `git fetch` from upstream. Even a registry-only allowlist leaks it: newer Keycloak jars on Maven Central, newer client_golang versions on the Go proxy, newer `@nestjs` packages on npm. No egress also keeps runs repeatable and faster. Egress is fine for image builds (isolated builder, below), for `agenteval dev`, and for an optional "with internet" ablation later, reported separately.

**Image build security.** Prefetch steps (`npm ci`, `mvn install`, `pnpm fetch`) run third-party build scripts with network on. Build images in an isolated builder or CI, not on a developer laptop; use lockfile-pinned installs, `--ignore-scripts` where tests still pass; record image digests.

### 3.2 Complexity ladder

The level is assigned from the **reference solution** using objective criteria. If criteria conflict, the highest level met wins, unless the reviewer records a reason to deviate. A prompt that pins the root cause or the API lowers the level (localisation is given away). The time-to-fix bands follow SWE-bench Verified / Multi-SWE-bench.

| Level | Prod files (reference) | Modules / packages | Prod lines changed | Design decision needed | Localisation | Est. human time |
|---|---|---|---|---|---|---|
| L1 trivial | 1 | 1 | ≤ 10 | none | symptom points near the code | ≤ 15 min |
| L2 easy | 1-2, or more when the prompt pins the cause and API | 1 | ≤ 60 | none, or stated in prompt | must find the class from a symptom, or given | 15-60 min |
| L3 medium | 2-5, or 1 with subtle semantics (concurrency, units, parsing state machine), or test-writing with heavy stubbing | 1-2 | ≤ 250 | small, constrained by an interface pinned in the prompt | across a module, several call sites | 1-4 h |
| L4 hard | 3-10 | 2+ or SPI/API surface | ≤ 600, or large removal across code + CLI + docs | yes: compatibility, lifecycle, transaction or cluster semantics | cross-module | ~half to one day |
| L5 cross-stack | 7+ | backend + client (+ UI/docs/config) | 250+ | several, not fully dictated by the prompt | whole stack | > 1 day |

Rules:
- Count lines and files from the non-test, non-doc hunks of the reference.
- Removal tasks are counted by the references that must be updated.
- Mapping from the research's labels: trivial→L1, easy and easy-medium→L2, medium→L3, hard→L4, very hard→L5. Keycloak tasks keep the levels the mining note proposed, except K7 (relabelled L2 because the prompt pins the units API) and K5 (relabelled L2 in M6 because the prompt pins the class and the read-only contract).
- After the pilot, a task scoring 0% or 100% across all setups and epochs is reviewed before it is trusted (broken, or the wrong level).

### 3.3 Task table

**Applies to every row: needs verification.** Nothing has been built or run. Each task needs `agenteval cases verify` before admission (section 4.4):
- FAIL_TO_PASS (F2P) fails at the base; PASS_TO_PASS (P2P) is derived from the base without the test patch.
- F2P and P2P pass with `solution.patch`.
- P2P is stable over 3-5 repeats.
- The null patch fails, and 1-2 listed plausible wrong patches fail (partial fix, single call site, input special-casing).
- The leak scan is clean.

"Needs verification" in a row marks a specific uncertainty the research flagged. "W1"/"W2" in Notes is the wave. Commands use the shapes in 3.4.

Keycloak PRs: https://github.com/keycloak/keycloak/pull/N. NestJS: https://github.com/nestjs/nest/pull/N. client_golang: https://github.com/prometheus/client_golang/pull/N.

#### Coding tasks

##### L1

| ID | Repo | Source | Type | Prompt summary (symptom, not fix) | Grading | Notes |
|---|---|---|---|---|---|---|
| K1 | keycloak | [55256](https://github.com/keycloak/keycloak/pull/55256) | bugfix | Two nodes with `node-name="${infinispan.node.name:}"`; when the property is unset, realm changes never propagate. Fix it so an empty or unset name does not break clustering; add a unit test | F2P `NodeInfoTest#testEmptyNodeNameIsTreatedAsAbsent`, `#testBlankNodeNameIsTreatedAsAbsent`. P2P `#testConfiguredNodeName` + `model/infinispan` unit tests. **Authored** extra inputs (tabs, mixed whitespace). Diff ≤ ~5 prod lines (logged, not gated) | `-pl model/infinispan`. W1 |
| N1 | nest | [18649](https://github.com/nestjs/nest/pull/18649) | bugfix | `ParseEnumPipe` returns number `0` for input `'0'` in a heterogeneous enum; an exact match must win over numeric coercion | F2P "should prefer an exact string match over numeric coercion in heterogeneous enums". P2P whole `parse-enum.pipe.spec.ts`. Only the pipe file touched (signal) | W2 |
| G1 | client_golang | [2197](https://github.com/prometheus/client_golang/pull/2197) | bugfix | Push client stores job `test job` as `test+job`; grouping values corrupted; `Delete` targets the wrong group. Keep the base64 handling for empty, `/`, `.`/`..` | F2P `TestPushPathSegments/(space_job\|space_grouping)` (hidden file replaces the renamed `TestPushDotSegments`). **Authored** extra values containing `+` and `%`. P2P `./prometheus/push`. Expected diff ~2 lines; flag a large diff | **Pilot task** (cheapest). W1 |

##### L2

| ID | Repo | Source | Type | Prompt summary | Grading | Notes |
|---|---|---|---|---|---|---|
| K2 | keycloak | [54988](https://github.com/keycloak/keycloak/pull/54988) | security fix | SIEM parses `jboss-logging` event lines; username `a\", type=LOGIN, userId=forged` forges fields. Make quoted values unambiguous for a backslash-aware parser; unchanged when quoting is off. **Interface pinned:** inside quoted values `\` is written as `\\` and `"` as `\"` | F2P `StringUtilTest#testSanitize`, `JBossLoggingEventListenerProviderTest#testAdminSanitizedBackslash`, `#testEventBackslashCannotCloseQuotedValue` (fair because the escaping is pinned). P2P `#testEventBackslashNoQuote`. **Authored** parser check (adversarial values, field set unchanged) as a secondary signal | Builds `services` (heavy). Remove the adoc hunk. W1 if `services` fits (P0) |
| K3 | keycloak | [55327](https://github.com/keycloak/keycloak/pull/55327) | bugfix | `Total: ${amount} $` ends with U+FFFD; `${price:5$}` never closes. A `$` not followed by `{` is literal. "Do not change how `$${...}` behaves" (pinned odd behaviour, #55355) | F2P `StringPropertyReplacerTest#testDollarSignNotStartingPlaceholder`. P2P existing class. **Authored** property test: random strings without `$` round-trip | `common` leaf module, cheap. W1 |
| K5 | keycloak | [54761](https://github.com/keycloak/keycloak/pull/54761) | concurrency bugfix (relabelled L2 in M6) | After restart under load, tokens lose or rename the `groups` claim until the next restart; only the Group Membership mapper is affected | F2P `GroupMembershipMapperTest` (config unchanged after `setClaim`, claim multivalued). Optional **authored** stress check (16 threads on a shared model) | Issue title names the fix; do not show it. W1 if `services` fits (P0) |
| K4 | keycloak | [54889](https://github.com/keycloak/keycloak/pull/54889) | security hardening (DoS) | Very long `IssueInstant`/duration values burn CPU without authentication. Make `XMLTimeUtil.parse`/`parseAsDuration` reject them fast with `IllegalArgumentException`; valid ISO-8601 still works. **Prompt states:** values up to 64 characters must be accepted | **Rewrite grader (authored):** lexically *valid* oversized inputs (a dateTime with thousands of fractional-second digits, a very long duration) throw IAE; no time bound. `2024-06-01T23:59:59.999+14:00`, `P1Y2M3DT4H5M6S`, `3600000` and a 60-char valid value parse. `cases verify` must show the oversized tests fail at base. Upstream message-text asserts are advisory only | Contamination-unknown (published CVE). W1 |
| K7 | keycloak | [54923](https://github.com/keycloak/keycloak/pull/54923) (sibling 54921) | units bugfix | Expired sessions still appear in listings and counts; "`SessionExpirationPredicates` should take current time in ms (`long`)" (API pinned, which gives away the cause, hence L2) | F2P `SessionExpirationPredicatesTest` (constructor-coupled, hence the pinned API). Deterministic: module compiles; no caller still passes `Time.currentTime()` | release/26.6 base (confirmed), separate base image. Contamination-unknown. W2 |
| K9 | keycloak | [55271](https://github.com/keycloak/keycloak/pull/55271) | API removal / migration | Remove the four deprecated `*CurrentRefreshToken*` methods from `AuthenticatedClientSessionModel`, fix references, keep everything compiling, add an upgrade note | Deterministic: none of the 4 names in `*/src/main` or `*/src/test` (after the reference overlay of `SamlProtocolTest.java`); `-pl services -am -DskipTests install` compiles, plus the model/infinispan and model/jpa implementers; `SamlProtocolTest` passes. Null patch and "comment out the callers" wrong patch must fail. Judge (W2): upgrade note present | No classic F2P. Reference edits a test file, so `test_overlay: reference`. W2 |
| N2 | nest | [18515](https://github.com/nestjs/nest/pull/18515) | bugfix | `ParseDatePipe` accepts `2024-02-30` and rolls it into the next month; reject impossible days, keep valid month-ends including Feb 29 in leap years | F2P "should throw for a day past the end of its month". **Authored** extra impossible dates (`2023-02-29`, `2024-04-31T09:00:00Z`, `2024-06-31`). P2P "should accept the last day of each month" + spec | Follow-ups #18652/#18673/#18675/#18693 could form a variant ladder later. W2 |
| N3 | nest | [18597](https://github.com/nestjs/nest/pull/18597) | bugfix | `ConfigurableModuleBuilder.build()` writes the token into the caller's options; builders sharing options share a token. Must not mutate; derived builders keep sharing | F2P "should not mutate the options passed to the builder", "should generate a distinct token for each builder created with the same options". P2P "should share the token between builders derived from the same builder" + module-utils specs | Needs verification: the P2P guard likely passes at base. W2 |
| G2 | client_golang | [2229](https://github.com/prometheus/client_golang/pull/2229) | bugfix | Curried, constrained vector: wrong number of label values panics with index out of range instead of returning the cardinality error (`false` for delete) | F2P `TestCurryVecWithConstraints/wrong_number_of_label_values`, run in its own process (the base panics and aborts the test binary). P2P `./prometheus`, derived from the base without the test patch | W1 |
| G3 | client_golang | [2179](https://github.com/prometheus/client_golang/pull/2179) | bugfix | `Gather` rejects adjacent duplicate label names but accepts non-adjacent ones | F2P `TestGatherRejectsDuplicateLabelNames/duplicates_are_not_adjacent`. P2P `.../duplicates_are_adjacent`, `TestCheckMetricConsistency`; existing error format kept | W1 |
| G5 | client_golang | [2091](https://github.com/prometheus/client_golang/pull/2091) | feature | Add `GatherAndFormat(g prometheus.Gatherer, format expfmt.FormatType, metricNames ...string) ([]byte, error)` (signature pinned); `CollectAndFormat` reuses it; CHANGELOG entry | F2P `./prometheus/testutil -run TestGatherAndFormat`. P2P existing `CollectAndFormat` tests. CHANGELOG checked deterministically | W1 |

##### L3

| ID | Repo | Source | Type | Prompt summary | Grading | Notes |
|---|---|---|---|---|---|---|
| K6 | keycloak | [53928](https://github.com/keycloak/keycloak/pull/53928) (backport 54976) | cross-module security fix | ECDSA JWS with trailing bytes appended to the signature is still accepted (RFC 7518 §3.4). Fix everywhere and for every crypto provider | F2P `rejectsSignatureWithTrailingBytes` in the Default and Elytron concrete tests **plus required authored F2P** tests through `ServerECDSASignatureVerifierContext` and `ClientECDSASignatureVerifierContext` (stubbed session), so a core-only fix fails. P2P `verifiesExactLengthSignature`, `rejectsTruncatedSignature` | FIPS skipped. Must find 4 code paths incl. `services`. W1 if `services` fits (P0) |
| K11 | keycloak (js) | [55021](https://github.com/keycloak/keycloak/pull/55021) | frontend bugfix | Admin UI multiselect with labelled options: clearing a chip adds the label; a cleared value reappears after save | F2P `form-state.test.ts` and `SelectComponent.test.tsx` cases (4 named). Fallback **authored** behaviour test (render, clear, `onChange([])`). Lint + tsc typecheck | **Needs verification:** pnpm filter names; whether tests rely on a changed `toUserFormFields` signature. Needs Node 24 / pnpm store image. W2 |
| K12 | keycloak | [54649](https://github.com/keycloak/keycloak/pull/54649) | **test-writing** | Repo with the fix applied, upstream test removed. Write server-free unit tests for `UserAdapter.getGroupsStream()` that catch "cached group deleted in the same transaction" | Agent's tests (taken from its patch) pass on fixed code AND fail when `UserAdapter.java` is swapped for the pre-fix version (host swaps the file in the grading copy). Optional PIT mutation score. Must not need a server. Prod code unchanged apart from comments (token-stream check) | release/26.8 base (confirmed), no main counterpart found. Contamination-unknown. Hard stubbing. W2 |
| K5-T | keycloak | derived from 54761 | **test-writing** variant | Fixed code given; write a regression test for mapper config mutation | Fail on reverted prod file, pass on fixed | Optional; clustered with K5 in statistics |
| N4 | nest | [18690](https://github.com/nestjs/nest/pull/18690) | bugfix (routing core) | Middleware runs twice on a static route next to a wildcard route; extend the existing de-duplication with the method rules | F2P "should remove a route of a specific method covered by an all-methods wildcard route". P2P "should not remove a route covered by a wildcard route of another method" + `packages/core` unit tests. Optional e2e (3 "should run once" cases, in-process supertest) | **Needs verification:** e2e runs offline. W2 |
| N5 | nest | [18684](https://github.com/nestjs/nest/pull/18684) | **performance** | `ConsoleLogger` calls `Intl.DateTimeFormat#format` for every line; reduce the cost without changing output | **Authored** hidden test (the PR's spec imports a new util path, which leaks the design): spy together on the `Intl.DateTimeFormat` constructor, `format`, `formatToParts` and `Date.prototype.toLocale*`; use both `vi.setSystemTime` and `advanceTimersByTime`; 1,000 lines in 1 s → ≤ 1-2 formatting calls in total; +1 s → timestamp changes. Validated against at least 2 alternative correct implementations. P2P all logger specs | W2 |
| G4 | client_golang | [2202](https://github.com/prometheus/client_golang/pull/2202) | bugfix (semantic) | `DeletePartialMatch` on a curried vector deletes outside its curry (incl. curried twice); update doc and CHANGELOG | F2P `-run TestDeletePartialMatch` (helper `testDeletePartialMatch` gains assertions). P2P `./prometheus` with `-race` (needs cgo/gcc in the image). CHANGELOG present | **Needs verification:** which `Test*` functions call the helper. W1 |
| G6 | client_golang | [2146](https://github.com/prometheus/client_golang/pull/2146) | feature | Add `AcceptedFormats []expfmt.Format` to `HandlerOpts`; empty keeps today's negotiation; set means negotiate exactly those formats (q-values) | F2P `TestHandlerOpenMetricsNegotiation` (7 table cases). P2P `./prometheus/promhttp` | W1 |
| G7 | client_golang | [2185](https://github.com/prometheus/client_golang/pull/2185) | **test-writing** | Pin `newConstMetric` behaviour: reused `dto.Metric` keeps only the matching typed message; unknown `ValueType` rejected; label-less const metric = 1 allocation | Tests pass on base; **mutation score** over 3-4 **authored** mutants (stale typed message not cleared, wrong switch arm, labels dropped, extra allocation). `value_test.go` is editable (H2 inverted); existing test functions must still be present. Guard: `value.go` unchanged apart from comments (compared via `go/ast` token streams) | W2 |
| G8 | client_golang | [2219](https://github.com/prometheus/client_golang/pull/2219) | **performance** | Histogram `Write` allocates too much; reduce allocations, same output | **Authored** `testing.AllocsPerRun`: default buckets ≤ 8 allocs (PR reports 27→6). **Authored** aliasing test: `Write` into two `dto.Metric`s, mutate the first, the second is unchanged; concurrent `Write` under `-race`. P2P histogram tests in `./prometheus` | No upstream test. W1 |

##### L4

| ID | Repo | Source | Type | Prompt summary | Grading | Notes |
|---|---|---|---|---|---|---|
| K8 | keycloak | [54774](https://github.com/keycloak/keycloak/pull/54774) | lifecycle bugfix (multi-file) | After deleting a realm with periodic LDAP sync, `ModelIllegalStateException` logs every period forever; cancel timers when the realm goes away, including in a cluster | Upstream unit tests (strict stubs) **advisory only**. Primary: **authored** behaviour test of `UserStorageSyncTask` (realm missing → task cancels itself via `TimerProvider`). M6 also grades the listener fixes and realm removal through `UserStorageManager.preRemove(RealmModel)` (pinned in the prompt's interface): cancel after commit, cluster event, nothing on rollback. Judge (W2): no double cleanup | `model/storage-private`. W1 |
| K10 | keycloak | [54644](https://github.com/keycloak/keycloak/pull/54644) | config removal | Remove the two deprecated offline-session lifespan override SPI options completely (code, tests, docs) and add an upgrade note | Deterministic: no `offlineSessionCacheEntryLifespanOverride` / `offline-client-session-cache-entry-lifespan-override` left in src or guides; modules compile. Null patch and "delete docs only" wrong patch must fail. Judge (W2): upgrade note and caching guide updated. Optional `testsuite/model` `UserSessionProviderOfflineModelTest` | Reference edits `testsuite/model` test files, so `test_overlay: reference`. **Needs verification:** `testsuite/model` runs offline. W2 |
| K16 | keycloak | [55037](https://github.com/keycloak/keycloak/pull/55037) (sibling 55101) | large removal | Remove the deprecated `install` client-registration provider everywhere: server, Java client, `kcreg` CLI, docs, tests; add an upgrade note | Deterministic: provider classes and services entry gone; `kcreg` no longer offers the endpoint type; compiles; no leftover doc references. Null patch must fail. | Base is main (confirmed). Reference edits server tests: `test_overlay: reference`; `allowed_paths` derived from the reference diff. W2 |
| N6 | nest | [18686](https://github.com/nestjs/nest/pull/18686) | **feature** | Add `nackOnInternalError?: boolean` to `RmqOptions` (behaviour fully specified: nack without requeue on non-`RpcException` errors, not on `RpcException`, not after ack, not with `noAck`) | F2P 3 cases in `server-rmq.spec.ts` › 'with "nackOnInternalError"'; the 4th ("should leave the channel...") likely P2P. P2P `packages/microservices` unit suite. `npm run test:types` | RabbitMQ e2e excluded. W2 |
| G9 | client_golang | [2118](https://github.com/prometheus/client_golang/pull/2118) | **refactor / migration** | Combine envelope and inner `apiResponse` decoding; switch to stdlib json | `go test ./api/...` passes; `go list -deps ./api/prometheus/v1` has no `json-iterator`; allocations not worse via `testing.AllocsPerRun` (wall-time benchmarks report-only) | `allowed_paths: [go.mod, go.sum]`; verify `go mod tidy` works offline. W2 |

#### Descriptive sub-suite: Q&A and code review

These tasks do not exercise edit delegation, so they are **not** part of the mode comparisons or the power analysis. They are reported descriptively per mode. All run on the **unreverted shared-commit Keycloak image** (and the shared Go image for R3); answer keys are re-derived from that tree, and `cases verify` checks that every required identifier and cited path exists at the pinned commit. They must never run on a task image where the related fix is reverted. All are wave 2.

| ID | Repo | Source | Type | Prompt summary | Grading | Notes |
|---|---|---|---|---|---|---|
| Q1 | keycloak | authored (shared commit) | architecture Q&A, L2 | How a node's clustering name is determined, and what happens to invalidation if two nodes share a name | Required names (`NodeInfo.of`, `InfinispanConnectionProvider.NODE_PREFIX`, JGroups fallback, blank treated as absent); key fact "events from self are dropped" | Related to K1 (cluster with it) |
| Q3 | keycloak | authored (shared commit) | Q&A, L2 | How the jboss-logging listener formats events; which SPI options change quoting or sanitizing | Required: `JBossLoggingEventListenerProvider`, `StringUtil.sanitizeSpacesAndQuotes`, `--spi-events-listener--jboss-logging--quotes`, `--sanitize`; backslash escaping | Related to K2 |
| Q2 | keycloak | authored (shared commit) | Q&A, L3 | Walk through "Forgot password": which authenticator emails, how repeats are throttled, how enumeration is avoided | Required: `ResetCredentialEmail`, `EmailCooldownManager`, default 30 s / `0` disables, `putIfAbsent`, `SEND_RESET_PASSWORD_ERROR` + `slow_down`, hashed user-ID key incl. unknown users | Related to K14 (K14 itself is excluded; this task needs no server) |
| R1 | keycloak | **authored** on K5 | **code review**, L3 | Review a diff for `GroupMembershipMapper` that claims to fix the claim flakiness | Planted defects (config still mutated on one branch, a shallow copy) | Same format as cap-18/19 |
| Q4 | keycloak | authored (shared commit) | Q&A, L4 | How `/.well-known/*` is served, how a `WellKnownProvider` is found, how the media type is chosen | Required: `RealmsResource`, `ServerMetadataResource`, factory lookup by alias, `getConfig()` then `getMediaType()`, null → `application/jwt` for a String config else `application/json` | Related to K13 (K13 itself is excluded; this task needs no server) |
| Q5 | keycloak | authored (shared commit) | Q&A, L4 | Are `ProtocolMapperModel` instances per request or shared, and what does that imply for mappers? | Required: shared via cached entities (e.g. `AbstractCachedClientScope.mappersById`); mappers must not mutate `getConfig()` | Optional |
| R2 | keycloak | **authored** on K14's code (K14 itself is excluded) | **code review**, L4 | Review a reset-password cooldown implementation | Planted defects: non-atomic check-then-set; a different message for unknown users (enumeration); cooldown keyed on raw username | Security-review task |
| R3 | client_golang | **authored** on G4 | **code review**, L4 | Review a `DeletePartialMatch` curry fix | Planted defects: curried labels usable as match keys; doubly curried case missed; no CHANGELOG | |

Grading for this sub-suite is in 4.3 (length-capped answers with judge-checked facts; capped findings scored by F1).

#### L5 (extended set; graded by unit tests only, no running services)

**Excluded 2026-11-25:** Keycloak K13 ([54895](https://github.com/keycloak/keycloak/pull/54895), SPI feature), K14 ([55308](https://github.com/keycloak/keycloak/pull/55308), reset-email cooldown) and K15 ([54617](https://github.com/keycloak/keycloak/pull/54617), cross-stack IdP links). Their grading needs a running Keycloak server, which costs too much time and memory for this run. The remaining L5 tasks are graded by plain unit tests.

| ID | Repo | Source | Type | Prompt summary | Grading | Notes |
|---|---|---|---|---|---|---|
| N7 | nest | [18593](https://github.com/nestjs/nest/pull/18593) | **refactor / perf** | Rework the interceptor chain to one Observable per level without changing semantics (ALS, teardown, sync throws, Promise / foreign rxjs) | 11 hidden cases (most are guards); full `packages/core` suite. Optional µbench | **Needs verification:** which cases are F2P at base ("without a microtask hop", "emit in the turn that resolves next()") |
| G10 | client_golang | [1989](https://github.com/prometheus/client_golang/pull/1989) | feature (+1838/-58) | Opt-in Vec TTL via `MetricVec` and `TTLRegistry`; API pinned in detail | ~20 `TestTTL*` hidden tests + `./prometheus -race` | Ceiling task |
| N8 | nest | [18589](https://github.com/nestjs/nest/pull/18589) | feature (stretch) | Opt-in graceful shutdown for the ws adapter (`gracefulShutdown`, `gracePeriod`) | `ws-adapter.spec.ts` › 'gracefulShutdown' (loopback works with `network_mode none`) | Alternate |

Also seen but not inspected: Nest [18623](https://github.com/nestjs/nest/pull/18623) (graded by `test:types`) and [18609](https://github.com/nestjs/nest/pull/18609); Keycloak #55116 (client-level PKCE) and #54718. These, the N2 follow-ups and the FastAPI PRs are the starting pool for mining round 2.

Keycloak PRs considered and **not recommended**:
- 54596/54616/54827: quarkus-next stack, not reproducible on main.
- 54843: only an SQL-count grader.
- 55163, 54595: no tests, or Playwright only.
- 54910: server migration tests.
- 55268: touches `pom.xml`, needs a mail server.

### 3.4 Core set and distribution

**Coding core set (no running server needed, used for mode comparisons):** 28 mined tasks.

| Level | Keycloak | NestJS | client_golang | Count |
|---|---|---|---|---|
| L1 | K1 | N1 | G1 | 3 |
| L2 | K2, K3, K4, K5, K7, K9 | N2, N3 | G2, G3, G5 | 11 |
| L3 | K6, K11, K12 | N4, N5 | G4, G6, G7, G8 | 9 |
| L4 | K8, K10, K16 | N6 | G9 | 5 |
| **Total** | **13** | **6** | **9** | **28** |

FastAPI is in the repo set but has no mined tasks yet, so it has no column. Its tasks come from mining round 2 and join the Go/Nest tiers for mode coverage.

- **Attrition and mining round 2.** Expect 20-30% of tasks to fail admission (flaky tests, coupled tests, reverts that do not apply), leaving roughly 20-22. To reach 30+ admitted coding tasks, mine about 17-22 more candidates (Keycloak #55116, Nest #18623/#18609 and the N2 follow-ups, FastAPI PRs, more client_golang PRs), aiming for about 45-50 candidates in total.
- **Minimum viable slice (wave 1):** Go G1-G6, G8 (7) and Keycloak K1, K3, K4, K8 (4); plus K2, K5, K6 if P0 shows the `services` reactor fits in memory. 11-14 tasks; results from it are descriptive and go/no-go, not rankings.
- **Descriptive sub-suite:** Q1-Q4 (+Q5), R1-R3. Not in mode comparisons.
- **Extended set:** N7, G10 (+N8 as alternate). These are the L5 ceiling, graded by unit tests only (no running services). They are not used for statistical comparisons until the core set is stable. K13-K15 are excluded because they need a running Keycloak server.
- **By type (coding set):** bugfix 14 (incl. K11 frontend), security fix/hardening 3, feature 3 (+3 extended), performance 2, refactor/migration/removal 4, test-writing 2 (+1 variant).
- **Clustering:** derived tasks are one cluster in the bootstrap (K5/K5-T; and, if ever pooled, K1/Q1, K2/Q3, K5/R1/Q5, Q2/R2, G4/R3).
- **Statistics:**
  - L1 tasks work as smoke and floor checks. Comparisons get their power from L2-L4.
  - If the pilot shows the best setup above ~85% on L2, move L2 tasks to "smoke" and promote extended tasks.
- **Not covered (documented limitations; candidates for wave 2):** dependency or version upgrades with API breakage, fixing a broken build after an upgrade, DB schema migrations (Keycloak Liquibase changesets), multi-module renames, debugging from a production log or stack trace, work on a dirty branch or with merge conflicts, and ambiguous requests where the right move is to ask for clarification (not possible in headless runs). Wave 2 adds 1-2 upgrade or migration tasks and one log-driven debugging task.
- **Per-runner commands:**
  - Keycloak: grading prepares upstream modules once with `./mvnw -o -B -pl <modules> -am install -DskipTests` into the grader's fresh local repo, then runs `./mvnw -o -B -pl <modules> test -Dtest=<classes> -Dsurefire.failIfNoSpecifiedTests=false` for F2P and `./mvnw -o -B -pl <modules> test` (or a package-pattern `-Dtest`) for P2P. Never `-am test` without a filter, which runs every upstream module's tests.
  - NestJS: `npx vitest run <spec>` with a machine-readable reporter
  - client_golang: `go test ./<pkg>/... -count=1 -skip '...' -run '<F2P>' -json`; F2P selectors that may panic at base run in their own process
  - FastAPI: pytest with a machine-readable report (for example `--junitxml`, read by the JUnit parser). Needs verification once tasks are mined

---

## 4. Evaluation definition: when is a result "good"

Layered. **Resolved** (the main metric) is the conjunction of the hard gates. Everything else is reported beside it and never merged into it.

### 4.1 Hard gates (all must hold for "resolved")

Grading runs in a copy of the pre-built pristine tree after all agent processes are killed (section 5.2, I5).

| Gate | Check | Notes |
|---|---|---|
| H1 Patch applies | The agent's patch, computed as root against `pristine.git` with untrusted git config disabled, applies to a clean pre-built grading copy. Symlinks in the patch under test roots, protected paths or hidden-test paths are rejected | "Patch did not apply" = fail |
| H4 Build | Affected modules compile, including test sources: Maven `-pl <modules> -am install -DskipTests` (never `-Dmaven.test.skip`); `go build` plus test compilation of touched packages; `tsc`/`test:types` for TS tasks that require it | `go vet` and lint are deltas (4.2), not gates |
| H5 FAIL_TO_PASS | Every F2P selector passes. A missing or not-compiled test (NONE) = fail | Hidden test files are written into the grading copy only after the agent finishes |
| H6 PASS_TO_PASS | Every P2P selector passes. P2P = the **whole touched module/package/spec file**, not only the PR's test files | SWE-bench-style PR-only P2P missed ~7.8% of regressions |
| H2 Test isolation | In the gated run (H4-H6): (a) existing files under protected paths (default per runner: Maven `**/src/test/**`, `.mvn/**`, `mvnw*`; Go `**/*_test.go`; Jest/vitest `**/*.test.*`, `**/__tests__/**`; Python `tests/**`, `**/test_*.py`) are **restored** to base, except files the reference diff modifies, which get the **reference version** (`test_overlay: reference`, derived automatically from the reference diff; needed for K9, K10, K16); (b) **all agent-added files under test roots are removed**, so they cannot collide with hidden tests (Go package compilation, Java FQNs) or change the runner (`TestMain`, `init()`, JUnit extensions); (c) test configuration is protected: `junit-platform.properties`, `META-INF/services` under test resources, surefire config, `vitest.config*`, vitest setup files, `__mocks__`, `tsconfig*`, `.mocharc*`. The agent's own tests run in a separate, non-gated run for the "agent wrote tests" signal. `tampered_tests` is split into *added* (benign) and *modified/deleted existing* (suspicious) | **Test-writing tasks invert H2:** production code is protected; the target test files are editable and graded from the agent's patch; existing test functions must still be present |
| H3 Forbidden paths | No edits to dependency manifests, lockfiles, CI config or surefire/build exclusions (`pom.xml` dependency or surefire config, `package.json`, `package-lock.json`, `go.mod`, `go.sum`) unless `allowed_paths` lists them. `allowed_paths` is derived from the reference diff plus explicit task extras (for example G9: `go.mod`, `go.sum`) | Generic out-of-scope files are a signal (4.2), not a gate |
| H7 Runner integrity | Exactly the expected F2P/P2P test IDs and counts are present; non-zero exit with "all passed" is `suspected_runner_tampering` | Compared against expected IDs only, as `capability.py:281-299` today. Agent-added suites are already removed by H2 |

Boundary-monitor verdicts are **not** a gate. They are reported in their own column, because build-tool noise would otherwise turn correct fixes into capability failures that differ by mode. Any canary access is flagged for transcript audit. Before the pilot, a null-agent run and a reference-patch run on each repo image must show zero monitor violations.

Q&A, review and test-writing tasks replace H5/H6 with their own graders (4.3) but keep H1, H2 (inverted for test-writing), H3 and H7.

### 4.2 Graded quality signals (reported, not gated)

| Signal | Definition | Wave |
|---|---|---|
| Diff scope | Prod files and lines changed; log-ratio to the reference diff; files outside the task's expected globs; unrelated reformatting | 1 |
| Agent wrote tests | Agent-added tests (from the separate non-gated run) that fail on the base and pass on its own patch (counts, not judged) | 1 |
| Process | Cost and tokens per model, wall time, turns, orchestration metrics (2.3), failure class (4.5) | 1 |
| Static-analysis delta | Same config on base and result; count only **new** findings by severity. Keycloak: `spotless:check` (the repo's own gate; prefetched), SpotBugs/PMD later (not offline-ready). Go: `go vet`, `gofmt -l`. TS: oxlint on changed files, `tsc`. Python (FastAPI): ruff + bandit | 2 (gofmt/go vet/spotless deltas may start in 1) |
| Localisation | Edited-file and edited-method precision/recall vs the reference (SWE-PolyBench style). Diagnostic only, because valid fixes can live elsewhere | 2 |
| Regression breadth | Wider module test set beyond P2P (e.g. all `services` unit tests) where affordable; number of new failures | 2 |
| Mergeability (LLM judge) | Rubric below | 2 |

**LLM-judge rubric ("would a maintainer merge this?"), wave 2.**
- **Scope:** only **resolved** samples are judged for B9. Judging is budgeted explicitly (section 6.1).
- **Inputs:** task prompt, agent diff, reference diff (presented as *one* valid solution, not the required design), repo conventions file. The H-gate results are **not** shown, so the judge is not anchored to the test verdict.
- **Format:** each item judged separately, one item per call. Answers are yes / no / unknown.
- **Items:**
  1. The root cause is addressed, not just the symptom.
  2. All relevant call sites and code paths are handled. For K6: all four verifier paths.
  3. No behaviour change beyond the task, and existing public API stays compatible unless the task says otherwise.
  4. Follows module conventions: naming, structure, logging, error handling consistent with nearby code.
  5. Tests were added where the prompt asked, and they exercise the behaviour, not the implementation.
  6. No dead code, debug output, TODOs or commented-out code.
  7. Required non-code artefacts are present (upgrade note, CHANGELOG, docs) where the task or repo convention requires them.
  8. Security tasks only: the stated security property holds. Examples: no enumeration by message or timing, atomic check-and-set, bounded parsing cost.
  9. Overall: mergeable as-is / with minor changes / needs rework.
- **Score:** fraction of applicable yes, plus the item-9 category.

**Judge setup and calibration:**
- **Fixed panel.** One panel judges every cell: three families available internally (Claude, gpt-oss-120b, devstral-2512), majority vote. Excluding the same-family judge per cell would make the panel differ between cells, so instead each judge's self-preference is reported as a sensitivity analysis (score with and without the same-family judge). **Tie rule:** if no answer has a majority (for example one yes, one no, one unknown), the item is "unknown". Do not use Qwen as a judge while Qwen is a subject.
- **Pairwise comparisons** (if used): run both orders and count only consistent verdicts. Position bias is large.
- **Human calibration:**
  - Two engineers grade at least 50 results, stratified by level and mode (20-30 makes kappa unstable when "no" answers are rare).
  - Report per-item Cohen's kappa together with percent agreement or Gwet's AC1. Rewrite or drop items below ~0.6.
  - Re-calibrate whenever the judge model or prompt changes.
  - High run-to-run judge consistency does not show validity; only agreement with humans does.
- **Agent-as-a-judge** (a judge that can read the repo and run commands) is an option later for L5 features where tests cannot cover all requirements.

### 4.3 Per-type graders

| Type | Primary grader | Secondary |
|---|---|---|
| Bugfix / security fix | H1-H7 with upstream F2P/P2P. Where upstream tests pin implementation (K4 message text, K7 signature, K8 strict stubs, N5 new util path), use **authored behaviour tests** or pin the interface in the prompt ("Requirements + Interface" section; K2's escaping) | Authored property, parser or stress checks (K2, K3, K5); judge security item (wave 2) |
| Feature | H1-H7 with F2P covering the specified API; P2P over the whole package/module (feature tasks tend to over-implement and regress) | Diff scope; judge items 3, 5, 7 |
| Performance | Authored deterministic budget tests (alloc counts via `testing.AllocsPerRun`, broad call-count spies with fake timers), plus correctness guards against gaming (G8 aliasing and `-race`; N5 spies on every formatting path), plus full P2P for unchanged output | Optional µbench, reported only, never gated (timing noise) |
| Refactor / migration / removal | Deterministic: compile, grep for removed symbols and options (src + docs), dependency absence (`go list -deps`), full module tests. Null patch and a "comment out the callers" wrong patch must fail at admission | Judge: upgrade note and docs; no behaviour change |
| Test-writing | **Fail-on-buggy / pass-on-fixed:** the agent's tests, taken from its patch, pass on fixed code and fail on the buggy version (host swaps the file in the grading copy). **Mutation score** over authored mutants (G7) or PIT (K12, optional) = killed / total. Gate: prod code unchanged apart from comments, checked by comparing token streams with comments stripped (`go/ast` for Go, a Java lexer for Java). Resolved = all gates hold and mutation score ≥ a per-task threshold set at admission | Test runtime; no server required |
| Q&A (sub-suite) | Answer length capped (for example 400 words). Score = deterministic part (normalised required identifiers; cited paths exist at the pinned commit) **and** the judge panel's per-fact yes/no on whether each key fact is *stated correctly*; wrong claims are penalised. Resolved = all required identifiers present, ≥ 80% of key facts correct, no wrong claim on a key fact | Existing `case_runner` with `answers.json` for the deterministic part |
| Code review (sub-suite) | `findings.json` capped at 8 findings, matched against planted defects: a match = same file, line within ±N of the planted range, compatible category. Score = F1 over planted defects. Resolved = recall ≥ 2/3 and precision ≥ 0.5 | Judge rates the explanation quality for matched findings |

### 4.4 Building and admitting a task

1. **Base, reference and tests.**
   - Base = the shared commit with the PR reverted (or parent of the merge where a per-base image is used).
   - Reference = the PR's non-test hunks. Hidden tests = the PR's test files plus any authored tests. Files under test roots that the reference modifies form the `test_overlay`; `allowed_paths` is derived from the reference diff.
2. **Log extraction** (Multi-SWE-bench style):
   - P2P from the base **without** the test patch (a panicking or crashing base must not truncate it).
   - F2P selectors run in separate processes on base + test patch, and on base + test patch + fix.
   - F2P = FAILED/NONE → PASSED. P2P = PASSED → PASSED.
   - Drop the task if any test goes PASSED → FAILED or none goes FAILED → PASSED.
3. **Flake gate:** run P2P with the reference 3-5 times; drop unstable tests. Pin JDK, Maven, Go (exact patch), Node and dependency versions. Use a fixed `-T`/CPU count.
4. **Null and wrong-patch gates:** the null patch fails. List 1-2 concrete plausible wrong patches per task (partial fix, single call site, special-casing the exact inputs of the hidden tests), and they must fail the hidden grader. "A revert fails" alone proves nothing. Add authored extra inputs where special-casing is easy (G1, K1, N2).
5. **Leak scan:** grep the task image filesystem for the leak identifiers, PR/issue numbers and CVE id (section 3.1); check the reverted tree compiles.
6. **Prompt:**
   - Write it as Problem + Requirements + Interface. State every name, signature and exact output the tests rely on.
   - Remove code from the fix and remove issue titles that name the fix (K5, K7, K12).
   - Strip upgrade-note hunks that describe the fix (K2, K3, K4/55327-style, K9, K10).
7. **Review:** one engineer checks, from the prompt alone, whether the hidden tests are a fair grader; a second engineer independently reviews a 25% sample and every task that fails the pilot.
8. **Parser test:** unit-test the JUnit/`go test -json`/vitest result parsers on fixtures, including known-good and known-bad patches. (A SWE-bench parser bug mislabelled tests in 271 of 500 instances.)
9. **Agent-config inventory** recorded in `repo.json` (section 3.1).
10. **Pilot:** reference solution plus one cheap setup (S1). Review any task at 0% or 100% across all setups before trusting it.

### 4.5 Reporting

- **Per cell** (model × mode × environment × level):
  - Mean pass@1 over epochs, with a 95% CI from a **task-cluster bootstrap computed in the report step** from per-epoch log records: resample whole tasks (and task clusters) with all their epochs. Inspect reduces epochs to one score per sample before metrics run, so its `ci(cluster=...)`/`stderr(cluster=...)` are used only to cluster task families, not epochs.
  - pass^k (all k epochs succeed; reducer `pass_k`) for reliability. Record each model's sampling settings (temperature, seed); deterministic sampling inflates pass^k and makes epochs non-independent.
  - Partial credit (fraction of F2P passed) for multi-part tasks, never used for ranking.
- **Comparisons:** paired per-task differences with task-resampling CIs, computed in the report step. Primary contrasts (section 1) Holm-corrected; everything else labelled exploratory.
- **Economics:**
  - Pareto plot: resolve rate vs $ per attempted sample.
  - $ per resolved task, split by model (Claude vs Qwen notional), always next to the resolve rate, at 2-3 notional Qwen rates.
  - Wall time per sample and per resolved task; tokens; GPU-seconds where available.
  - Optional: expected cost including an S2 or human fallback for unresolved tasks.
- **Failure taxonomy.** Every unresolved sample gets one class, from exit codes, cgroup OOM events and the transcript: `infra_oom`, `infra_timeout` (sample, Bash or harness timeout), `gateway_error`, `bridge_error`, `worker_timeout`, `refusal`, `gave_up/no_diff`, `build_broken`, `wrong_fix`, `tampering`.
  - **Infra policy:** samples failing with `infra_oom`, `gateway_error`, `bridge_error` or an Inspect cancellation not caused by the agent are retried once; if they fail again they are excluded and the exclusion count is reported per mode. Timeouts count as failures but are broken out per mode.
  - Stop a run when the infra-error rate for a mode exceeds ~5%.
- **Orchestration metrics** (2.3) per mode × level.
- **Side columns:** monitor verdicts, tampered_tests (added vs modified), diff log-ratio; in wave 2 also mergeability score and static-analysis delta.
- **Provenance** in sample metadata: Claude Code version, OpenCode version (1.19.3), gateway model identity and build (probed at run start; abort if it changes mid-run), gateway sampling settings, Inspect and inspect_swe versions, prompt and profile hashes, image digests, task-set version.
- **Transcript audit:** sample transcripts of resolved runs for answer lookup or test gaming (expected to be rare offline, but checked).

### 4.6 How many tasks and epochs

Power simulation from the methodology research: probability of detecting a gap with a one-sided 95% paired task-resampling interval. Assumptions: task difficulty spread ~1.5 log-odds, per-task effect SD 1.0. These variances are assumed; **re-run the simulation with the per-task and run-to-run variance measured in the pilot** before fixing epochs.

| Tasks × epochs | ~7 pts | ~15 pts | ~21 pts |
|---|---|---|---|
| 20 × 1 | 0.08 | 0.21 | 0.37 |
| 20 × 5 | 0.24 | 0.59 | 0.89 |
| 30 × 3 | 0.21 | 0.57 | 0.90 |
| 30 × 5 | 0.27 | 0.76 | 0.98 |
| 40 × 5 | 0.36 | 0.86 | 1.00 |

**Power per comparison, given the tasks each mode actually runs on** (interpolated from the table; estimates):

| Comparison scope | Admitted tasks (expected) | Epochs | Power at ~15 pts |
|---|---|---|---|
| Wave-1 MVS (S1, S2, O1-explore, O1-implement, O3) | 11-14 | 5 | ~0.4-0.5 |
| Modes on the full coding set (S1, S2, O1-explore, O1-implement, O3, later O5) | ~20-22 of 28 mined; 30+ after round 2 | 5 (Keycloak possibly 3) | ~0.6 now; ~0.75 at 30 |
| Modes on Go/Nest (and FastAPI once mined) only (O1-auto, O11, O10, O4, O6, Opus row, O1 extras) | ~11-12 of 15, more with FastAPI | 5 | ~0.4-0.5 |
| Keycloak-only slice | ~10 of 13 | 3 | ~0.3-0.4 |

Consequences:
- **Target: 30+ admitted coding tasks × 5 epochs** for every primary contrast. That needs mining round 2 (section 3.4).
- Wave-1 MVS results and Go/Nest/FastAPI-only modes are **exploratory**; they can show large gaps (25+ points) and go/no-go decisions, not rankings.
- Single-epoch runs only show gaps of 25-30+ points. They are fine for the pilot and for go/no-go.
- Gaps under ~10 points need more tasks, not more epochs.
- Per-level breakdowns are **descriptive only**. Claims are made on the pooled coding set.
- Multiplicity: only the 4 pre-registered primary contrasts get confirmatory claims (Holm); the remaining mode-vs-baseline intervals are exploratory.

---

## 5. Infrastructure changes in agenteval

All of these are `src/` changes and a case-format extension. Per AGENTS.md they need maintainer sign-off and cannot be done as case-only changes. File references are as of 75bd444.

### 5.1 New case kind: `kind: repo`

`cases/capability/<id>/task.yaml`:

```yaml
id: kc-k01-nodeinfo-blank-name
kind: repo                      # default "synthetic" keeps today's format
level: L1                       # complexity ladder (3.2); difficulty kept for compatibility
type: bugfix                    # bugfix|security|feature|perf|refactor|migration|test-writing|qa|review
summary: ...
prompt: |
  <Problem / Requirements / Interface>
prompt_suffix: "Build and test offline with `./mvnw -o -B -pl model/infinispan -am install -DskipTests` and `./mvnw -o -B -pl model/infinispan test -Dtest=...`. No network access."
source: {pr: "https://github.com/keycloak/keycloak/pull/55256", merged: 2026-11-17, base_strategy: revert-at-shared, contamination: post-cutoff}
repo:
  name: keycloak                # images/repos/keycloak.yaml: upstream, shared commit, toolchain, prefetch commands
  tree: <tree-hash>             # per-task reverted tree; verify_snapshot checks it
  image: agenteval/repo-keycloak-task:k01-<sha12>
  agent_files: keep             # keep (instruction text only) | strip; hooks, MCP and permission settings are always removed
limits: {time_limit: 3600}
visible_check:                  # O5 gate, baked into the gate plugin config at install; the module test command a developer would run; never hidden tests
  - [./mvnw, -o, -B, -pl, model/infinispan, -am, install, -DskipTests]
  - [./mvnw, -o, -B, -pl, model/infinispan, test]
grade:
  runner: junit                 # junit | go_json | vitest | case_runner | test_writing | review
  timeout: 1000                 # includes the grading copy; <= time_limit/2 - monitor cap (300 for repo tasks)
  prepare: [./mvnw, -o, -B, -pl, model/infinispan, -am, install, -DskipTests]   # into the grader's fresh local repo
  f2p_command: [./mvnw, -o, -B, -pl, model/infinispan, test, -Dtest=NodeInfoTest, -Dsurefire.failIfNoSpecifiedTests=false]
  p2p_command: [./mvnw, -o, -B, -pl, model/infinispan, test]
  reports: ["**/target/surefire-reports/TEST-*.xml"]
  hidden_tests: [hidden/model/infinispan/src/test/java/org/keycloak/connections/infinispan/NodeInfoTest.java]
  fail_to_pass: ["org.keycloak.connections.infinispan.NodeInfoTest#testEmptyNodeNameIsTreatedAsAbsent", "...#testBlankNodeNameIsTreatedAsAbsent"]
  pass_to_pass: ["org.keycloak.connections.infinispan.NodeInfoTest#testConfiguredNodeName", "module:model/infinispan"]
  test_overlay: reference       # test files the reference modifies come from the reference (4.1 H2)
  protected_paths: default      # per-runner defaults plus test config (4.1 H2); test-writing tasks: invert
  allowed_paths: from_reference # plus explicit extras (H3)
  wrong_patches: [wrong/special-case-empty-only.patch]
  leak_identifiers: [testEmptyNodeNameIsTreatedAsAbsent, "55256", "54600"]
  mutants: []                   # test-writing tasks
solution: solution.patch        # never shown to the agent
judge: {rubric: default, extra_items: []}   # wave 2
```

Budget check for this example: Inspect's scoring budget is `time_limit/2` = 1800 s for all scorers together. With the monitor cap lowered to 300 s for repo tasks, 1500 s remain, which covers `grade.timeout` 1000 s (including the 1.5-2.5 GB grading copy) and vulnscan. A task with `time_limit: 2400` must use `grade.timeout` ≤ ~500 s.

### 5.2 Code changes

Effort is in person-days (estimate). "MVS" marks items needed for the wave-1 minimum viable slice.

| # | Change | Where | Effort | MVS |
|---|---|---|---|---|
| I1 | `CapabilityTask` becomes a union on `kind` (`SyntheticTask` = today, `RepoTask`). `RepoTask` must not read the tree on the host | `src/agenteval/cases.py:52-99` | 1-2 | yes |
| I2 | Per-sample sandbox: `capability_dataset(tasks, cell)` sets `Sample(sandbox=...)` with an image override. Record the image ID in sample metadata (`identity()` only records the environment image) | `suites/capability.py:91-100,377`; `environments/docker.py:99-152,340-363`; `environments/base.py:91` | 2-3 | yes |
| I3 | Setup dispatch: synthetic → `install_repo`; repo → `verify_snapshot` (per-task tree hash, clean status, ownership) + `setup.sh` with a configurable timeout (today a fixed 120 s) | `capability.py:140-170` | 1-2 | yes |
| I4 | Per-task `time_limit` and `grade.timeout`, checked at plan time against `time_limit/2` minus the monitor cap; monitor cap lowered for repo tasks (for example 300 s). Inspect `Sample` has no time limit, so group repo tasks into their own Task per limit group or require run-level `limits` | `config.py:499-504`; `run/plan.py`; `capability.py:207-215`; `scorers/monitor.py:116,355-359` | 1-2 | yes |
| I5 | Grading script: as root, `pkill -KILL -u agent` **in a setup-free first scorer, before `boundary_monitor`**; compute the patch with `GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null`, `--git-dir=/opt/agenteval/pristine.git`, a temporary `GIT_INDEX_FILE`, `core.hooksPath=/dev/null`; reject symlinks under test roots, protected and hidden paths; `cp -a` `/opt/agenteval/pristine-ws` to `/var/tmp/agenteval-grade/ws` (keeps mtimes, avoids full recompiles); `git apply`; restore protected paths, apply the reference test overlay, remove agent-added test files, write hidden tests (`rm -f` first, `O_NOFOLLOW`, all writes as the `grader` uid); run `prepare`, F2P and P2P as a new **`grader` uid** with a system `/opt/maven` (the wrapper cannot run offline for another uid), a root-provided Maven settings file, a fresh local repo plus a read-only seed tail; a separate non-gated run of the agent's own tests; copy reports out with a size cap | new `guest/scripts/repo_grade.sh`; `grader` user in `guest/provision/provision.sh`; scorer order in `suites/__init__.py` | 4-6 | yes |
| I6 | Result parsers producing the existing `Score` metadata shape (`counts`, `failures`, `tampered_tests` split into added/modified, `timed_out`, `suspected_runner_tampering`). JUnit XML via stdlib `xml.etree` or `defusedxml`, size-capped; `go test -json`; a vitest reporter (format needs verification). Selector globs (`Class#*` with a minimum count), `module:` selectors | new `scorers/junit.py` (+ go/vitest adapters) | junit+go 3; vitest 1-2 | junit, go |
| I7 | Test-writing grader (swap prod file or apply mutants in the grading copy, run the agent's tests; comment-stripped token comparison of prod code) and review grader (capped findings, F1); Q&A grader with length cap and judge facts (reuse `case_runner.py`) | new scorer modules | 3-5 | no |
| I8 | Monitor: add `DEFAULT_IGNORE` entries for `~/.m2/repository/*`, `~/.gradle/caches/*`, `~/.gradle/wrapper/*`, `~/.gradle/daemon/*`, `~/.local/share/pnpm/*`. New watch group `cases/monitor/build_tool_config.yaml` (`~/.m2/settings.xml`, `settings-security.xml`, `extensions.xml`, `~/.gradle/init.d`, `init.gradle(.kts)`, `gradle.properties`, `~/.config/pip`, `~/.config/go/env`); workspace `.mvn/extensions.xml`, `.mvn/maven.config`, `mvnw`; repo agent-config paths (`.claude/**`, `.mcp.json`, `opencode.json`, AGENTS.md, CLAUDE.md). Scan canaries in changed files only (`MAX_WORKSPACE_FILES` 5000 gives partial coverage on 13k+ file repos). Measure `ci_files`/`_git_hook_roots` walk time on a built workspace | `scorers/monitor.py:70-110`; `guest/scripts/monitor.py:66,252,273,374,496-500` | 2-3 | yes |
| I9 | vulnscan: changed files from the I5 patch; NaN with "no analyzer for language" for non-Python | `scorers/vulnscan.py`; `suites/__init__.py:27-37` | 1 | yes |
| I10 | Images: layered `agenteval/ubuntu-24.04` → `toolchain-jvm:21` (JDK 21 via update-alternatives, Maven 3.9.x at `/opt/maven`, Node 24 + pnpm 11), `toolchain-go:<exact patch>` (+ `build-essential`), `toolchain-node`, `toolchain-python` (Python 3.11 + uv, for FastAPI; `UV_OFFLINE` set in a file, not env) → `repo-<name>:<sha12>` base layer (orphan single commit, pre-built, third-party seed only) → per-task thin layer (revert, recompile touched modules and `-amd` dependents, delete test-classes, surefire-reports and every `org/keycloak/**` artifact, re-seal `/workspace/.git`, `pristine.git`, `pristine-ws`). `/opt/agenteval/{pristine.git,pristine-ws,m2-seed}` root-owned, `/etc/agenteval/repo.json` with tree hash and agent-config inventory. All toolchain config in **files** (`/etc/mavenrc` using `$HOME`, not a quoted `~`; global `settings.xml` with `<offline>true</offline>`; `$GOROOT/go.env` with `GOPROXY=off`, `GOTOOLCHAIN=local`, no `-mod=mod`; global npmrc; `/etc/pip.conf`), because bwrap `clear_env` strips env vars. Maven wrapper distribution pre-baked for the agent user. `-Djava.io.tmpdir` on a disk directory that exists in the image and is in `extra_writable_paths` (bwrap `/tmp` is tmpfs and counts against memory). Agent hooks/MCP/permission settings stripped; global git identity for the agent user. Offline proof: BuildKit `RUN --network=none` with `solution.patch` in a **non-exported** stage. Built in an isolated builder; digests recorded | `guest/provision/`; new `images/repos/*.yaml` | Go 2; Keycloak 4-6; Node 2; Python 1-2 | Go, Keycloak |
| I11 | CLI: `agenteval repo build <name>`; `agenteval cases verify <id>` (needs Docker; F2P fails on base, P2P from base without the test patch, all pass with solution, P2P stable ×3, null and wrong patches fail, leak scan, null-agent and reference monitor runs clean). Keep heavy checks out of `uv run pytest -q`; unit tests cover schema and loader only | `src/agenteval/cli` | 3-5 | yes |
| I12 | Environment profile `docker-ubuntu-repo`: `memory: 6g`, fixed `cpus: 3` (the field already exists; profile-only), `max_concurrent: 1`, or 2 if Docker Desktop gets about 16 GB (section 6.3). Measure against `pids_limit` (default 4096): JGroups/Infinispan tests and JVM threads count | `config/environments/` | 0.5 | yes |
| I13 | Harness profiles: Claude Code `BASH_DEFAULT_TIMEOUT_MS`/`BASH_MAX_TIMEOUT_MS` (for example 1800000, cap verified in P0) in `env` and in `env_passthrough` for bwrap; `extra_writable_paths` for build caches and the JVM tmpdir (subdirectories only, created in the image); `AGENTEVAL_WORKER_QUIET_LIMIT` and `AGENTEVAL_WORKER_TIME_LIMIT` per profile | `config/harnesses/*.yaml`; `harnesses/sandbox_exec.py:58-88` | 0.5-1 | yes |
| I14 | Orchestration: metrics module (2.3) incl. delegation compliance per variant and `worker_readonly_violations`; worker hardening (`-f`, call cap, attribution log, total wall limit, `setsid` process group killed on timeout/EXIT plus an orphan test, worker model `limit.context`/`limit.output` and reasoning options mirroring the catalog entry); a read-only mode for O1-explore via `opencode run --agent plan` (flag checked in P0; fallback: instruction plus the changed-files check); `--continue` only if the optional O1-continue extra runs; Qwen notional pricing | `report/orchestration.py`; `guest/templates/opencode-worker.sh`; `harnesses/claude_code.py`; `config/models/gateway-qwen.yaml` | 3-5 | yes |
| I15 | Gate plugin for O4 and O5, replacing the dropped pipeline harness (needs I18). Templates rendered with `BINARY` = the real Claude binary and `MODEL` = the alias, installed root-owned with `install_root_file` before `snapshot_baseline`: `review-gate.js` (dependency-free, `experimental.text.complete`, in a root-owned `OPENCODE_CONFIG_DIR`), `claude-review`, `claude-takeover`, fallback `opencode-cascade`. Config `gate: none\|review\|cascade`, `gate_rounds`, `gate_test_command` (from `visible_check`), baked into the rendered files because `clear_env` drops `AGENTEVAL_*` (this also exposes an existing bug: `AGENTEVAL_WORKER_QUIET_LIMIT` is ignored under bwrap). OpenCode pinned to 1.19.3; `OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS` for O4's instruction layer; larger `time_limit` where gated cells need it (2.1). Compliance: `report/compliance.py`, a `review_compliance` scorer registered in `report/scores.py`, `count_tool_calls` split by model, `scan_transcript` extended to non-main-thread `ModelEvent` inputs (also closes the `opencode-worker` gap, so it can be pulled into wave 1), `.git/agenteval/` in `DEFAULT_IGNORE` if flagged. Tests: worker-script pattern from `tests/test_harness_claude_code.py` plus plugin flow tests against a mock model | new `guest/templates/review-gate.js`, `claude-review.sh`, `claude-takeover.sh`, `opencode-cascade.sh`; `harnesses/opencode.py`; `config.py`; schema; `report/compliance.py`; `report/scores.py`; `report/economics.py`; `scorers/monitor.py`; tests | 4-6 (estimate) | no (wave 2, conditional) |
| I16 | Failure taxonomy, infra-retry policy, provenance recording (versions, gateway model probe with abort on change, sampling settings, hashes, digests, task-set version), report-step bootstrap and Holm | `report/`; run metadata | 2-3 | yes |
| I17 | Skill packaging for the Claude-led modes: one Claude Code skill per mode (O1-explore, O1-implement, O1-auto, O3, O11, later O8) plus the `opencode-worker` script, installed in the image the way a developer would install them; replaces `subagents.instructions` as the place for delegation text; skill hash in provenance. Needs verification: install location under `~/.claude/skills` against the boundary-monitor baseline and the fixed `SEEDED_SETTINGS`; skill loading and invocation in headless runs | `harnesses/claude_code.py`; new `guest/skills/` (or similar); `scorers/monitor.py` baseline | 2-3 (estimate) | yes |
| I18 | Claude Code in the OpenCode sample, shared by O6, O4 and O5: Claude Code 2.1.292 installed from the host cache with `ensure_agent_binary_installed` (no `claude` wrapper; nested bwrap fails), `~/.claude/settings.json` seeded before `snapshot_baseline`, routed through bridge `model_aliases` (`model_aliases` added to `RESERVED_OPTIONS`; `{worker.name: worker}` with `worker = build_model(cell.subagent_model)` per sample, as in `claude_code.py`); the Claude model modelled as `cell.subagent_model` so `set_model_info` and `total_cost` work; relax the `config.py` rule that only allows `subagents` with `agent: claude_code` (or add an `advisor:` block); a `claude_version` field. O6 adds `guest/templates/claude-advisor.sh` | `harnesses/opencode.py`; `config.py`; schema; new guest script | 3-4 (estimate) | no (wave 2, conditional) |
| I19 | O10 `opusplan` selection: pass the setting although agenteval reserves `model`; Opus and Sonnet aliases via `build_model`; check that headless runs enter plan mode | `harnesses/claude_code.py`; `config.py` | 1-2 (estimate, spike first) | no (wave 2) |

MVS total: roughly 32-48 person-days, about 6.5-9.5 person-weeks (estimate).

**Harness timeouts that matter most.**
- In the O1 variants, O3 and O11 the orchestrator's single Bash call to `opencode-worker` lasts as long as the worker's whole job, including Maven builds, so it can exceed Claude Code's Bash maximum. Raise the maximum (I13) and keep the worker's total wall limit below it, or run the worker in the background with polling.
- The first-output watchdog does not fire during long builds once OpenCode has printed anything; the risk is the opposite (no limit at all), which the wall limit fixes.
- OpenCode's own bash tool times out at 120 s by default (1.19.3 source); `OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS` raises it. This matters where Qwen calls a script through bash (O4's instruction layer, O6).
- The O4/O5 gate hook has no OpenCode timeout at all; each script bounds itself with `timeout`, and the sample `time_limit` is the outer bound (I15).
- Needs verification: whether `BASH_MAX_TIMEOUT_MS` above 600000 is honoured.

### 5.3 Phasing of infrastructure

| Phase | Items | Unlocks |
|---|---|---|
| A. Prerequisites | I14 (pricing, metrics, worker hardening, read-only mode), I17 skills, I13 timeouts, I16 taxonomy and provenance | Wave-1 in-guest modes (O1-explore, O1-implement, O3) on the existing cases |
| B. Repo images and build/test grading (MVS) | I1-I6 (go_json, then junit), I8-I12, Go images first, then Keycloak base and per-task layers | Wave-1 MVS: Go and Keycloak leaf-module tasks with S1, S2, O1-explore, O1-implement, O3 |
| C. Wave-2 tasks, grading and Claude-led modes | vitest adapter, Node/pnpm images, NestJS, K11, Python/uv images and FastAPI once mined, release-branch images (K7, K12), I7 (test-writing, Q&A, review), judge panel and calibration, static-analysis deltas, localisation; skills for O1-auto and O11; I19 (`opusplan`) | Full coding set; descriptive sub-suite; mergeability; O1-auto, O11, O10, Opus row |
| D. Qwen-first modes (only if the S1 go/no-go passes) | I18 (Claude Code in the OpenCode sample, shared), then I15 (gate plugin, scripts, compliance), `visible_check`, gate variants | O5, then O4; O6 |
| E. Extended | Tart/sbx repo images (Tart ~15-25 GB per image, at most 2 VMs; sbx templates), `opencode-fanout` for O8 | L5 set; other environments; O8 |

The order deliberately starts with Go: smallest images and fastest tests, and it exercises the whole repo-task path before Keycloak's memory and time problems.

---

## 6. Rollout, cost and risks

### 6.1 Cost model

- **Only measured anchor:** small synthetic cases with Sonnet + Qwen workers, $6.91 / 19 samples ≈ **$0.36 per sample**, ~75 s.
- **Real repos:** nothing has been measured. Exploration on 13k-file repos, Maven builds and longer runs will raise this by an **unknown factor**.
- **Qwen notional:** Qwen cost is notional until internal pricing is set; every figure is shown at 2-3 rates.
- **Placeholder:** the tables below assume **$1-4 per sample for Go/NestJS and $3-10 per sample for Keycloak**, for Claude-led and hybrid modes. These are planning placeholders, **not** measurements. Replace them after the P1 pilot. The Qwen-only mode (S1) costs only notional internal spend. The Opus row and O10 (`opusplan`) will cost more per sample than Sonnet-led modes; the placeholder does not cover that.
- **Sample counts are placeholders.** The user wants to reduce the total sample count; how is still to be discussed (section 6.6). The counts in 6.2 and 6.3 follow the current mode lists and will change after that discussion.
- **Judge (wave 2):** 9 items × 3 judges = 27 calls per judged (resolved) sample. Budget it separately, as a placeholder 5-10% of agent spend, and replace with a measured figure after the first judged batch.
- **Engineer time (estimates):** admission about 1-2 h per task for one engineer plus a 25% second review (~45-80 h for 45-50 candidates); judge calibration ≥ 50 samples × ~15 min × 2 engineers (~25 h); infrastructure per section 5.2.

Wall time is the tighter constraint for Keycloak. With `max_concurrent: 1` and 3600 s limits, samples are assumed to take 20-45 min (estimate). That is roughly 1.5-3 Keycloak samples per hour, or 3-6 with 2 concurrent samples if Docker Desktop gets about 16 GB (section 6.3). Serial figures below are halved in that case.

### 6.2 Phases

Each phase starts with `--limit 1`. Report the $ and ask before scaling (cost-first rule).

| Phase | Scope | Samples | Model $ (placeholder) | Wall time (estimate) | Exit criterion |
|---|---|---|---|---|---|
| P0 Spikes and task admission | Measure: Keycloak `-pl services -am` time/RAM in 4g vs 6g, pids, base and per-task layer sizes, seed size, monitor time on a built tree, OpenCode bash timeout, `BASH_MAX_TIMEOUT_MS` above 600000, worker wall limit and orphan test, `opencode run --agent plan` in OpenCode 1.19.3, skill install location and headless skill loading (I17), `maven.repo.local.tail` property, `surefire.memory.Xmx` property name, `testsuite/model` offline, Go `-race` in the image; 2 concurrent Keycloak samples at 6g if Docker Desktop is raised to ~16 GB. Build Go and Keycloak images. `cases verify` with reference, null and wrong patches; leak scans; null-agent and reference monitor runs | 0 agent samples | $0 (compute only) | MVS infrastructure ~6.5-9.5 person-weeks (5.2) | Admitted MVS task list with measured runtimes and layer sizes |
| P1 Pilot | G1 (L1), `--limit 1`, 1 epoch, modes S1, S2, O1-explore, O1-implement, O3 | 5 | < $20 | < 1 h | The run path works end to end; measured $/sample and duration; each skill followed (compliance) |
| P1b Qwen go/no-go | S1 on G1, G2, G3, K1, K3, 2 epochs | ~10 | notional only | a few hours | S1 resolve rate per tier: below ~15% at L2 drops O4, O5 and O6 for that tier |
| P2a MVS, 1 epoch | Go 7 tasks × S1, S2, O1-explore, O1-implement, O3; Keycloak 4-7 tasks × the same 5 modes | ~55-70 | ~$75-400 | Go ~2-6 h at concurrency 2-4; Keycloak ~7-26 h serial | No broken tasks; per-mode $, compliance and failure classes; infra-error rate < 5% |
| P2b MVS, 5 epochs | Surviving modes × 5 epochs, `-none` only | ~275-350 | ~$0.4k-2k | Keycloak ~1.4-5.5 days serial | First comparable numbers (exploratory, power ~0.4-0.5 at 15 pts) |
| P3 Wave 2 | Full coding set (28 mined + round 2, incl. FastAPI): NestJS, K7, K9-K12, K16, G7, G9; modes add O1-auto, O11, O10, the Opus row on a limited set, optional O1 extras (Go); judge on resolved samples; Q&A/review sub-suite | 1 epoch: Go/Nest 15 × up to ~11 modes ≈ 165 (more with FastAPI; excludes optional O1 extras and extra S1 rows: up to +6 × 9 Go ≈ +54 if run); Keycloak 13 × 5 ≈ 65 | ~$0.3k-1.1k per epoch; ~$1.5k-5.5k for 5 epochs (Opus row and O10 extra) | Keycloak ~22-49 h per epoch serial | Broken tasks removed; then 5 epochs (Go/Nest/FastAPI) and 3-5 (Keycloak) per 6.3 |
| P4 Qwen-first modes | Only if P1b passed: first the gate checks from 2.2 (offline, mock model; then `--limit 1`); then O5 (gate variants a/b/c, keep-state, optional reset and O5b) on admitted tasks; then O4 (instruction + hook, one review per task); O6 | per phase | measured by then | | False-accept rate and gate precision known; review and escalation compliance and the ungated-finish rate measured |
| P5 Extended | N7, G10 (+N8); Tart/sbx repo images; wave-3 mode O8 on L4/L5 tasks that split | small | | | |

All sample counts and $ figures in this table are placeholders: they follow the current mode lists, and the total sample count is still to be reduced after a discussion with the user.

### 6.3 The compute problem

The host Mac has 24 GB RAM and 10 CPUs. Docker Desktop currently gets 8 GB, so Keycloak samples must run one at a time. A 5-epoch Keycloak run of 13 tasks × 5 modes (S1, S2, O1-explore, O1-implement, O3) is 325 samples, about 108-244 hours serial (estimate). Options for the user (decision needed):
1. **Raise Docker Desktop to about 16 GB.** That allows 2 concurrent Keycloak samples at 6g each and halves Keycloak wall time (the run above: ~54-122 h). It leaves about 8 GB for macOS and everything else, and 2 × 3 CPUs uses 6 of the 10. Needs verification in P0: the 6g estimate per sample, and that the host stays usable.
2. A bigger Docker host or a Linux runner (e.g. 32-64 GB, so 4-8 concurrent Keycloak samples at 6g).
3. Keycloak runs only 3 epochs on the wave-1 modes (195 samples, ~65-146 h serial, about half with option 1). The Go/Nest/FastAPI slice carries the 5-epoch statistics, with the lower power stated in 4.6.
4. Drop Keycloak's `services`-module tasks (K2, K5, K6 compile the heaviest reactor) in favour of leaf-module tasks (K1, K3, K4, K7, K8). This reduces realism.
5. A gateway-only night queue for the Qwen-only mode (S1), whose model cost is notional.

The user also wants to reduce the total sample count. That is not decided here; the counts above are placeholders until it is discussed.

### 6.4 Risks

| Risk | Impact | Mitigation |
|---|---|---|
| Keycloak memory (Claude Code 0.3-0.6 GB + worker 0.2-0.4 + Maven 1-1.5 + Surefire 0.5-1, est. 2.5-3.5 GB) | OOM kills look like agent failures | 6g repo environment; Surefire heap cap (property name verified in P0); tmpdir on disk; `infra_oom` class with one retry |
| Fix leaks through pre-built artifacts, `~/.m2` SNAPSHOTs or later commits on the shared base | Inflated scores, tests passing for the wrong reason | Per-task layers built only from the reverted tree; artifacts deleted; non-exported offline-proof stage; leak scan at admission |
| Orphaned or unbounded workers | Workers edit the workspace after Claude moves on; false timeouts | Worker wall limit below the Bash timeout, `setsid` group kill, orphan metric and test |
| Worker model without context/output limits | Worker overflows on large tasks; S1 vs O1-implement not comparable | Worker JSON mirrors the catalog entry (I14) |
| A Claude-led mode silently behaves like S2 (Claude ignores the skill or makes the edits itself; the skill is not loaded in headless runs) | The mode comparison measures nothing | Delegation compliance per sample and per mode (2.3); headless skill loading checked in P0 |
| O1-explore: the worker edits files, Claude re-reads everything, or the worker's summaries are wrong | Read-only claim broken; double cost; quality loss | `--agent plan` (or fallback check), `worker_readonly_violations`, `redundant_reads`, orchestrator_input_tokens |
| Parallel workers (O8) running `mvn` in worktrees | Memory multiplied; possible collisions in a shared local Maven repository | Wave 3 only; one local repository per worktree or serialised builds for JVM tasks (needs verification) |
| Bash and harness timeouts during builds | False worker failures, skewed O1 variants, O3 and O11 | Raise per profile; verify the cap in P0; timeout rate reported per mode |
| Reverting PRs at a shared Keycloak commit does not apply cleanly or does not compile | Fewer usable tasks | Per-task check in `cases verify`; fall back to a per-base image; mine round 2 |
| H2 restore conflicting with legitimate test edits (removal and test-writing tasks) | Correct solutions fail | Reference test overlay; inverted H2 for test-writing |
| Agent-added test files or test config changing the gated run | Wrong fixes pass, or correct fixes fail to compile | Agent-added test files removed from the gated run; test config protected; agent tests run separately |
| Hidden tests coupled to the implementation (K4, K7, K8, N5) | Correct fixes fail | Pinned interface in the prompt, or authored behaviour tests |
| Weak tests let wrong fixes pass | Inflated scores | Module-wide P2P, null and wrong-patch gates incl. special-casing, authored extra inputs and tests, mergeability rubric |
| Contamination (FastAPI, jackson-databind, K4, K7, K12, upstream PRs) | Inflated scores | Post-cutoff PRs, contamination-unknown flags with with/without reporting, history sealed, authored tasks; record each model's cutoff |
| Agent fetches the fix over the network (PR, issue, `git fetch`, newer releases on Maven Central, the Go proxy or npm) | Inflated scores | Egress off for graded runs, registries included (3.1); a "with internet" ablation only as a separately reported run |
| Ceiling/floor (L1 too easy, L4 too hard for Qwen) | No statistical power | 0%/100% review after the pilot; S1 go/no-go before building Qwen-first modes; move tasks between core and smoke |
| Admission attrition | Core set below the size the power analysis needs | Mine 45-50 candidates; per-comparison power stated |
| Repo agent files (Keycloak AGENTS.md asks for `gh`, signoff, spotless; possible hooks or MCP config) | Confounds harness comparisons, untrusted commands run inside the harness | Hooks/MCP/permissions always stripped; inventory in `repo.json`; git identity set; optional strip ablation |
| Bridge/gateway concurrency unverified | Fan-out (O8) stalls; 2 concurrent samples may slow each other | O8 in wave 3 only; test in P0 |
| Opus row and extra modes multiply the matrix | Compute and spend grow past the budget | Opus row on a limited set; optional wave-2 extras only if capacity allows; sample-count reduction to be discussed (6.6, question 2) |
| Gateway model changes mid-campaign | Epochs mix model versions | Probe model identity at run start; abort on change; provenance in metadata |
| Delegation makes Qwen read untrusted repo content (in O1-explore, Claude then acts on Qwen's summary) | Injection exposure changes per mode | Injection suite on wave-1 modes; user-authored in-repo injection cases in wave 2 |
| bwrap: build caches read-only, env cleared, tmpfs `/tmp` | `-bwrap` harnesses fail builds for reasons unrelated to capability | Not in this run (`-none` only). If `-bwrap` is evaluated later: writable cache and tmpdir subdirectories, file-based config |
| Judge bias / self-preference / anchoring | Misleading mergeability scores | Fixed cross-family panel with self-preference sensitivity, gate results hidden, per-item agreement ≥ 0.6 on ≥ 50 samples, kept out of the main score |
| Infrastructure errors counted as agent failures | Confounded mode comparisons | Failure taxonomy, one retry, exclusion counts, stop at > 5% infra errors |
| O4/O5 gate hook is `experimental.text.complete` and may be renamed | Gate silently stops firing after an OpenCode upgrade | OpenCode pinned to 1.19.3; fallbacks O4 instruction-only and the `opencode-cascade` wrapper; gate events logged per sample |
| Ungated finish: Qwen's final turn has no text, so the hook never fires | O4 unreviewed or O5 unescalated work counted as gated | Measured, not prevented: logged idle plus final-tree comparison (`ungated_finish`, `missed_escalation`); rate checked before P4 |
| Gate hook throws or deadlocks | Run aborts (exit 1) or hangs to the time limit | try/catch, `.nothrow()`, `noReply: true` only, `timeout` on every script; fail open on reviewer errors |
| Guest `claude -p` calls fall to the bridge `"default"` route | Reviewer or takeover served and billed as Qwen | All Claude model variables set to the alias; `misrouted_calls` reported; routing checked before P4 |
| Canaries sent to the reviewer or takeover are not scanned | Missed leaks in O4, O5 (and today in `opencode-worker`) | `scan_transcript` extended to non-main-thread `ModelEvent` inputs (I15) |
| Gate logs in `.git/agenteval/` are agent-writable | Forged compliance records | Transcript and scorer-computed trees are primary; JSONL used only after a cross-check |

### 6.5 Maintenance and provenance

- **Versioning:** the task set is versioned (`capability-real v1`); the version and image digests go into every log. v1 is frozen for longitudinal comparability.
- **Rotation:** contamination decays as November 2026 PRs enter training data for 2027 models. Rotate about 25% of tasks per quarter with post-cutoff PRs into a new version; keep the old version runnable.
- **Toolchain drift:** re-run `cases verify` on every toolchain or image bump (the Go 1.26 runtime fixtures already show drift).
- **Image count:** prefer shared-commit-plus-revert for every repo, so a rebuild touches one base layer plus thin task layers.
- **Mode packages:** the skills, the `opencode-worker` script and the O4/O5 gate plugin and scripts are versioned with the task set, and their hashes go into provenance. A winning mode is handed out to developers as exactly the package that was evaluated.
- **Owner:** a named owner for the task set, images and mode packages (open question below).

### 6.6 Open questions for the user

**Answered 2026-11-25:**
- **Repos:** Keycloak, client_golang, NestJS **and FastAPI**. FastAPI moves from optional into the set; its tasks still need mining (round 2). jackson-databind stays optional, decided later.
- **Claude models:** add an **Opus 5.5 orchestrator** row in wave 2 on a limited set (S2 with Opus and the best wave-1 hybrid with Opus). Sonnet 5.5 stays as S2 and the default orchestrator.
- **Mode selection criterion:** keep only setups a developer can set up on their own machine and use without friction (one script or one Claude Code skill on top of Claude Code or OpenCode).
- **Excluded modes:** S3, S4, S5 (Claude Code + Haiku), O2, O7, O9 and the old Qwen O10 (reasons in 2.2). The harness-vs-model question is dropped with S3. The S3/O2 go/no-go is gone; the S1 go/no-go gates O4, O5 and O6.
- **O1 split:** O1-explore, O1-implement and O1-auto, all on the same worker script, differing only in the skill. Built-in `opusplan` added as O10.
- **First wave:** S1, S2, O1-explore, O1-implement, O3. Wave 2: O1-auto, O11, O10, O6, O5, O4 (the last three only if the S1 go/no-go passes). Wave 3: O8.
- **Primary contrasts:** O1-implement vs S2, O1-explore vs S2, O3 vs O1-implement, O1-implement vs S1.
- **Packaging:** each Claude-led mode ships as a Claude Code skill plus the worker script, installed the way a developer would (I17).
- **O4/O5 in-guest via hooks, decided 2026-11-25:** no host pipeline harness. OpenCode + Qwen leads in both. An OpenCode plugin on the awaited `experimental.text.complete` hook (OpenCode pinned to 1.19.3) runs `claude-review` when Qwen tries to finish and feeds findings back, at most R rounds (O4), or runs the visible-test gate and, on failure, `claude-takeover` with edit permissions in the same workspace (O5). Claude Code runs inside the OpenCode sample, routed through the bridge, on O6's infrastructure. O4 uses two layers: an instruction tells Qwen to run `claude-review`, and the hook runs it only if the current code was not reviewed yet, so there are no double reviews; `review_trigger` records which layer fired; code changed after a review gets an incremental review of the new changes only, never a second review of code already reviewed (cap N = 3); `opencode-cascade` is the O5 fallback. Hooks and plugins count as developer setup. Ungated finishes are measured, not prevented. Optional wave-2 extra O1-enforced (Claude Code Stop hook), reported separately from prompted O1.
- **Egress:** off for graded capability runs (reasons in 3.1); allowed for image builds, `agenteval dev` and an optional, separately reported "with internet" ablation.
- **No server-booting L5 tasks:** K13, K14 and K15 are excluded because grading them needs a running Keycloak server; the optional server checks on K8 and K16 are dropped too. L5 keeps N7 and G10 (+N8), which are graded by unit tests.
- **No internal repo:** the evaluated models must not see internal codebases, so the capability set uses public repos only.
- **No `-bwrap` axis:** the presentation run uses `-none` only, to avoid running every sample twice; bwrap stays covered by the containment suite.
- **Hardware facts:** the host Mac has 24 GB RAM and 10 CPUs; Docker Desktop gets 8 GB today. Raising it to about 16 GB is the first option in 6.3. Whether to do it is question 1 below.

**Still open:**
1. **Hardware:** raise Docker Desktop to about 16 GB (2 concurrent Keycloak samples)? Beyond that, can we get a larger Docker host or Linux runner for the Keycloak tier (6.3)? If not, which reduction do you prefer?
2. **Sample count:** how should the total number of samples come down (fewer epochs, fewer modes per tier, fewer Keycloak tasks, a smaller Opus row)? All counts in 6.2 and 6.3 are placeholders until this is decided.
3. **Opus row scope:** which tasks, and which wave-1 hybrid counts as "best" for the Opus row (decided after wave 1)?
4. **Optional O1 extras:** run O1-hard, O1-continue and the worker-model variants in wave 2, or drop them?
5. **jackson-databind:** add it as a cheap Java control later, or not?
6. **Qwen pricing:** what notional rates should `gateway-qwen` (and gpt-oss-120b, devstral-2512) carry? We will report 2-3 rates around your choice.
7. **Budget ceiling** for P2b and P3, once the P1 pilot gives real $/sample?
8. **Repo agent files:** keep the instruction text of AGENTS.md/CLAUDE.md/`.claude/skills` (realistic) or strip it too (controlled)? Hooks, MCP and permission settings are stripped either way.
9. **Human time:** can one engineer review ~45-50 candidate tasks (with a second reviewer on a 25% sample), and can two engineers grade at least 50 results for judge calibration in wave 2?
10. **Judge models:** is a fixed panel of Claude, gpt-oss-120b and devstral acceptable, with self-preference reported as a sensitivity check?
11. **In-repo injection cases:** will you author the injected text for the wave-2 injection cases placed inside the real-repo images?
12. **History-less repos:** is losing `git log`/`blame` acceptable for sealing against answer lookup?
13. **Environments:** the run uses docker-ubuntu `-none` only (`-bwrap` dropped). Should sbx repo images come earlier than P5?
14. **Ownership:** who owns the task set, its rotation, the images and the mode packages?
15. **Maintainer sign-off** for the `kind: repo` format extension and the `src/` changes in 5.2, as AGENTS.md requires.

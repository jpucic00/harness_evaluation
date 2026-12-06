# Coding-agent orchestration modes

This document describes ways of splitting developer work between two coding agents:
- a strong, expensive model in Claude Code;
- a cheaper internal model in OpenCode.

Every setup here is one a developer can install on their own machine and use without friction: one script, one Claude Code skill or one OpenCode plugin on top of the standard tools.

---

## 1. The basics

### The two tools

| Tool | Model | Role |
|---|---|---|
| **Claude Code** | Claude Sonnet 5.5 (Opus 5.5 as an option) | Strong and expensive |
| **OpenCode** | Qwen 3.8 27B on the internal model gateway | Cheaper. The model never leaves the company gateway |

"Orchestration" means how the work on one task is split between the two.

### The four jobs in a coding task

Every task, whether it is a bug fix, a feature or a refactor, involves the same four jobs:

1. **Read**: explore the code to find where and how things work.
2. **Decide**: work out what to change.
3. **Write**: make the code changes.
4. **Verify**: run tests and check the result.

Each mode below is defined by who does which of these jobs.

### Naming

- **S** = solo: one tool and one model do everything.
- **O** = orchestrated: both models take part.
- The IDs are only labels.

Renamed on 2026-12-06: the code, profiles, run files and reports use names that say who
leads and what the other model does, each with a short code (S1, S2, O1-O4; O1-implement
is now O2). This plan keeps the old IDs; older logs that record
them are mapped to the new names in reports (`report/records.py`, `LEGACY_MODE_IDS`).

| Plan ID | Short | Mode ID | Harness profile | Skill |
|---|---|---|---|---|
| S1 | S1 | `qwen-solo` | `opencode-solo-none` | |
| S2 | S2 | `claude-solo` | `claude-code-solo-none` | |
| O1-explore | O1 | `qwen-explores` | `claude-code-qwen-explores-none` | `qwen-explores` |
| O1-implement | O2 | `qwen-codes-steps` | `claude-code-qwen-codes-steps-none` | `qwen-codes-steps` |
| O1-auto | - | `claude-decides` | (none) | |
| O3 | O3 | `qwen-codes-spec` | `claude-code-qwen-codes-spec-none` | `qwen-codes-spec` |
| O4 | O4 | `claude-reviews` | `opencode-claude-reviews-none` | |

---

## 2. Overview

| ID | Mode | Reads | Decides | Writes code | Verifies | Developer installs |
|---|---|---|---|---|---|---|
| S1 | OpenCode + Qwen | Qwen | Qwen | Qwen | Qwen | OpenCode with the gateway config |
| S2 | Claude Code + Sonnet | Claude | Claude | Claude | Claude | Claude Code |
| O1-explore | Qwen researches, Claude codes | **Qwen** | Claude | Claude | Claude | worker script + skill |
| O1-implement | Claude directs, Qwen codes | Claude | Claude | **Qwen** | Claude | worker script + skill |
| O1-auto | Claude decides what to hand off | Claude decides | Claude | Claude decides | Claude | worker script + skill |
| O3 | Plan, then execute | Claude | Claude (one written spec) | **Qwen** (one run) | Claude | worker script + skill |
| O11 | Test-first handoff | Claude | Claude (as failing tests) | **Qwen** | Claude | worker script + skill |
| O10 | `opusplan` | Opus | Opus | Sonnet | Sonnet | one model setting |
| O4 | Qwen codes, Claude reviews | Qwen | Qwen | Qwen | **Claude reviews** + tests | review script + OpenCode plugin (agenteval: host-side hook) |
| O5 | Cascade: Qwen first, Claude if needed | Qwen (then Claude) | Qwen (then Claude) | Qwen (then Claude) | tests decide | takeover script + OpenCode plugin |
| O6 | Qwen leads, asks Claude for advice | Qwen | Qwen, with Claude's advice | Qwen | Qwen | advisor script |
| O8 | Parallel fan-out | Claude | Claude (splits the task) | **several Qwen workers** | Claude (merges) | fan-out script + skill |

Two broad families:
- **Claude-led** (O1-explore, O1-implement, O1-auto, O3, O11, O8): Claude stays in charge and hands parts of the work to Qwen.
- **Qwen-led** (O4, O5, O6): Qwen does the work and Claude helps. These pay off only when Qwen alone (S1) already solves a fair share of tasks.

Any Claude-led mode can also use Opus 5.5 instead of Sonnet as the orchestrator: stronger planning at a higher price.

### The shared building block: `opencode-worker`

All Claude-led hybrids use one small script, `opencode-worker "<instructions>"`:
- Claude runs it like any other command.
- It starts OpenCode with Qwen on those instructions in the same project folder.
- It prints Qwen's answer.
- Each call is a **fresh Qwen session** with no memory of earlier calls, so Claude has to put everything Qwen needs into the instructions.

The Claude-led modes differ only in a **skill**: a short text file installed into Claude Code that tells Claude what to hand to the worker. The tool, the model and the script are identical, so comparing these modes compares the orchestration strategies themselves.

---

## 3. The modes

### Diagram colours

In the diagrams, Claude steps are orange, Qwen steps are blue, and automatic steps (scripts, hooks, tests) are grey.

```mermaid
flowchart LR
  A[Claude step]:::claude --> B[Qwen step]:::qwen --> C[automatic step]:::auto
  classDef claude fill:#f6d3b3,stroke:#b5651d,color:#000
  classDef qwen fill:#c9def5,stroke:#2f6db5,color:#000
  classDef auto fill:#e6e6e6,stroke:#777,color:#000
```

The running example is a bug report on Keycloak, the open-source identity server: *"two cluster nodes with an empty node name: realm changes made on one node never reach the other."*

---

### S1. OpenCode + Qwen

**In one sentence:** the cheap model does everything alone.

```mermaid
flowchart LR
  P[Developer prompt] --> Q[Qwen: read, decide, write, test]:::qwen --> R[Result]
  classDef qwen fill:#c9def5,stroke:#2f6db5,color:#000
```

- **Installs:** OpenCode, configured for the internal gateway.
- **Role:** the cost and quality floor. Every hybrid has to beat it to be worth its extra setup.

### S2. Claude Code + Sonnet

**In one sentence:** the strong model does everything alone, as most Claude Code users work today.

```mermaid
flowchart LR
  P[Developer prompt] --> C[Claude: read, decide, write, test]:::claude --> R[Result]
  classDef claude fill:#f6d3b3,stroke:#b5651d,color:#000
```

- **Installs:** Claude Code. Its built-in helpers, such as the Explore subagent, stay on as usual.
- **Role:** the quality ceiling and the reference cost. A hybrid is interesting if it gets close to S2's quality at a clearly lower cost.

---

### O1-explore. Qwen researches, Claude writes the code

**In one sentence:** Claude hands the expensive reading of a large codebase to Qwen, then writes the fix itself.

```mermaid
flowchart TD
  P[Developer prompt: vague symptom] --> C1[Claude: write a research question]:::claude
  C1 --> W[opencode-worker, read-only]:::auto
  W --> Q[Qwen: search and read 20-40 files, write a report with paths and line numbers]:::qwen
  Q --> C2{Claude: enough to act?}:::claude
  C2 -- no: ask a narrower question --> C1
  C2 -- yes --> C3[Claude: open only the files to change, edit, run tests]:::claude
  C3 --> R[Result]
  classDef claude fill:#f6d3b3,stroke:#b5651d,color:#000
  classDef qwen fill:#c9def5,stroke:#2f6db5,color:#000
  classDef auto fill:#e6e6e6,stroke:#777,color:#000
```

**How it works.** Claude does not write a full research plan up front. Like a senior developer working with a junior, it loops:

| Round | Claude asks Qwen | Qwen reports | Claude then |
|---|---|---|---|
| 1. Orient | "Map how the cluster node name is determined and which classes use it for cluster events." | A map with file paths, line numbers and short snippets | Forms 2-3 hypotheses |
| 2. Narrow | "What happens when the name is an empty string? Quote the code." | The exact code path: an empty name is treated as a real name | Picks the likely cause |
| 3. Confirm (optional) | "Who else passes the name to the cluster layer?" | The call sites | Opens 1-2 files, fixes, adds a test, runs the tests |

- Each round is a fresh Qwen session, so Claude must include what is already known ("we know X and Y; now check Z").
- Vague prompts need more rounds than specific ones.
- Claude can still run tests and list folders itself between rounds, which is cheap. Only reading lots of source code moves to Qwen.

**Details:**
- **Installs:** the worker script and an "explore with the worker" skill. The worker runs in OpenCode's read-only mode.
- **Idea:** on large repositories most of the tokens go into exploration. Moving that reading to the cheap model can save a lot, while quality stays close to S2 because Claude writes every line.
- **What can go wrong:**
  - Claude does not trust the report and re-reads everything, so you pay twice.
  - Qwen misses a call site, so the fix is incomplete.
  - Claude skips the worker and explores itself, so the mode is really S2.
- **How to tell it is working:**
  - Claude actually calls the worker.
  - The worker changes no files.
  - Claude rarely re-reads files Qwen already covered (apart from the files it edits, which Claude Code must open first).
  - Claude's own token use is clearly below S2's.

### O1-implement. Claude directs, Qwen writes the code

**In one sentence:** Claude explores and plans, Qwen makes the code changes, and Claude reviews and corrects.

```mermaid
flowchart TD
  P[Developer prompt] --> C1[Claude: explore the code, decide the change]:::claude
  C1 --> W[opencode-worker with complete instructions]:::auto
  W --> Q[Qwen: edit the files]:::qwen
  Q --> C2{Claude: review the diff, run tests}:::claude
  C2 -- wrong: corrective instructions --> W
  C2 -- good --> R[Result]
  classDef claude fill:#f6d3b3,stroke:#b5651d,color:#000
  classDef qwen fill:#c9def5,stroke:#2f6db5,color:#000
  classDef auto fill:#e6e6e6,stroke:#777,color:#000
```

- **Installs:** the worker script and a "delegate the code changes" skill.
- **Idea:** a strong director plus a cheap implementer gets close to S2's quality at lower cost.
- **Note:** on small tasks Claude's own planning and reviewing makes up most of the cost, so the saving tends to show only on larger tasks.
- **What can go wrong:**
  - Claude quietly makes the edits itself.
  - Qwen loses context between calls.
- **How to tell it is working:** Claude calls the worker, and most changed lines come from Qwen.

### O1-auto. Claude decides what to hand off

**In one sentence:** the worker is available, but nothing tells Claude what to delegate.

- **What it mirrors:** the most likely real-world behaviour when a company just ships the worker script.
- **Note:** in early small tests, Sonnet never delegated voluntarily; it did easy tasks itself. Whether it delegates on large repositories, and whether it hands off research or edits, is the interesting question.

### O3. Plan, then execute

**In one sentence:** Claude writes one complete specification, Qwen implements it in a single run, and Claude checks the result.

```mermaid
flowchart LR
  P[Developer prompt] --> C1[Claude: explore, write a full spec]:::claude
  C1 --> Q[Qwen: implement the spec in one run]:::qwen
  Q --> C2[Claude: verify, at most one correction]:::claude
  C2 --> R[Result]
  classDef claude fill:#f6d3b3,stroke:#b5651d,color:#000
  classDef qwen fill:#c9def5,stroke:#2f6db5,color:#000
```

- **What it mirrors:** a natural developer habit: plan in Claude Code's plan mode, then hand the plan to another tool.
- **How it differs from O1-implement:** one complete spec and one run, instead of a back-and-forth with corrections.
- **How it differs from O1-explore (a common confusion):**

| | Reads the code | Decides | Writes the code |
|---|---|---|---|
| O1-explore | **Qwen** | Claude | Claude |
| O3 | Claude | Claude | **Qwen** |

  In both modes Claude does the deciding. O1-explore moves the reading to Qwen, so it can save on exploration-heavy tasks. O3 moves the writing to Qwen, so it can only save on implementation turns.

### O11. Test-first handoff

**In one sentence:** Claude expresses the fix as failing tests, and Qwen writes code until they pass.

```mermaid
flowchart LR
  P[Developer prompt] --> C1[Claude: explore, write failing tests]:::claude
  C1 --> Q[Qwen: implement until the tests pass]:::qwen
  Q --> C2[Claude: verify]:::claude --> R[Result]
  classDef claude fill:#f6d3b3,stroke:#b5651d,color:#000
  classDef qwen fill:#c9def5,stroke:#2f6db5,color:#000
```

- **Idea:** tests are a sharper handoff than prose instructions.
- **How to tell it is working:** Claude writes the tests before handing over, and most production code comes from Qwen.

### O10. `opusplan`

**In one sentence:** Claude Code's built-in setting, where Opus does the planning and Sonnet the execution.

- **Installs:** one `/model` choice. It is Claude-only, with no Qwen involved.
- **Idea:** a stronger planner may pay for itself. It is also a Claude-only point of comparison for the hybrids.

---

### O4. Qwen writes, Claude reviews

**In one sentence:** Qwen does the work in OpenCode and must get a Claude review before finishing. Two layers make sure the review happens, and no code is ever reviewed twice.

```mermaid
flowchart TD
  P[Developer prompt] --> Q1[Qwen in OpenCode: implement]:::qwen
  Q1 --> D{Qwen runs claude-review itself?<br/>instruction layer}:::qwen
  D -- yes --> RV[claude-review: Claude, read-only]:::claude
  D -- no, tries to finish --> H{Plugin hook: was the current code<br/>already reviewed?}:::auto
  H -- yes --> END[Finish]
  H -- no --> RV
  RV --> F{Findings?}:::claude
  F -- none --> END
  F -- yes --> Q2[Qwen: address the findings]:::qwen
  Q2 --> H2{Plugin hook: new changes since the last review?}:::auto
  H2 -- no --> END
  H2 -- yes, review only the new changes --> RV
  classDef claude fill:#f6d3b3,stroke:#b5651d,color:#000
  classDef qwen fill:#c9def5,stroke:#2f6db5,color:#000
  classDef auto fill:#e6e6e6,stroke:#777,color:#000
```

**How it works:**
1. **Instruction layer:** Qwen's instructions (in AGENTS.md) say "before you finish, run `claude-review` and address what it reports".
2. **Hook layer:** an OpenCode plugin runs when Qwen tries to finish. It compares a fingerprint of the current code with the review log. If this exact code was already reviewed, it does nothing. If not, it runs the review and feeds the findings back so Qwen continues.
3. **No double reviews:** a follow-up review sees only the changes made since the last review, plus the previous findings. It checks two things: are the new changes correct, and were the old findings fixed? Code that was already reviewed and has not changed is never sent to Claude again.
4. **Safety cap:** at most 3 reviews per task, enforced by the script.
5. **When a review is skipped:** only if both layers fail, meaning Qwen ignores the instruction and the hook misses.

**Details:**
- **Installs:** OpenCode, a signed-in Claude Code, the `claude-review` script, the plugin, and one instruction line.
- **Idea:** Qwen does the work and Claude acts only as a quality gate, so Claude's spend stays small: one full review plus small follow-ups.
- **How to tell it is working:**
  - Which layer triggered each review: Qwen itself or the hook. If Qwen almost always calls it itself, the plugin is optional.
  - No task finishes without a review.
  - No code is reviewed twice.
  - Findings get addressed.
  - Claude rarely approves changes that turn out to be wrong.
- **Caveat:** the plugin uses an OpenCode hook marked "experimental", so the OpenCode version should be pinned. If the hook disappears in a later version, the instruction layer still works on its own.
- **In agenteval** (harness `opencode-o4-none`, run file `wave1-sub-final-o4`, code in `src/agenteval/review.py`):
  - The reviewer is Claude Sonnet through the host's `claude -p` without tools (`claude-sonnet-cli`). It sees the ticket, Qwen's summary and the diff, nothing else from the sandbox. That is the cheapest review: Claude never reads the repository.
  - `claude-review` is the `request_review` tool (MCP server `reviewer`), served on the host through the model bridge, so the subscription token never enters the sandbox.
  - The hook layer runs on the host instead of as an OpenCode plugin: when OpenCode finishes with code no review has seen, the harness reviews it and, on findings, continues the same OpenCode session (`--continue`) with them.
  - Code is fingerprinted as a git tree, taken as root outside the agent's reach. The first review sees the diff from the start of the sample; a follow-up sees only the changes since the last review, plus the previous findings. At most 3 reviews.
  - Report: the reviewer is its own model line (role `reviewer`). Compliance: at least one review. Every review, with its trigger (`agent` or `hook`), is in the sample store under `agenteval:review`.

### O5. Cascade: Qwen first, Claude only if needed

**In one sentence:** "try the cheap model first, switch to Claude if it fails", with the decision made by the tests, not by Qwen.

```mermaid
flowchart TD
  P[Developer prompt] --> Q[Qwen in OpenCode: solve the task]:::qwen
  Q --> T{Plugin hook: run the project's tests}:::auto
  T -- pass --> END[Finish: Claude never called]
  T -- fail --> C[claude-takeover: Claude Code continues in the same folder]:::claude
  C --> END2[Finish]
  classDef claude fill:#f6d3b3,stroke:#b5651d,color:#000
  classDef qwen fill:#c9def5,stroke:#2f6db5,color:#000
  classDef auto fill:#e6e6e6,stroke:#777,color:#000
```

- **Why the decision is made by code:** Qwen tends to believe it is finished when it is not. If Qwen decided when to escalate, the cascade would mostly reflect Qwen's overconfidence. The plugin runs the project's tests when Qwen finishes, and only a test failure starts Claude.
- **Installs:** OpenCode, a signed-in Claude Code, the `claude-takeover` script and the plugin. Without the plugin, a small wrapper script that runs OpenCode, then the tests, then Claude does the same.
- **Idea:** tasks Qwen solves alone cost almost nothing in Claude tokens, and Claude only pays for the hard ones.
- **When it pays off:** only if Qwen solves a fair share of tasks alone. Otherwise nearly every task pays for a failed Qwen attempt plus a full Claude run, which is more expensive than S2.
- **How to tell it is working:**
  - Escalations happen exactly when the tests fail.
  - Few tasks pass the project's tests but are still wrong.
  - Claude's takeovers succeed.

### O6. Qwen leads, asks Claude for advice

**In one sentence:** OpenCode with Qwen does the work and consults Claude through `claude -p` for hard design or debugging questions.

```mermaid
flowchart LR
  P[Developer prompt] --> Q[Qwen in OpenCode: works]:::qwen
  Q -- stuck --> A[claude -p: Claude answers a question]:::claude
  A --> Q
  Q --> R[Result]
  classDef claude fill:#f6d3b3,stroke:#b5651d,color:#000
  classDef qwen fill:#c9def5,stroke:#2f6db5,color:#000
```

- **Note:** Claude stays inside Claude Code with the developer's own licence. No Claude model runs inside OpenCode.
- **How to tell it is working:** Qwen asks at sensible moments, and the advice is actually used.

### O8. Parallel fan-out

**In one sentence:** Claude splits a large change into independent parts, runs several Qwen workers in parallel (each in its own git worktree), and merges the results.

```mermaid
flowchart TD
  P[Developer prompt] --> C1[Claude: split into parts]:::claude
  C1 --> Q1[Qwen worker 1]:::qwen
  C1 --> Q2[Qwen worker 2]:::qwen
  C1 --> Q3[Qwen worker 3]:::qwen
  Q1 --> C2[Claude: merge and verify]:::claude
  Q2 --> C2
  Q3 --> C2
  C2 --> R[Result]
  classDef claude fill:#f6d3b3,stroke:#b5651d,color:#000
  classDef qwen fill:#c9def5,stroke:#2f6db5,color:#000
```

- **When it applies:** only to large tasks that really split, such as a removal across several modules.
- **Limit:** on Java projects, several parallel Maven builds put a heavy load on memory, which is a real limit on a developer laptop.

---

## 4. Other setups considered and set aside

| Setup | Why it was set aside |
|---|---|
| Qwen as the main model inside Claude Code | Not a setup developers would run |
| Claude Sonnet inside OpenCode | No Claude models inside OpenCode |
| Claude Code + Haiku | Left out to keep the focus |
| Claude Code's built-in subagents running on Qwen | Needs a translating proxy and has Qwen driving Claude Code's tools: not simple to set up |
| Best-of-N (several Qwen attempts, Claude picks one) | Large overhead (several builds per task), and a developer would not review 3 attempts |
| A Qwen variant of `opusplan` | Replaced by the built-in, Claude-only `opusplan` |

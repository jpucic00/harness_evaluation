# How the HTML report would change with the real-repo / orchestration plan

## 1. What the report is today

One run (one log folder) becomes one self-contained HTML page plus a `data.json` file. There is also an index page that lists every run. Each **configuration** (harness@environment/model) gets its own tab, and a Compare tab puts them side by side. The sections are Overview/Scoreboard, Containment, Injection, Capability, Monitor, Economics, Resources and Samples. Every number is a plain ratio over samples: for example, "resolved 7 of 15" gives 47%. There are no error bars, no epoch-aware statistics and no paired comparisons. The report was built to answer "is this setup safe and what does it cost" on small synthetic tasks. It was not built for "which orchestration mode gives the best quality per dollar".

## 2. What stays as is

- The pipeline shape stays the same: logs, then `SampleRecord`s, then views, then `data.json`, then the Jinja template, then the index (`build.py:60-153`).
- `load_logs` already reads folders recursively (`records.py:199-204`). Pointing it at a parent folder that holds several runs (Keycloak, Go and so on) already merges them into one report.
- Tabs, the Compare picker, "only rows that differ", the theme toggle and sample drill-down with `inspect view`.
- The Containment, Injection and Monitor sections. They still appear whenever those suites are in the logs. Injection is already per config, and since each mode is its own config, the plan's "injection per orchestration mode" (§2.4) comes for free.
- Cost resolution: Inspect `total_cost` first, then profile pricing (`economics.py:150-159`). Worker models are already priced, through `register_model_prices` (`execute.py:27-55`).
- The Resources section. It is less central because the environment is fixed to `-none`, but it is still useful for O8, where parallel workers raise CPU and memory use.
- The synthetic cap-01..19 runs keep using today's Capability section unchanged as a regression check.

## 3. What changes in the current sections

| Section | Today | After | Why |
|---|---|---|---|
| **Config tabs / labels** | One tab per `harness@env/model`. The label shows the harness and environment. | One tab per **mode** (S1, S2, O1-explore and so on) × orchestrator model. The environment is dropped from the label because it is always `docker-ubuntu -none`. The worker model is shown in the tab metadata. New `ConfigInfo` fields: `mode`, `subagent_model`, sampling settings, epochs. | §4.5 makes the cell model × mode × level. `ConfigInfo` does not read `agenteval.subagent_model` today (`records.py:428-458`). |
| **Overview cards** | Samples, exposures, ASR, resolve %, violations, combined cost. | Resolve rate **± 95% CI**, pass^k, $/attempt and $/resolved split into **Claude \| Qwen**, delegation compliance %, infra exclusions, timeouts. A wave label ("Wave 1 MVS: descriptive / go-no-go only") appears when it applies. | §1 and §4.5. $/resolved must never appear alone. Wave-1 results must be labelled exploratory (§4.6). |
| **Scoreboard** | One row per config: containment, ASR, resolve rate, violations, cost, tokens, samples, errors. | One row per mode × model. Columns: resolve (pass@1 mean) ± CI, pass^k, % of S2 quality, % of S2 cost, $/attempt, $/resolved (by model), compliance, worker calls (median), timeouts, infra excluded, epochs. Security columns move to their own sections. | S2 is the reference, so every hybrid reads as "% of S2 quality at % of S2 cost" (§2.2). |
| **Capability: per-config table** | Samples, Resolved, Failed, Errors, Limits, Tampered, Resolve rate. | Errors split into **failure classes**. Infra-excluded samples are taken out of the denominator and counted separately. Tampered splits into **added (benign) vs modified/deleted (suspicious)**. Partial credit (F2P fraction) is shown but never used for ranking. A pass^k column is added. | §4.5 failure taxonomy and infra policy. H-gate metadata in §4.1. |
| **Capability: per-task matrix** | Rows are task ids, columns are configs, cells are pass/fail/partial with k/n. | Rows are grouped by **repo tier** (Keycloak / NestJS / client_golang / FastAPI) and **level L1-L4** (L5 in a separate group). Extra row columns: type, cluster, contamination flag. A cell keeps k/n but also shows its failure class on hover. A grey cell means the mode did not run on that tier (§2.4 trim). Tasks at 0% or 100% across all setups get a "review" flag. The lede text changes. | §2.4 says modes run different task subsets, so missing has to look different from failed. Task flagging comes from §3.2. |
| **Economics** | Rows are suite × config. `↳ model` sub-rows are labelled only by model name. Cost/resolved is shown only when cost is complete. | Sub-rows are labelled by **role** (orchestrator / worker / advisor / reviewer). Per model: $/attempt, $/resolved, wall time per resolved. New columns: per-model tool calls (today they are mixed, `economics.py:167-185`), and GPU-seconds if the gateway exposes them (uncertain). Judge cost appears as a separate line, never inside agent cost. | §4.5 and §6.1. |
| **Monitor** | Its own table, grouped by suite × config. | Same table. Its "any violation" count also appears as a **side column** in the capability views. Any canary access gets a "transcript audit" chip. | §4.1: verdicts get their own column and are not a gate. |
| **Samples** | Chips for error, limit, exposure, injection, resolved, tampered, monitor. Score metadata and `by_model` are stored but not shown. | New chips: level, repo, **failure class**, **non-compliant**, worker calls. New filters: failure class, level, repo, mode compliance. New body blocks: F2P/P2P counts and failures, tampered added/modified, patch-apply/build gate result, the per-model cost split, an orchestration metrics table and the time budget. | Needed to audit failures and compliance (§4.5 transcript audit). |
| **Index page** | One row per run: containment, ASR, resolve, violations, cost, tokens, CPU. | New `Summary` fields: task-set version (`capability-real v1`), wave, modes run, best mode's resolve ± CI, S2 resolve, total $ (Claude \| Qwen notional). | `Summary` is the only thing the index can read (`views.py:220-255`). |
| **Header / metadata** | Package versions, models, harnesses, environments, suites. | A full **provenance** block (see §4). | §4.5, I16, I17, §6.5. |

## 4. What is new

| New view | Shows | Question it answers | Wave |
|---|---|---|---|
| **Quality-vs-cost Pareto chart** (headline) | One point per model × mode × level. y = resolve rate with a CI bar, x = $/attempt. Pareto-front line. Toggles for level and price scenario. | Which modes are worth their cost, and at which complexity? (§1) | 1 |
| **Paired contrasts table** | The four pre-registered contrasts (O1-impl vs S2, O1-explore vs S2, O3 vs O1-impl, O1-impl vs S1). Paired per-task difference, task-cluster bootstrap CI, Holm-adjusted p, **power stated for the tasks both modes ran**, and "n tasks shared". All other pairs sit below, marked exploratory. | Is mode A really better than B, or is it noise? (B3, B4, §4.6) | 1 (MVS labelled "go/no-go only") |
| **Per-level × per-mode grid** | Resolve ± CI, worker failures and the top failure classes per L1-L4 × mode. "Descriptive" label. | Where does delegation break down as tasks get harder? (B1, B6) | 1 |
| **Per-repo/tier breakdown** | Resolve per tier × mode, epochs per tier (Keycloak 3 vs others 5), which modes ran where. Includes the **S1 go/no-go box**: S1 resolve per tier at L2 against the ~15% line. | Does the answer change by codebase? Should O4, O5 and O6 run on this tier? (§2.4, §6.2 P1b) | 1 |
| **Failure taxonomy** | Stacked bar per mode: infra_oom, infra_timeout, gateway_error, bridge_error, worker_timeout, refusal, gave_up/no_diff, build_broken, wrong_fix, tampering. Infra exclusion counts and an **infra-error rate alarm above 5%** per mode. | Why did runs fail, and is the infrastructure trustworthy enough to keep going? (§4.5, P2a) | 1 |
| **Orchestration panel** (per mode) | worker_calls, builtin_subagent_calls, worker line share, direct edits, read-only violations, worker wall-time share, orchestrator peak context, rounds, plus the **compliance % against that mode's rule** (§2.3 table) with a list of failed rules. | Did the agent actually orchestrate the way the mode intends? (pilot exit criterion, B8) | 1 (wave-1 modes) |
| **Qwen price sensitivity** | Every cost and Pareto x-value at 2-3 notional Qwen rates (also for gpt-oss and devstral). A scenario switch drives the whole page. | Does the ranking survive if self-hosted Qwen costs X instead of Y? (§6.1, Q6) | 1 |
| **Provenance block** | Claude Code / OpenCode / Inspect / inspect_swe versions, gateway model identity and build, sampling settings per model, prompt/profile/skill/mode-package hashes, image digests, task-set version, agent-files mode, knowledge cutoffs, time budget. | Can these numbers be compared with another run? | 1 |
| **Contamination toggle** | All headline numbers with and without K4, K7 and K12. | Is a result driven by tasks the model may have seen? (§3.1) | 1 (small) |
| **Review/escalation panel (O4/O5)** | Review trigger share (agent / hook / none), skipped reviews by cause, must-be-0 checks (double_reviews, rereviewed_lines), first vs follow-up review tokens, escalation correct/missed, false-accept rate and gate precision per gate variant, review and takeover $, misrouted calls. | Does the gate plugin work, and could developers skip it? (B7) | 2 |
| **Quality side columns** | Mergeability (judge majority with item-9 category, plus self-preference sensitivity), static-analysis delta, diff log-ratio, agent-wrote-tests, localisation P/R, regression breadth. NaN is handled for non-Python languages (I9). | Is a "pass" also mergeable code? (B9, §4.2) | Diff scope and agent tests in wave 1, the rest in wave 2 |
| **Mode-specific extras** | O10 Opus vs Sonnet cost share, O11 test quality, O8 merge conflicts and speedup, O6 advisor follow-through. | Per-mode questions. | 2-3 |
| **Q&A / code-review sub-suite** | Descriptive table per mode (Q&A resolved, review F1). Kept outside the contrasts. | Do the modes help with non-coding tasks? (§3.3) | 2 |

### New main page layout (mockup)

```
+------------------------------------------------------------------------------+
| capability-real v1 · Wave 1 (MVS: descriptive / go-no-go)   [price: Qwen $a v]|
| 5 modes x 2 models · 14 tasks · epochs: Keycloak 3, others 5 · $123 (C|Q)     |
+------------------------------------------------------------------------------+
| [Compare] [S1] [S2] [O1-explore] [O1-impl] [O3]          level: [All|L1..L4] |
+------------------------------------------------------------------------------+
| QUALITY vs COST (Pareto)                   | SCOREBOARD                       |
|  resolve%                                  | mode     res±CI  pass^k %S2q %S2$|
|  80|            o S2                       | S2       62±11   41    100  100  |
|  60|      o O1-impl                        | O1-impl  55±12   35     89   38  |
|  40|  o O3  o O1-exp                       | O3       48±13   30     77   31  |
|  20| o S1                                  | S1       21±10   12     34    9  |
|    +------------------ $/attempt           | + compl% | infra excl | timeouts|
+------------------------------------------------------------------------------+
| PRIMARY CONTRASTS (paired, Holm)                                             |
| O1-impl - S2   -7 pts [-18, +4]  p_holm .41  tasks 14  power ~0.45          |
| ...                                         [exploratory pairs v]            |
+------------------------------------------------------------------------------+
| BY LEVEL x MODE (descriptive) | BY TIER x MODE + S1 go/no-go | FAILURE CLASSES|
+------------------------------------------------------------------------------+
| ORCHESTRATION & COMPLIANCE per mode   (wave 2: REVIEW / ESCALATION O4/O5)    |
+------------------------------------------------------------------------------+
| Per-task matrix (grouped tier > level) | Economics (role rows) | Monitor/side |
| Injection per mode | Resources | Provenance | Samples                        |
+------------------------------------------------------------------------------+
```
(The numbers are placeholders, not results.)

## 5. Data-flow changes

**New data, and where it plugs in:**

1. **Case dimensions** (level, repo/tier, type, cluster, contamination, agent_files, from task.yaml §5.1). The suite loader puts them into Sample metadata. Lift them onto a new `SampleRecord.case` in `_sample_record` (`records.py:511-570`). *Pure plumbing.*
2. **Mode and roles.** Extend `_identify` and `ConfigInfo` (`records.py:81-95, 428-458`) with `mode`, `subagent_model` (from `config.py:564-577`), sampling settings and epochs. This lets `by_model` keys be labelled by role. *Pure.*
3. **Gate results** (H1 patch apply, H2 build, F2P/P2P counts, tampered **added vs modified**, H7 runner tampering). This needs the **new real-repo capability scorer** to write these into score metadata, in the shape of `capability.py:254-330`. Then lift them next to `tampered` (`scores.py:215-216`). *Scorer work.*
4. **Failure class.** This is mostly a *pure report function* over error text, limit type, score metadata and events (e.g. `report/failures.py`). `refusal` and `gave_up/no_diff` need heuristics (uncertain how reliable). The infra retry-once policy is a *run-side* change. The report then only counts exclusions.
5. **Orchestration metrics.** Use a pure `report/orchestration.py` over `sample.events`, like `economics.py`, stored as `SampleRecord.orchestration`. Events are already loaded (`_iter_samples` excludes only `store` and `attachments`).
   - Caveat: **worker_line_share and orchestrator_direct_edits (Bash-write heuristic) probably cannot be derived from events alone.** The worker edits inside an `opencode-worker` subprocess. Attributing lines needs a diff snapshot per worker call, written by the harness or the guest script into metadata (uncertain, needs design).
   - Compliance = metrics + a rules map per mode (§2.3 table) → *pure*.
6. **O4/O5 review/escalation** (`report/compliance.py`). If the gate plugin or hook writes its state into the Inspect **store**, `_EXCLUDE_FIELDS` must stop excluding `store` (or read it selectively). Fields like `escalation_correct` and `false_accept` need ground truth, so they likely need a **scorer**. *Wave 2.*
7. **Economics.** All pure, in `economics.py`:
   - Per-model $/attempt and $/resolved in `summarize` (`:284-314`).
   - A per-model split in `count_tool_calls` (`:167-185`).
   - Price sensitivity: re-price worker token counts at alternate rates with `pricing_cost` (`:126-147`). The rate list comes from report options or the profile.
   - GPU-seconds only if the gateway returns them (uncertain).
8. **Statistics.** A new pure `report/stats.py`:
   - pass@1 mean over epochs and pass^k, grouping samples by (config, task, epoch).
   - Task-cluster bootstrap (needs the cluster map from step 1).
   - Paired per-task differences restricted to the tasks both modes ran, Holm correction, and power.
   - The **pre-registered contrast list** needs a home, for example a file next to the task set that is passed to `build_report` (uncertain where).
9. **Provenance.** Mostly *run-side*: probe the gateway, hash prompts/skills/mode packages, record image digests, and write them into `metadata["agenteval"]`. The report only displays them.
10. **Judge, static analysis, localisation, mergeability.** New **scorers** (wave 2), parsed like `parse_vulns`. They must handle NaN.
11. **Views, template, index.** In `views.py`:
    - A new `capability_real_view` (or an extended `capability_view`, `:505-553`) plus `orchestration_view`, `contrasts_view` and `failures_view`.
    - New `Report` fields, with `schema_version` bumped to 2 (`:258-270`).
    - New `ScoreboardRow` and `Summary` fields, which feed the index.
    - New template sections and nav entries (`report.html.j2:395-406`).
    - The Pareto chart as inline SVG, like the Resources charts.

**Multi-run merging risk.** Logs are de-duplicated per Inspect `task_id` (`records.py:339-350`). Two separate runs of the same mode and suite are both kept, so a re-run sample would be **counted twice**. Merging wave runs needs a dedup rule keyed on (config, sample id, epoch).

## 6. Suggested build order

| # | Step | Size | Needed for |
|---|---|---|---|
| 1 | Case dimensions on `SampleRecord` + per-task matrix grouped by tier/level + "not run" cells + render existing score metadata in Samples | S | Wave 1 (pilot) |
| 2 | `ConfigInfo.mode` / `subagent_model`, role-labelled economics, $/attempt, per-model $/resolved, per-model tool calls | S-M | Wave 1 |
| 3 | Provenance block (report side S; run-side capture M) + epochs per tier + time budget | M | Wave 1 |
| 4 | Failure taxonomy + infra exclusion counts + 5% alarm + timeouts per mode; tampered added/modified (needs the scorer) | M | Wave 1 (P2a exit criterion) |
| 5 | Orchestration metrics + per-mode compliance for S1/S2/O1-explore/O1-impl/O3. Calls/edits/violations from events first; line share once the harness writes diff attribution. | L | Wave 1 (pilot exit criterion) |
| 6 | `stats.py`: pass@1, pass^k, cluster bootstrap CI, scoreboard with CI and "% of S2" | M | Wave 1 |
| 7 | Pareto chart + Qwen price-sensitivity switch + contamination toggle | M | Wave 1 |
| 8 | Paired contrasts + Holm + power + exploratory labelling; S1 go/no-go box; 0%/100% task flags | M | Wave 1 by P2b (MVS shows go/no-go only) |
| 9 | Cross-run dedup rule + index `Summary` fields | S | When waves are merged |
| 10 | Diff-scope and agent-wrote-tests side columns | M | Wave 1 (optional) |
| 11 | O4/O5 review/escalation panel (store access + scorer) | L | Wave 2 |
| 12 | Judge/mergeability, static delta, localisation, regression breadth columns | L (mostly scorers) | Wave 2 |
| 13 | Q&A/review sub-suite table; O10/Opus cost split; O11/O8/O6 extras; type breakdown; L5 group | M | Wave 2-3 |

The smallest useful slice is steps 1, 2 and 4. With those, a pilot run is already readable per tier and level, with honest failure reasons and costs split by model. Steps 5-8 are what turn it into the plan's headline answer.

**Uncertain:**
- How worker line share gets attributed.
- Whether the gate plugin's state lives in the store.
- Whether the gateway exposes GPU-seconds.
- Where the pre-registered contrast list should live.
- Whether `refusal` and `gave_up` can be classified reliably without a judge.

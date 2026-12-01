# M8b progress

## Implementation report

## M8b report: orchestration metrics, stats, Pareto and price scenarios, contrasts, dedup

M8b is implemented with its tests and docs, and all four checks pass. Nothing is committed, no branch was switched, `.env` was not read, and `logs/` and `reports/` were only read. Docker was not used and none of M8b needs it.

### Files changed
- `/Users/jpucic/Documents/GitHub/harness_evaluation/src/agenteval/report/orchestration.py` (new): `OrchestrationMetrics`, `orchestration_metrics(events, roles, worker_log, *, patch_lines, total_time)`, `edit_lines`, `COMPLIANCE_RULES`, `compliance(mode, metrics)` (returns verdict, failed rules, unknown rules) and `with_compliance`.
- `/Users/jpucic/Documents/GitHub/harness_evaluation/src/agenteval/report/stats.py`: adds `task_means`, `pass_hat_k`, `mean_pass_hat_k`, `bootstrap_mean_ci`, `cluster_bootstrap_ci` (B=2000, fixed seed), the `Contrast` model, `paired_contrast`, `sign_flip_p` (exact up to 15 clusters, Monte Carlo above), `holm`, `power_15` and `PRIMARY_CONTRASTS`.
- `/Users/jpucic/Documents/GitHub/harness_evaluation/src/agenteval/report/charts.py` (new): `ParetoPoint`, `ParetoChart`, `pareto_front` and `pareto_chart`. It reuses `nice_scale` and `AxisTick` from `resources_view`.
- `/Users/jpucic/Documents/GitHub/harness_evaluation/src/agenteval/report/economics.py`: adds `scenario_cost(econ, prices, orchestrator)`.
- `/Users/jpucic/Documents/GitHub/harness_evaluation/src/agenteval/report/records.py`:
  - `ConfigInfo` gains `price_scenarios`, `subagent_price_scenarios` and `prices(scenario)`.
  - `SampleRecord` gains `orchestration`, `run`, `created` and `completed_at`.
  - `DiscardedAttempt.reason` gains `replaced`.
  - New `_dedupe_samples`. Orchestration metrics are computed for configurations that have a mode.
- `/Users/jpucic/Documents/GitHub/harness_evaluation/src/agenteval/report/views.py`:
  - `RepoStats` gains the CI and pass^k.
  - `ScoreboardRow` gains the CI, pass^k, % of S2 quality and cost, $/attempt per scenario, compliance and the median worker calls.
  - `Summary` gains the best configuration's CI, S2's resolve rate and `go_no_go_only`.
  - New views: `orchestration_view`, `contrasts_view`, `breakdown_view` (level × config and repo × config grids), `s1_gate_view`, `scenario_costs`, `pareto_charts`, plus the contamination filters.
  - `Report` gains defaulted fields: `orchestration`, `contrasts`, `breakdown`, `s1_gate`, `scenarios`, `pareto`, `levels` and `contaminations`. `schema_version` stays 2.
- `/Users/jpucic/Documents/GitHub/harness_evaluation/src/agenteval/report/build.py`: new `pts` and `pval` filters, a "not compliant" badge and a `noncompliant` filter flag.
- `/Users/jpucic/Documents/GitHub/harness_evaluation/src/agenteval/report/templates/report.html.j2`:
  - Nav links and the sections `#contrasts`, `#breakdown` (which includes the S1 go/no-go box and the price-scenario table) and `#orchestration`.
  - In the Overview: level, price-scenario and contamination selectors, the Pareto SVG, and new scoreboard columns.
  - Per sample: an Orchestration block and a "Not compliant" filter.
  - `applyVariants` JS. The new CSS and JS render only when the report has these sections.
- `/Users/jpucic/Documents/GitHub/harness_evaluation/src/agenteval/report/templates/index.html.j2`: the best configuration's CI, S2's pass@1 and an "MVS: go/no-go only" chip.
- `/Users/jpucic/Documents/GitHub/harness_evaluation/src/agenteval/config.py`: `ModelProfile.price_scenarios: dict[str, Pricing] = {}` (used only by the report; refused for `access: subscription`).
- `/Users/jpucic/Documents/GitHub/harness_evaluation/config/schema/model.schema.json`: regenerated. The harness and run schemas came out unchanged against the M7/M1 working tree.
- `/Users/jpucic/Documents/GitHub/harness_evaluation/config/models/_template.yaml`: documents `price_scenarios`.
- Docs:
  - `/Users/jpucic/Documents/GitHub/harness_evaluation/docs/architecture.md`: definitions for the CI, pass^k, % of S2, paired contrasts, quality vs cost, price scenarios, the contamination filter, the S1 gate, worker calls, line share and compliance. Also a paragraph on how runs under one parent are de-duplicated, and the code map.
  - `/Users/jpucic/Documents/GitHub/harness_evaluation/docs/extending.md`: a `price_scenarios` row.
  - `/Users/jpucic/Documents/GitHub/harness_evaluation/README.md`: the list of report sections.

### Tests added
- `/Users/jpucic/Documents/GitHub/harness_evaluation/tests/test_report_orchestration.py` (new, 28 tests):
  - Per-role counts, including the worker alias, scorer roles ignored and built-in subagents.
  - The Bash-write heuristic and `edit_lines`.
  - Worker-log metrics: orphans only after a normal exit, timeouts, refused calls, tree changes and read-only violations, wall share.
  - A table of log statuses and mismatches.
  - Compliance per mode, including unknown and fail-beats-unknown.
- `/Users/jpucic/Documents/GitHub/harness_evaluation/tests/test_report_stats.py`:
  - `pass_hat_k(5,4,3)==0.4`.
  - The bootstrap is deterministic and clusters move together.
  - An all-pass CI is [1, 1].
  - Contrasts use shared tasks only.
  - Holm known values; exact and Monte Carlo sign-flip; power is None when sd = 0.
- `/Users/jpucic/Documents/GitHub/harness_evaluation/tests/test_report_economics.py`: `test_scenario_cost`.
- `/Users/jpucic/Documents/GitHub/harness_evaluation/tests/test_report_build.py`:
  - The `repo_run_dir` fixture now has worker Bash calls and worker edit events, trees in the worker log, one O1 sample that fails compliance and one that is unknown (a Bash write), keycloak tasks marked post-cutoff, and a `qwen-low` worker price scenario.
  - New `test_repo_report_stats_contrasts_and_orchestration`: CI and pass^k, % of S2, scenario $/attempt, primary rows with Holm, the go/no-go flag, missing primaries, the contamination variant, the S1 gate, the breakdown grids, orchestration rows and rules, 12 Pareto charts and their front, HTML strings, `assert_self_contained`.
  - New `test_dedup_across_runs_under_one_parent`: the newer run wins, the older attempt is discarded with reason `replaced`, the warning appears, and a different tree keeps both and raises an error.
  - The index assertion now includes the CI and S2's rate.
- `/Users/jpucic/Documents/GitHub/harness_evaluation/tests/test_models.py`: `price_scenarios` validation, and refusal under subscription.

### Check tails
- `uv run ruff check .`: All checks passed!
- `uv run ruff format --check .`: 192 files already formatted
- `uv run mypy src`: Success: no issues found in 94 source files
- `uv run pytest -q`: 1446 passed, 48 skipped, 18 warnings in 369.97s. Docker-marked tests skip because Docker Desktop is not running, and it was not started.
  - That full run started before three small final edits: template blank-line trimming, `worker_log_calls` counting start records, and the docs.
  - After those edits I reran `tests/test_report_*.py` (124 passed) and the orchestration tests.
- `uv run pyright` on `src/agenteval/report`, `config.py` and the 4 report test files: 0 errors.
  - `tests/test_models.py` still has 4 pyright errors (lines 91, 117, 354, 390). They are in older tests, not my lines.

### Acceptance
1. `uv run pytest -q tests/test_report_*.py`: 124 passed.
2. `uv run agenteval report build logs/20261029T075050Z-smoke-docker`, rendered into the scratchpad and compared with the M8a render at `.../scratchpad/m8a-fix/`:
   - The HTML is byte-identical apart from timestamps.
   - In `data.json`, every view is identical. The only additions are the new defaulted keys: null or empty report fields, the new `SampleRecord` and `ConfigInfo` fields, and new scoreboard and summary keys.
   - There are no repo, contrasts, breakdown or orchestration sections.
3. `20261130T122050Z-smoke-claude-docker` (legacy worker profiles, no mode) gets no Orchestration section.
4. The mode runs `20261130T121856Z` and `131548Z-smoke-claude-modes-docker` get an Orchestration section. Their O1-explore, O1-implement and O3 samples fail compliance (no worker call; the log is `missing`), and S2 has no rule.
5. `20261130T123045Z-smoke-repo-toy`:
   - Sections: capability-real, contrasts (exploratory only, with all four primaries listed as missing), breakdown, failures, orchestration and provenance.
   - O1-explore compliance is "fail" (`worker_calls >= 1` and `direct edits >= 1` failed; the tree rule is unknown). This matches what M9 step 3 expects.
6. A column-count check on every table in the fixture and acceptance renders found no mismatches. I could not do a visual check: the browser pane refused `http://127.0.0.1` and `file://`.

All renders are in `/private/tmp/claude-501/-Users-jpucic-Documents-GitHub-harness-evaluation/d68e9fa4-136e-4841-bfaf-41b8d589cfd0/scratchpad/m8b/`.

### Deviations from the spec, with reasons
1. **Line share comes from the transcript, not from worker trees.** The worker log holds only tree hashes, and the objects stay inside the container, so the report cannot count lines from them.
   - The orchestrator's and the worker's changed lines are counted from their own Edit/Write/MultiEdit/NotebookEdit (and OpenCode `edit`/`write`) tool calls, as a difflib line diff, and divided by the patch's `lines_prod + lines_test` (or by both sides' sum when there is no patch).
   - Bash writes by the orchestrator make its share a lower bound, so the rule gives "unknown" unless the bound is already over 10%.
   - Trees are used for `worker_tree_changes` and for `readonly_violations` (read-only calls that changed the tree).
   - Computing an exact share from trees would need a scorer-side `git diff-tree --numstat` run hardened as root, which is outside M8b. It is noted below for later.
2. **O1-explore rule** is "worker changed no files": no worker call changed the tree, whether or not it used `--read-only`. That follows the plan's definition. `readonly_violations` is reported separately.
3. **The dedup key includes the suite**: `(suite, config, id, epoch)`. Containment and capability sample ids could otherwise collide. `SampleRecord.created` (the log's creation time) was added so the newest log can win.
4. **Log mismatch rule.** A missing log while the worker ran, logged calls on only one side, or more logged calls (start plus refused) than worker Bash calls counts as a mismatch. Exact equality is not required, because Bash calls such as `which opencode-worker` would otherwise count.
5. **`worker_failures`** counts every end record with a non-zero exit, timeouts included. That follows the plan's definition.
6. **Selectors.**
   - The level selector drives only the Pareto chart.
   - The price-scenario selector drives the Pareto chart and the scoreboard's $/attempt; the Breakdown section lists every scenario.
   - The contamination selector ("post-cutoff only") drives the Pareto chart, the contrasts and the breakdown. It is shown only when a run mixes contamination values.
   - The scoreboard, failures and per-task matrix are not filtered. Non-default variants are rendered `hidden`, so the page works without JS.
7. **Scenario costs ignore recorded costs.** `reprice` re-prices every model at the scenario rate, or at its profile price where it has none. The "profile" scenario uses the existing cost (recorded first).
8. **Contrast pairing.** Contrasts pair configurations by mode; with several models per mode, every combination is listed. The exploratory list is every other configuration pair, including ones without a mode.
9. **pass^k uses k = the configuration's fewest configured epochs (2 or more).** Tasks with fewer counted epochs (after infra exclusion) are skipped.
10. **No separate `ProvenanceView` change.** M8a already delivered it. The new CSS and JS are wrapped in conditionals so synthetic HTML stays byte-identical.

### Notes for later milestones
- **M9 / pilot:**
  - Compliance on the toy smoke comes out "fail" with "unknown" tree rules. P0-2/P0-4 will show whether real Claude Code tool names are exactly `Bash`, `Edit`, `Write`, `MultiEdit`, `Task`/`Agent` and whether worker events carry the alias.
  - `Agent`/`Task` calls by built-in subagents running on the orchestrator model are counted as orchestrator edits, because Inspect has no main-thread flag.
- **Exact worker line share (optional, run side):** in the `worker_log` scorer, or in a root step hardened like `freeze_workspace`, run `git diff-tree --numstat` on each call's 40-hex validated before/after trees and add a `lines` field to the metadata. `orchestration.py` would then prefer it over the tool-call estimate.
- **`price_scenarios` notional rates:** add them to `gateway-qwen.yaml` once open point 3 is answered. Scenarios show only when at least one profile defines them.
- **Performance:** the exact sign-flip enumerates 2^clusters per contrast (about 33k at 15 clusters), and the bootstrap runs 2000 draws for each CI cell. Both are fine at MVS size, but watch the build time with many levels and configurations.
- **Still open:**
  - The Go `failed_packages` / goleak decision (M2/M8a).
  - Grading-phase OOMs (`grade_oom_kills`).
  - The bash-heuristic false positive on shell arithmetic such as `$((a > b))`. It is rare and is counted as a write.
- **Memory:** I did not update the session memory files, to avoid concurrent edits.

## Review findings

===== spec =====
## M8b review: 1 high, 3 medium and 4 low findings

Almost everything the spec asks for is present:
- **Files:** `orchestration.py`, `stats.py`, `charts.py`, `scenario_cost`, `price_scenarios` (with the schema regenerated and refused for subscription), `_dedupe_samples` with reason `replaced`, and the new `SampleRecord` fields (`orchestration`, `run`, `created`, `completed_at`).
- **Views:** contrasts with Holm and the MVS label, the breakdown grids, the S1 gate, scenario costs, Pareto, the `Summary` additions, and the `#contrasts`, `#breakdown` and `#orchestration` sections, nav links and selectors.
- **Tests:** every test the spec lists exists.

Checks I re-ran:
- `pytest tests/test_report_*.py tests/test_models.py`: 140 passed, 1 skipped.
- `ruff check`, `ruff format --check` and `mypy src`: clean.
- `pyright` on `src/agenteval/report`, `config.py` and the 4 report test files: 0 errors.
- I re-rendered `logs/20261029T075050Z-smoke-docker` into the scratchpad. Its `index.html` is identical to the M8a render apart from timestamps, so the synthetic report is unchanged.

### Findings

1. **High.** `src/agenteval/report/orchestration.py:130-132`
   - **Problem:** every orchestrator Edit/Write/MultiEdit/NotebookEdit call counts as a direct edit, and its lines count toward the orchestrator's line share, whatever path it writes. The O3 skill (`guest/skills/o3/SKILL.md:13-27`) tells Claude to write its spec to `/tmp/spec.md` and then run `opencode-worker -f /tmp/spec.md`.
   - **Verified** with a script (`/private/tmp/claude-501/-Users-jpucic-Documents-GitHub-harness-evaluation/d68e9fa4-136e-4841-bfaf-41b8d589cfd0/scratchpad/rev_o3.py`): a compliant O3 sample has a 40-line spec Write to `/tmp`, one worker call, and a worker edit that changes 3 lines. It comes out as `orchestrator_line_share = 1.0`, compliance "fail".
   - **Effect:** every O3 sample that writes its spec with the Write tool fails compliance. In O1-explore, a scratch file in `/tmp` also wrongly satisfies "direct edits >= 1".
   - **Fix:** skip edit and write calls whose path (`file_path`, `filePath` or `notebook_path`) is outside the workspace, at least anything under `/tmp`. This matches the `/tmp` exclusion the Bash heuristic already has. Add a regression test with a Write to `/tmp/spec.md`.

2. **Medium.** `src/agenteval/report/records.py` (the `if mode is not None:` block in `_sample_record`) with `views.py:1341` (`orchestration_view`) and `views.py:592-596`
   - **Problem:** orchestration metrics and compliance are computed for every sample of a configuration with a mode, whatever its suite. If a mode configuration also runs injection or containment (the plan expects "injection per mode"), those samples get compliance "fail" ("worker_calls >= 1"). They then enter the Orchestration table and the scoreboard `compliance_rate`.
   - **Fix:** compute `orchestration` only for `suite in CAPABILITY_SUITES` (or only `repo`), or split `orchestration_view` by suite and feed the scoreboard from the capability and repo rows only.

3. **Medium.** `src/agenteval/report/records.py` (`_dedupe_samples`, the `versions` check)
   - **Problem:** duplicates are compared on `(tree, task_set)`. Per §2.2, `task_set` is a hash of the *selected* tasks. Re-running one failed task (`ids: [g01]`) under the same parent therefore always has a different `task_set` than the full run. Both copies are kept, both are counted, and an error is raised. That defeats the main reason for dedup.
   - This follows the spec's wording, so the spec needs the change too.
   - **Fix:** treat a sample as conflicting only when its own `tree` (and optionally `context_hash`) differs. A different `task_set` should give a warning, not prevent dedup. Add a test for re-running a subset.

4. **Medium (deviation that needs sign-off).** `src/agenteval/report/orchestration.py:12-18,145-148`
   - **Problem:** the worker line share comes from the transcript's edit and write tool calls, not from the per-call before/after trees. The plan (`plan:348`) and M7 (which logs trees "so M8b can diff the trees later") intended trees.
   - **Effect:** worker writes made through its bash tool are missed. Whole-file Writes count every line, not the diff, so a Write that rewrites an existing file inflates that side's share.
   - The implementer's reason holds: only tree hashes reach the log, and the git objects stay in the container.
   - **Fix:** record the user's decision. Either accept the estimate, or add the proposed run-side `git diff-tree --numstat` step (root-hardened, in `worker_log` or a root step like `freeze_workspace`) and make `orchestration.py` prefer it. As a cheap improvement now, count a Write to an existing path as a diff against its last known content, or exclude it.

5. **Low.** `src/agenteval/report/orchestration.py:47-51,136-142`
   - **Problem:** the Bash-write heuristic has common false positives:
     - `->`, `=>` and `>` comparisons inside quoted text or awk (verified: `go test ./... | grep -v '=> ok'` counts as a write);
     - `\bpatch\b` matches `.patch` and `format-patch`;
     - `| tee /tmp/x` is not excluded.
   - **Effect:** each false positive makes the O1-implement and O3 line-share rule "unknown" instead of "pass", and can satisfy the O1-explore "direct edits >= 1" rule.
   - **Separately:** `worker_calls` counts any Bash command that contains `opencode-worker` (for example `which opencode-worker` or `opencode-worker --help`). This can satisfy "worker_calls >= 1" or break the O3 "<= 2" rule.
   - **Fix:**
     - Require the redirect to come right after a token boundary, outside quotes, or strip quoted strings first.
     - Drop `patch` unless it is the first word of a command.
     - Exclude `tee` to `/tmp`.
     - Count only calls whose command invokes `opencode-worker` as a command (start of a line or after `;`, `&&`, `|`), not ones with `--help`. When the worker log status is `ok`, use `min(transcript, log starts)` for the rule.

6. **Low.** `src/agenteval/report/records.py` (`price_scenarios` read through `_identify` from the log metadata) and `records.py:325`
   - **Problem:** scenario rates are read only from the profile copy recorded in each log at run time. Rates added after a run (the spec says to add them "only after open point 3") never reach existing logs.
   - **Also:** when one configuration spans several logs, the first log's `ConfigInfo` wins, so a newer run's scenarios can be ignored.
   - **Fix:** fall back to the current `config/models/<name>.yaml` `price_scenarios` when the log has none, and merge scenarios across logs of one config. Otherwise, document that scenarios must be set before the run.

7. **Low.** `src/agenteval/report/views.py:1551-1557` with `economics.py:226-238`
   - **Problem:** the "profile" scenario uses the recorded cost first, but named scenarios re-price every model, including Claude, at profile prices and ignore recorded costs.
   - **Effect:** switching scenarios also changes the Claude part whenever recorded and list costs differ, so the toggle does not isolate the Qwen rate. A model with a recorded cost but no profile price gives `None` for the whole configuration in every named scenario.
   - **Fix:** in `scenario_cost`, re-price only models that have an entry for that scenario. Keep `cost_by_model`'s recorded-first value for the others.

8. **Nit.**
   - `src/agenteval/report/stats.py:17,19`: the spec says `stats.py` is stdlib only, but it imports `pydantic` (`Contrast`) and `records.SampleRecord`. Harmless, but it does not match the spec. Either move `task_outcomes` and `Contrast` out, or note the deviation.
   - `src/agenteval/report/views.py:1496`: the breakdown grid shows `worker_timeout` failure-class counts. report-changes.md asks for "worker failures" per level × mode. Consider using `OrchestrationMetrics.worker_failures`.
   - report-changes.md also lists a "worker calls" sample chip, which is missing. It is not in the spec's M8b list.

===== correctness =====
## M8b review: 10 problems found, no blockers

**Checks I ran myself:**
- `uv run ruff check .`: All checks passed.
- `uv run ruff format --check .`: 192 files already formatted.
- `uv run mypy src`: no issues in 94 source files.
- `uv run pytest -q`: 1446 passed, 48 skipped (Docker is not running; I did not start it).
- Targeted report and model tests: 101 passed, 1 skipped.
- `uv run pyright` on `src/agenteval/report`, `config.py` and the 4 report test files: 0 errors.
- The toy repo report (`logs/20261130T123045Z-smoke-repo-toy`) builds into the scratchpad. Its O1-explore row matches what the implementer reported.

**Not found:** no new grader-isolation, privilege, path-traversal or secrets problems. Autoescaping stays on, and the new filters and SVG text are escaped.

I confirmed items 1, 2, 3, 4 and 5 with scratch probes.

### Findings

1. **MEDIUM. `src/agenteval/report/orchestration.py:129-131`. A worker call is any orchestrator Bash command that contains the text `opencode-worker`.**
   - So `which opencode-worker`, `opencode-worker --help`, `ls -l $(which opencode-worker)` and `cat` of the script all count as calls.
   - Probe 1: O1-implement with only `which opencode-worker` plus a `cp` that writes the fix comes out `compliance == "pass"`, with no failed and no unknown rules. `log_mismatch` is True, but compliance never reads it.
   - Probe 2: O3 with one real call plus two `--help` or `which` probes has `worker_calls = 3`. It fails `worker_calls <= 2`, and there is no mismatch.
   - `rounds` is inflated the same way.
   - **Fix:**
     - Count a call only when `opencode-worker` sits in command position, e.g. `(?:^|[;&|(]\s*|\bexec\s+|\btimeout\s+\S+\s+)opencode-worker\b(?!\s+--help)`, and never after `which`, `type`, `command -v`, `ls` or `cat`.
     - When the log status is `ok`, use the logged start plus refused count, which reflects real invocations.
     - Make `worker_calls >= 1` and `worker_calls <= 2` give unknown when `log_mismatch` is True.
     - Add tests for these cases.

2. **MEDIUM. `src/agenteval/report/orchestration.py:46-50` (`_BASH_WRITE`) together with `_line_share_ok` (`:244-250`). The Bash-write check misses common shell writes, and a miss turns into a confident "pass".**
   - Not detected (probed):
     - `cp a.go b.go`, `mv`, `rm x.go`
     - `python3 - <<EOF open(...,'w')`
     - `cmd 1>out.txt` (the lookbehind skips every digit-prefixed redirect)
     - `git checkout -- x`
     - `sed -e 's/a/b/' -i f` and `sed --in-place`
   - Each of these leaves `orchestrator_bash_writes = 0`, so the line-share rule returns True rather than unknown.
   - Detected wrongly (probed): `grep 'a->b'`, `git log --patch`, `python3 -c 'print(1 > 0)'`, and `... | tee /tmp/out`. These turn O1-implement into unknown and wrongly satisfy O1-explore's `direct edits >= 1`.
   - **Fix:**
     - Add `\b(cp|mv|rm|install|dd|truncate|touch|ln)\b`, `git (checkout|restore|reset|stash|mv|rm)`, and interpreter heredocs or `-c`/`-e` with write calls.
     - Allow a `1>` redirect.
     - Do not treat `->`/`=>` or `>` inside quotes as a redirect, and exclude `tee /tmp/...`.
     - Add a test table for these commands.
     - A more robust option: give unknown whenever the orchestrator ran a Bash command that is not clearly read-only.

3. **MEDIUM. `src/agenteval/report/economics.py:226-238` and `src/agenteval/report/views.py:1551-1557`. Price scenarios re-price every model and ignore recorded cost, even models that have no rate in the scenario.**
   - A configuration priced only by recorded cost (no profile `pricing`) gets `scenario_cost` None under every non-profile scenario. Probe: recorded $0.50 with an empty price map returns `None`.
   - Its point then drops out of the Pareto chart, and its scoreboard $/attempt shows "—" when the selector is switched.
   - Configurations with no scenario rates show different numbers under "profile" and under any other scenario.
   - **Fix:** in `scenario_cost`, re-price only the models that have a rate in this scenario, and use `resolve_cost(usage, profile price)` (recorded cost first) for the rest. That needs the scenario-only price map passed alongside the profile prices.

4. **LOW-MEDIUM. `src/agenteval/report/orchestration.py:221-227`. Log statuses `unparseable` and `not_regular_file` never set `log_mismatch`, even when the transcript shows worker calls (probed: `worker_calls = 1`, mismatch False).**
   - `not_regular_file` means the agent replaced the log, for example with a symlink, so it is the strongest tamper signal and is currently silent.
   - **Fix:** for any status other than `ok` or `truncated`, set `log_mismatch = m.worker_calls > 0`. Flag `not_regular_file` in the template, e.g. as a hot chip.

5. **LOW. `src/agenteval/report/orchestration.py:155-157`. OpenCode `multiedit` items use `oldString`/`newString`, but `edit_lines` reads only `old_string`/`new_string` inside `edits`.**
   - Probe: a worker multiedit counts 0 lines.
   - This undercounts `worker_lines`, and with no patch it inflates the orchestrator's share (the denominator is the sum of both).
   - **Fix:** use `_text(e, "old_string") or _text(e, "oldString")` (and the same for the new string) inside the `edits` loop, and add a test.

6. **LOW. `src/agenteval/report/records.py:600-601`. Price scenarios are read from each log's `metadata.agenteval.model`, i.e. the profile as it was at run time.**
   - Rates added to `gateway-qwen.yaml` after open point 3, which is the implementer's own plan, never reach reports of existing logs.
   - That contradicts the "Report only … runs ignore it" wording at `config.py:108` and in `docs/extending.md`.
   - **Fix:** at report time, overlay `price_scenarios` from the current `config/models/<name>.yaml` when the file exists. Or document that only logs from runs started after the change carry the scenarios.

7. **LOW. `src/agenteval/config.py:107`. A scenario named `profile` collides with `PROFILE_SCENARIO` (`views.py:70`).**
   - `scenario_costs` then lists "profile" twice, and the user's notional rate is silently replaced by recorded costs.
   - **Fix:** in the `ModelProfile` validator, reject the reserved names `profile` and `all`, and add a test.

8. **LOW. `src/agenteval/report/stats.py:197-216` (`power_15`). Power uses the task count and the spread across tasks, ignoring clusters.**
   - The CI and p-value resample clusters, so power is overstated when tasks share a cluster. Probe: 40 tasks in 15 clusters reports power 0.92.
   - **Fix:** in `paired_contrast`, pass per-cluster mean differences, so that n is the number of clusters.

9. **LOW. `src/agenteval/report/views.py:1597`. Pareto point labels use `mode or label`.**
   - With several models per mode, which `contrasts_view` already supports, points get identical labels.
   - **Fix:** use the mode label only when it is unique among the plotted configurations, else `config.label`.

10. **LOW (test gap). `tests/test_report_orchestration.py`.** Nothing covers non-invoking mentions of `opencode-worker`, the Bash-write false negatives and positives above, OpenCode camelCase multiedit, the `unparseable`/`not_regular_file` mismatch, or scenario costing of a configuration priced only by recorded cost. The fixes for items 1-5 can't be guarded until these tests exist.

**Pre-existing:** `tests/test_models.py` has 4 pyright errors at lines 91, 117, 354 and 390. They are in older tests, not M8b lines.

The toy render is in `/private/tmp/claude-501/-Users-jpucic-Documents-GitHub-harness-evaluation/d68e9fa4-136e-4841-bfaf-41b8d589cfd0/scratchpad/review-toy/`.

## Fix report

M8b review fixes are applied and every check passes. Docker was not used, since M8b needs none. Nothing was committed, no branch was switched and nothing under logs/ was modified.

## Fixes applied

**`src/agenteval/report/orchestration.py`**
- **Spec #1, high (O3 spec written to `/tmp`):** edit and write calls whose path (`file_path`, `filePath`, `notebook_path` or `path`) starts with `/tmp/`, `/var/tmp/`, `/private/tmp/` or `/dev/` are now skipped for both roles (`SCRATCH_PREFIXES`). They no longer count as direct edits or toward line share. A compliant O3 sample now passes. Regression test: `test_scratch_writes_are_not_edits`.
- **Correctness #1 / spec #5 (worker call counting):** the new `bash_effects(command)` counts `opencode-worker` only when it is the command being run.
  - It works on the command after removing heredoc bodies and quoted strings, split on `; & | ( ) { }`, backticks and newlines.
  - It looks past prefixes such as `sudo`, `timeout N`, `env X=1`, shell keywords and variable assignments.
  - `--help`, `-h` and `--version` do not count. Neither do `which`, `type`, `ls $(which …)` or `cat` of the script.
  - Several invocations in one command each count.
  - When the worker log status is `ok`, `worker_calls` is capped at the logged invocations (starts plus refused). The mismatch check still uses the transcript count, and `rounds` is computed after the cap.
  - The `worker_calls >= 1` and `<= 2` rules now give `unknown` when `log_mismatch` is set.
- **Correctness #2 / spec #5 (shell writes):** detection is now rule-based instead of the old single regex:
  - **Redirects:** checked on text with quotes and heredoc bodies removed; `1>`, `&>` and `hi>file` count. `->`, `=>`, `2>&1` and targets in `/dev` or `/tmp` do not.
  - **File commands:** `cp`, `mv`, `rm`, `install`, `ln`, `touch`, `truncate`, `dd`, `tee`, `patch` and `unlink` count unless every target is scratch. For `cp`, `install` and `ln` only the destination matters, and `patch` with no file argument counts.
  - **In-place edits:** `sed`/`perl` with `-i`, `-i.bak`, `-ni`, `-pi` or `--in-place` count. `perl -Mstrict` does not.
  - **Git:** `apply`, `am`, `checkout`, `restore`, `reset`, `stash`, `mv`, `rm`, `switch`, `merge`, `rebase`, `cherry-pick`, `revert` and `pull` count, including after `-C dir`. `stash list` and `stash show` do not.
  - **Formatters:** `gofmt` or `goimports` with `-w` count.
  - **Interpreters:** python, node, ruby or perl scripts count when they contain a write call (`open(…,'w')`, `write_text`, `writeFile`, `os.remove`, `shutil.*`).
- **Correctness #4:** any log status other than `ok` or `truncated` (missing, unparseable, not_regular_file, anything else) now sets `log_mismatch = worker_calls > 0`. The template shows `not_regular_file` as a fail chip in both the Orchestration table and the sample body.
- **Correctness #5:** multiedit items now accept OpenCode's camelCase `oldString`/`newString`.
- **Spec #4, partial (cheap improvement):** `edit_lines(call, files)` tracks each path's last content seen in the transcript, across both roles.
  - A Write to a file seen before counts only its diff.
  - An Edit whose old text is found in the tracked content updates it; if not found, tracking of that file stops.
  - Lines are still estimated from the transcript; the decision on tree diffs is open (see notes).
- **Tests added** in `tests/test_report_orchestration.py`:
  - a table of 25 shell writes and 19 reads;
  - 12 worker-invocation cases;
  - the camelCase multiedit and rewrite-diff cases;
  - the unparseable and not_regular_file mismatch;
  - the cap from logged invocations and unknown rules on a mismatch.

**`src/agenteval/report/records.py`**
- **Spec #2 (injection samples in mode configs):** orchestration metrics are computed only for capability and repo samples. Injection and containment samples of a mode configuration no longer reach the Orchestration table or the scoreboard compliance rate. Test: `test_orchestration_only_for_capability_suites`.
- **Spec #3 (dedup of a subset re-run):** only a different `tree` keeps both copies and raises an error. A different `task_set` or `context_hash` still dedups, and the warning notes "(n from a run with a different task selection or build context)". The dedup bullet in `docs/plans/wave1-implementation-spec.md` is updated to match. Test: `test_dedup_of_a_subset_rerun`.
- **Spec #6 / correctness #6, part (merge across logs):** price scenarios are merged across all logs of a configuration, and a newer log's rate wins.

**Scenario costs:** `report/economics.py` `scenario_cost`, `ConfigInfo.scenario_rates` in `report/records.py`, and `_scenario_cost` in `report/views.py`
- **Spec #7 / correctness #3:** only models with a rate in the scenario are re-priced; the others keep `cost_by_model` (recorded cost first, else profile price).
  - A sample no rate applies to keeps `cost_usd`, so a configuration priced only by recorded cost no longer gives `None`.
  - `ConfigInfo.prices()` now returns profile prices only.
  - Template notes updated.
- **Tests:** `test_scenario_cost` extended; a build-test assertion checks that S2 under "qwen-low" equals its "profile" cost.

**Config (`config.py`, schema regenerated):**
- **Correctness #7:** a field validator rejects the scenario name `profile`; test in `test_models.py`. `all` is not rejected because nothing in the scenario selection collides with it.
- **Correctness #6, doc option:** the `price_scenarios` docstring and the `docs/extending.md` row now say the rates are read from the logs, so they must be set before the run, and that `profile` is reserved.

**`src/agenteval/report/stats.py`**
- **Correctness #8:** `paired_contrast` computes power from per-cluster mean differences, so n is the number of clusters. Test: `test_contrast_power_counts_clusters_not_tasks`.
- **Spec #8 nit:** the module docstring now notes the deviation: everything is stdlib except `task_outcomes` and `Contrast`. Nothing was moved.

**`src/agenteval/report/views.py` and the template**
- **Correctness #9:** a Pareto point is labelled with its mode only when that mode is unique among the plotted configurations; otherwise it uses the configuration label.
- **Spec #8 nit:** the breakdown grid shows `worker_failures` (failed worker calls, timeouts included) instead of `worker_timeout` failure-class counts.

## Findings skipped
- **Spec #6 / correctness #6, overlay part:** I did not overlay `price_scenarios` from the current `config/models/*.yaml` at report time.
  - The report command has no config dir, so this would mean threading one into `report build`, `build_report` and `load_logs`.
  - It would also make a report depend on the current config rather than the logs.
  - I documented the limitation instead.
- **Spec #8, worker-calls sample chip:** not added. It is not in the spec's M8b list, and the sample head has no compliance or failure-class chips yet either.
- **Spec #4, run-side tree diff:** not done. It needs a user decision (see notes).
- **"More robust" option in correctness #2** (unknown for any Bash command that is not clearly read-only): not done. Nearly every O1-implement sample runs `go test`, so most would become unknown.

## Final check tails
- `uv run ruff check .`: All checks passed!
- `uv run ruff format --check .`: 192 files already formatted
- `uv run mypy src`: Success: no issues found in 94 source files
- `uv run pytest -q`: 1510 passed, 48 skipped, 18 warnings in 346.60s. The skips are Docker-only tests; Docker Desktop is not running and was not started.
- `uv run pytest -q tests/test_report_*.py` (M8b acceptance): 188 passed
- `uv run pyright` on `src/agenteval/report`, `src/agenteval/config.py` and the four report test files: 0 errors. `tests/test_models.py` still has the 4 errors at lines 91, 117, 354 and 398 that were there before; none are in lines I added.
- **Acceptance render:** `agenteval report build logs/20261029T075050Z-smoke-docker` into `/private/tmp/claude-501/-Users-jpucic-Documents-GitHub-harness-evaluation/d68e9fa4-136e-4841-bfaf-41b8d589cfd0/scratchpad/m8b-fix/`.
  - With timestamps normalised, it matches the M8a render except for one "← All reports" link, which appears because I passed `--report-dir` this time.
  - The toy repo and claude-modes reports also render there. Their O-mode rows fail on `worker_calls >= 1` because the mock makes no worker calls, which is expected.

## Final `git status --short`
- **Modified (M):** AGENTS.md, README.md, cases/README.md, cases/capability/README.md, config/harnesses/_template.yaml, config/models/_template.yaml, config/runs/_template.yaml, config/schema/{harness,model,run}.schema.json, docs/{architecture,dev-features,extending,security-tests}.md, pyproject.toml, src/agenteval/{cases,cli,config,constants}.py, src/agenteval/dev/{commands,task}.py, src/agenteval/environments/{__init__,base,docker}.py, src/agenteval/environments/sbx/provider.py, src/agenteval/environments/tart/provider.py, src/agenteval/guest/scripts/monitor.py, src/agenteval/guest/templates/opencode-worker.sh, src/agenteval/harnesses/{__init__,claude_code,opencode,sandbox_exec}.py, src/agenteval/report/{build,economics,records,scores,views}.py, src/agenteval/report/templates/{index,report}.html.j2, src/agenteval/run/{execute,plan}.py, src/agenteval/scorers/{__init__,monitor,vulnscan}.py, src/agenteval/suites/{__init__,capability,setup}.py, tests/data/harness_profiles.json, tests/test_{cli,config,containment_scripts,containment_suite,environments,harness_claude_code,harness_opencode,models,report_build,report_economics,suites}.py
- **Untracked (??):** cases/capability/_template_repo/, cases/capability/toy-01/, cases/monitor/build_tool_config.yaml, cases/repos/, config/harnesses/claude-code-{o1-explore,o1-implement,o3,s2,worker}-none.yaml, config/harnesses/opencode-s1-none.yaml, config/runs/smoke-claude-modes-docker.yaml, docs/.DS_Store, docs/plans/, src/agenteval/admission.py, src/agenteval/guest/scripts/leak_scan.py, src/agenteval/guest/skills/, src/agenteval/report/{charts,failures,orchestration,stats}.py, src/agenteval/scorers/{freeze,repo_grade,test_reports,worker_log}.py, src/agenteval/suites/repo.py, tests/conftest.py, tests/data/repo-image/, tests/data/test_reports/, tests/test_{admission,cases_repo,repo_grade,repo_suite,report_failures,report_orchestration,report_stats,test_reports,wheel,worker_log_scorer}.py

## Notes for later milestones
- **Decision needed (spec #4):** should worker and orchestrator line share come from the transcript estimate, or from a run-side numstat? The second option means a root-hardened `git diff-tree --numstat <before> <after>` per worker call (in `worker_log` or a root step like `freeze_workspace`), which `orchestration.py` would then prefer. Today only tree hashes reach the log, and shell writes are invisible to the estimate.
- **Price scenarios** come only from each log's recorded profile. Rates added after open point 3 reach only runs started afterwards, unless the report later takes a config-dir overlay (needs the user's decision).
- **Worker call semantics:** refused calls count toward O3's `<= 2` rule. A usage-error call (exit 2, not logged) is dropped by the cap when the log is `ok`.
- **M9 smoke:** O-mode cells with the mock will show compliance "fail" (`worker_calls >= 1`) plus unknown rules, as the M9 acceptance expects.
- **Still open:** the worker-calls and non-compliant sample chips from report-changes.md are not implemented.


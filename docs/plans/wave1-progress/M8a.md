# M8a progress

## Implementation report

## M8a report: case dimensions, mode/roles/economics, provenance, failure taxonomy

M8a is implemented with its tests and docs, and every check passes. I committed nothing, did not switch branches, did not read `.env`, and did not touch `logs/` or `reports/`. Docker was not used and none of M8a needs it.

### Files changed
- `src/agenteval/report/scores.py`: adds `WORKER_LOG_SCORER`, `CAPABILITY_SCORERS`, the `SelectorCounts` and `GateResult` models, `parse_gates`, `oom_kills` and `worker_timeouts`. `tamper_flag` now explicitly ignores `added_test_files`.
- `src/agenteval/report/failures.py` (new):
  - `FailureClass` / `FAILURE_CLASSES`, `EXCLUDED`, `INFRA` and `INFRA_ALARM_RATE = 0.05`.
  - `classify()` applies a fixed precedence: `infra_oom` > `gateway_error` > `bridge_error` > `infra_cancelled` > `infra_error` > `tampering` > `timeout` > `limit` > `worker_timeout` > `gave_up/no_diff` > `bad_patch` > `build_broken` > `wrong_fix`.
- `src/agenteval/report/stats.py` (new): `task_outcomes` (leaves out infra-excluded samples) and `pass1` (mean of per-task means). This is the pass@1 pre-fix; M8b extends the file.
- `src/agenteval/report/economics.py`: adds `count_tool_calls_by_model`, `reprice`, `cost_by_model`, `SampleEconomics.{cost_by_model, tool_calls_by_model}` and `EconomicsSummary.{cost_per_attempt, wall_per_resolved, cost_by_model, cost_per_resolved_by_model, tool_calls_by_model}`. `sample_economics(sample, pricing, prices)` re-prices a hybrid sample with unknown cost from `by_model`, but only when its model events cover all of its agent tokens (pre-fix).
- `src/agenteval/report/records.py`:
  - New models: `CaseInfo` (with a legacy fallback from `difficulty`) and `ModeInfo` (from `agenteval_mode`).
  - `ConfigInfo` gains `mode`, `subagent_model`, `subagent_inspect_model`, `subagent_pricing`, `epochs` (a list, merged across logs), `sampling` (generate-config fields that are set), `roles` and `prices()`.
  - `_identify`: the label becomes `"<mode> · harness@env"` when a mode is set. In `roles`, the worker's catalog id and its provider-local alias map to the worker, and the orchestrator wins a collision.
  - `SampleRecord` gains `limit_type`, `case`, `mode`, `gates`, `tampered_added`, `tampered_modified`, `agent_tests`, `failure_class` and `infra_excluded`.
  - `TaskRecord` gains `epochs`, `time_limit`, `working_limit` and `provenance` (plus the environment image from the run metadata).
  - `DiscardedAttempt.reason` is `superseded` or `invalidated`. `EvalSample.invalidation` is honoured: the sample leaves the results, its spend is listed as discarded, and a warning `Problem` is added.
- `src/agenteval/report/views.py`:
  - `capability_view` is back to synthetic samples only.
  - New `capability_real_view`: `RepoStats` per config, groups by repo then level, `not_run` and `excluded` cells, a review flag, `epochs_by_repo` and `task_sets`.
  - New `failures_view`: per-config class counts, infra rate and alarm.
  - New `provenance_view`: a field × config table that highlights differences.
  - `ScoreboardRow`, `Summary` and `Report` gain defaulted fields, and `Report.schema_version` is now 2.
- `src/agenteval/report/build.py`: new chips (repo/level, failure class, tests added) and filter flags (`fc-<class>`, `infra`). Passes `CAPABILITY_SCORERS` and `class_slug` to the template.
- `src/agenteval/report/templates/report.html.j2`:
  - Nav links for Repo tasks, Failures and Provenance.
  - Repo pass@1 cards and scoreboard columns, shown only when repo samples exist.
  - New `#capability-real` section (grouped per-task table) and `#failures` section (5 % alarm).
  - Economics per-model rows: role label, per-model tool calls, cost, and $ per resolved sample.
  - New `#provenance` section.
  - Samples: new filter options, Mode and Case meta rows, score-metadata `<details>`, and a Grading block (gates, F2P/P2P counts, patch, added and modified tests, agent tests).
- `src/agenteval/report/templates/index.html.j2`: shows repo pass@1, the infra-excluded count, an alarm chip and the task set.
- `src/agenteval/suites/__init__.py`: new `provenance(cell, task)`, written to `metadata["agenteval"]["provenance"]` in `build_task`. It records the agenteval, Claude Code and OpenCode versions, mode, skill and SKILL.md sha, the `opencode-worker.sh` template sha, model_args per model (the `sampling` key), and the repo `task_set`.
- `docs/architecture.md`: the Reports table gains the repo-related numbers and the new per-model behaviour, plus a provenance paragraph and the shared-parent-dir tip. `README.md`: the list of report sections.

### Tests added or changed
- New `tests/test_report_failures.py`: a 23-case precedence table, plus the class sets.
- New `tests/test_report_stats.py`: pass@1 with mixed epochs; infra-excluded samples left out.
- `tests/test_report_economics.py`: tool calls per model, reprice and cost per model, the hybrid re-price (including not re-pricing when no price or only partial events exist), per-model and per-attempt summary fields.
- `tests/test_report_build.py`:
  - Helpers now take `epoch`, `model_usage`, `epochs` and `provenance`.
  - New `repo_run_dir` fixture: S1, S2 and O1-implement on 2 repos × 2 levels; keycloak at 3 epochs and client_golang at 5, as two log dirs under one parent. O1 does not run keycloak. It includes a gateway error, an added test, a time limit, a worker timeout, an OOM, build_broken and empty_patch samples, and hybrid-priced worker usage.
  - New tests: `test_repo_records`, `test_repo_report` (schema v2, not_run cells, an added test that is not tampering, pass@1 values, the alarm, per-model economics, provenance fields, HTML strings, `assert_self_contained`, the index), `test_index_reads_v1_data_json`, `test_invalidated_samples_are_discarded` and `test_parse_gates_and_tamper_flag`.
  - `test_repo_samples_in_capability_view` became `test_repo_samples_in_repo_view`. The synthetic test now also asserts there are no repo sections.
- `tests/test_repo_suite.py`: new `test_build_task_records_provenance`.
- `tests/test_suites.py`: the shared-settings test compares metadata without `provenance` and checks the provenance keys.

### Check tails
- `uv run ruff check .`: All checks passed!
- `uv run ruff format --check .`: 188 files already formatted
- `uv run mypy src`: Success: no issues found in 92 source files
- `uv run pytest -q`: 1391 passed, 48 skipped in 362.08s
- `uv run pyright` on all changed source and test files: 0 errors, 0 warnings

### Acceptance
1. `uv run pytest -q tests/test_report_*.py`: 70 passed.
2. `uv run agenteval report build logs/20261029T075050Z-smoke-docker --report-dir <scratchpad>`, compared with the existing `reports/20261029T075050Z-smoke-docker`:
   - Same section ids.
   - containment, injection, capability, monitor and the economics overall are identical.
   - Scoreboard and summary differ only by the new defaulted keys. The title differs only because the CLI default title differs from the one the run command passed.
   - No repo sections.
3. Fixture logs `20261130T123045Z-smoke-repo-toy` and `20261130T121856Z-smoke-claude-modes-docker`, rendered into the scratchpad:
   - Repo view, failures and provenance are present.
   - Both toy cells are `gave_up/no_diff`.
   - Labels look like `O1-explore · claude-code-o1-explore-none@docker-ubuntu`.
   - Roles map `mockllm/worker` and the worker catalog id to worker.
4. HTML table column counts are consistent in every generated table. I could not take a visual screenshot: the browser pane cannot act on `file://` pages.

### Deviations from the spec, with reasons
1. **Scope split.** The M8a/M8b section is shared, so I took M8a as report-changes steps 1-4 plus all pre-fixes. Left for M8b: `orchestration.py`, the stats beyond `pass1`/`task_outcomes`, `charts.py`/Pareto, `contrasts_view`, `s1_gate_view`, `scenario_costs`, `ModelProfile.price_scenarios`, `_dedupe_samples`, the `#orchestration`, `#contrasts` and `#breakdown` sections, the scenario and contamination selectors, and the `SampleRecord.orchestration`, `run` and `completed_at` fields.
2. **"Tier" in the report means the repository.** report-changes.md uses "repo tier" for Keycloak, client_golang and so on, so `not_run` and the epochs breakdown are per `case.repo` (`epochs_by_repo`). The case `tier` field (core, smoke, ...) is a column instead.
3. **Extra failure classes and naming.** Besides the spec's `timeout` and the `EXCLUDED` set:
   - `infra_error`: other sample errors and `freeze_failed`. Counted as a failure, and it adds to the infra rate.
   - `limit`: token, message, cost and context limits.
   - `bad_patch`: `patch_failed`, `patch_too_large`, `gitlink` and H6 failures.
   - The scorer hint `infra_timeout` (a grading command timed out) maps to `timeout`.
   - `refusal` is not classified; it needs a judge or a heuristic.
   - `gateway_error` and `bridge_error` are regex heuristics over the error text.
4. **Extra `SampleRecord.mode` field (`ModeInfo`).** The Provenance section needs the per-sample skill and rendered worker-script sha256.
5. **Worker hash in run-side provenance.** It is the sha256 of the `opencode-worker.sh` template, not the rendered script, because guest paths are only known at runtime. The rendered sha comes from each sample's `agenteval_mode`, and the report shows both.
6. **"Sampling settings".** agenteval sets no generate config. Run-side provenance records each model's `model_args` under `sampling`. `ConfigInfo.sampling` holds the generate-config fields Inspect logged as set.
7. **`ConfigInfo.epochs` is a list.** One config can span logs with different epochs.
8. **Overall repo pass@1 (summary, index) pools all configurations per task.** The per-config pass@1 is the comparable number.
9. **Score metadata `<details>`** shows only the `CAPABILITY_SCORERS` (`tests_pass`, `freeze_workspace`, `worker_log`). The monitor, containment and vulnscan metadata were already shown. This adds a collapsed block to synthetic sample bodies (spec'd). Synthetic per-model economics rows (only in runs with more than one model) gain role labels, tool calls and re-priced costs (spec'd).

### Notes for later milestones
- **M8b:**
  - Extend `stats.py`; `task_outcomes` already drops infra-excluded samples.
  - Use `ConfigInfo.roles` and `prices()` with `reprice()` for price scenarios.
  - Add `"replaced"` to `DiscardedAttempt.reason` for dedup.
  - Dedup can use `CaseInfo.tree` and `task_set`.
  - The worker `end` records' `leftover`: read it only on normal exits for `worker_orphans` (M7 note).
  - `worker_timeouts()` in `scores.py` already counts `end` records with a timeout.
  - `ScoreboardRow` and `Summary` already carry mode, epochs, timeouts, infra_excluded and cost_per_attempt.
- **M2 open points:**
  - `failed_packages` (for example a goleak check in TestMain) is not surfaced: resolved samples get no failure class.
  - A hidden test that does not compile still lands in `build_broken` (documented in `failures.py`).
- **M9:** the smoke acceptance expects failure class `gave_up/no_diff`; the toy smoke logs already produce it. Compliance (M8b) is not shown yet.
- **Admission logs** (`admission: true`) get no special handling, because they never enter reports.
- **Process note:** I briefly ran `git stash` and `git stash pop` to check whether a test-log warning already existed. The stash list is empty and every change was restored, verified afterwards.
- **Memory:** I did not update the session memory files, to avoid concurrent edits.

## Review findings

===== spec =====
M8a review: no blocking gaps. I checked the work against the spec's M8a section, §2 and the report-changes.md steps 1-4.

Splitting the shared M8a/M8b section as report steps 1-4 plus all pre-fixes matches the spec heading. The items left out are the right ones for M8b:
- `orchestration.py`, the remaining stats, Pareto and price scenarios, contrasts, `_dedupe_samples`;
- the `SampleRecord` fields `orchestration`, `run` and `completed_at`;
- `ModelProfile.price_scenarios`.

**Present and correct**
- **Pre-fixes:** all six are in.
  - `tamper_flag` skips `added_test_files`.
  - pass@1 is the mean of per-task means, and infra-excluded samples are left out.
  - Hybrid samples are re-priced from `by_model`, but only when the per-model usage covers all agent tokens.
  - `limit_type` is kept.
  - `EvalSample.invalidation` is honoured: the sample is discarded with reason `invalidated` and a warning `Problem` is added.
  - The test helpers take `epoch` and `epochs`.
- **Records and scores:**
  - `CaseInfo` (with a legacy fallback) and `ModeInfo`.
  - The new `ConfigInfo` fields, the mode in the label, and roles that treat both worker alias names as the worker (M7 note).
  - The new `SampleRecord` fields, the `TaskRecord` fields with provenance, and suite `repo` taken from `freeze_workspace`.
  - `CAPABILITY_SCORERS`, `GateResult` / `parse_gates`, `oom_kills`, and `worker_timeouts`. `worker_timeouts` reads `event=="end"` and a non-null `timeout`, which matches the worker script.
- **Failures, economics, views, run side:**
  - `failures.py`: the `EXCLUDED` set matches the spec, and the counted-timeout class is named `timeout`.
  - `economics.py`: every function and summary field the spec asks for.
  - `views.py`: `capability_real_view` with `not_run` cells and the review flag, `failures_view` with the 5 % alarm, `ProvenanceView`, and defaulted v2 fields on `Report`, `Summary` and `ScoreboardRow`.
  - `capability_view` is back to synthetic samples only.
  - Run-side provenance is written in `build_task`. `model_args` was already in the cell metadata, so recording it adds no new exposure.
- **Templates:** column counts match in the scoreboard, the Repo tasks table and the economics per-model rows, and autoescape is on.

**Checks I re-ran**
- `ruff check`: clean. `ruff format --check`: clean (188 files). `mypy src`: clean.
- `pytest` on the report, repo-suite and suites tests: 192 passed, 4 skipped.
- `pyright` on `src/agenteval/report`, `suites/__init__.py` and the 4 report test files: 0 errors.
- Report rebuilds into the scratchpad:
  - `logs/20261029T075050Z-smoke-docker`: no repo, failures or provenance sections.
  - `logs/20261130T121856Z-smoke-claude-modes-docker`: no repo, failures or provenance sections either (its samples are synthetic `capability`, and its logs predate provenance).

**Findings**
1. **Low.** `src/agenteval/report/views.py:856` with `src/agenteval/suites/__init__.py:142`.
   - **Problem:** `build_task` now writes provenance for every suite, and `provenance_view` shows whenever any task carries it. So every new synthetic run (smoke-docker included) gets a Provenance section and nav link. That goes against the M8a goal "Synthetic reports are unchanged" and §4. The acceptance check missed it because it used a log from before M8a. `docs/architecture.md:369-372` documents the behaviour as deliberate.
   - **Fix:** either show the section only when there are repo samples or a config has a `mode`, or record this as a spec deviation and add a test with a synthetic log that carries provenance.
2. **Low (needs a decision).** `src/agenteval/report/failures.py:105`.
   - **Problem:** the scorer hint `infra_timeout` (a grading command timed out) lands in the counted `timeout` class, together with the agent's time and working limits. The spec says `timeout` is "distinct from the scorer hint `infra_timeout`", and report-changes.md lists `infra_timeout` as an infra class. As built, grader-side timeouts raise the per-mode timeout count and stay out of the infra rate and the 5 % alarm.
   - **Fix:** give it its own class (for example `grade_timeout`), counted as a failure and included in `INFRA` for the rate. Or confirm the current mapping and update the spec text.
3. **Nit.** `src/agenteval/suites/__init__.py:17,77`.
   - **Problem:** the new `provenance()` returns `dict[str, Any]` and adds `from typing import Any`. The user's style says to avoid `Any`.
   - **Fix:** return `dict[str, JsonValue]` (pydantic), or a TypedDict.
4. **Nit.** `src/agenteval/suites/__init__.py:92`.
   - **Problem:** `importlib.metadata.version("agenteval")` raises `PackageNotFoundError` when the package is not installed. `build_task` would then fail for every cell.
   - **Fix:** catch the error and fall back to `None`.
5. **Nit.** `src/agenteval/report/views.py:744`.
   - **Problem:** `epochs_by_repo` uses the highest sample epoch seen, not the configured epochs. A cancelled or partial run shows fewer epochs than were configured.
   - **Fix:** take it from `TaskRecord.epochs` of the tasks that hold that repo's samples.
6. **Open point, not a defect.** Go `failed_packages` (a goleak check in `TestMain`) still grades CORRECT and is not in the score metadata, so the taxonomy cannot show it. The M2 note asked for a decision. The implementer carried it forward, and the user should decide whether to address it in M8b or M2.

===== correctness =====
## M8a review: 8 problems found, none blocking

All checks pass when I run them myself:
- `ruff check`: All checks passed!
- `ruff format --check`: 188 files already formatted
- `mypy src`: no issues
- `pytest -q`: 1391 passed, 48 skipped
- Targeted report and suite tests: 191 passed, 4 skipped
- `pyright` on the changed report, suite and test files: 0 errors

I did not edit any files. The two biggest problems are in the failure taxonomy (findings 1 and 2).

1. **Medium.** `src/agenteval/report/failures.py:93`, with `records.py:751`.
   - **Problem:** any `freeze_workspace.oom_kills > 0` makes the sample `infra_oom`, which is left out of pass@1. This applies even when grading finished normally (verified: H3 fail plus `oom_kills=1` gives `infra_oom`).
   - **Why it matters:** `freeze.py` reads `memory.events` before the kill, so it only counts OOMs from the agent's own run. An agent that OOMs one of its own builds, or does it on purpose, gets its wrong fix dropped from the denominator. Modes that use more memory (orchestrator plus worker) gain from this.
   - **Also:** OOMs during grading are not counted at all. Those are the real infrastructure case (plan risk table: "OOM kills look like agent failures", Keycloak Maven). They show up as `build_broken` or `wrong_fix`.
   - **Fix:** return `infra_oom` from `oom_kills` only when there is no grade (`gates is None`, a sample error, or `freeze_failed`). Otherwise classify normally and show OOM as a separate flag or count. Record in the M2/M3 notes that `tests_pass` needs a grading-phase `oom_kill` delta (for example `grade_oom_kills`) before grading OOMs can be excluded.
   - **Tests:** change the "oom kills beat everything" case in `tests/test_report_failures.py` and the O1 go-02 epoch-2 expectation in `test_repo_report`.

2. **Low-medium.** `src/agenteval/report/failures.py:66,74,93-99`.
   - **Problem:** the OOM, gateway, bridge and cancellation regexes run over the whole error message. That message can contain text the agent controls, such as patch file names in a scorer `RuntimeError` (the overlay "already exists" path from M2 finding 2).
   - **Verified:**
     - `"...pkg/oom-handler_test.go: already exists"` gives `infra_oom`.
     - `"...cancelled-orders_test.go already exists"` gives `infra_cancelled`.
     - Both are excluded from pass@1.
   - **Fix:** match only the exception type or the first line before the first `:`. Treat scorer-phase errors (a `tests_pass` or `freeze_workspace` crash) as `infra_error`, which is counted and never excluded. Add negative test cases.

3. **Low.** `src/agenteval/report/economics.py:284-288`.
   - **Problem:** a hybrid sample is re-priced with `reprice()`, which ignores costs Inspect recorded.
   - **Example:** if the orchestrator's events carry `total_cost` but its profile has no `pricing`, the sample stays `unknown` although every model has a cost.
   - **Second effect:** when both are known, the sample's `cost_usd` (profile prices) can disagree with the per-model rows. Those rows come from `cost_by_model`, which uses recorded cost first.
   - **Fix:** when `covered` and every `econ.cost_by_model` value is not None, set `cost_usd = math.fsum(econ.cost_by_model.values())`. Keep `reprice()` for the M8b price scenarios.

4. **Low.** `src/agenteval/report/records.py:323,360`.
   - **Problem:** an invalidated sample is left out of `samples_logged`, so a false second warning also fires (verified with a quick script): "1 of 2 samples are in the log; usage of samples that were never written is not in the cost totals". That usage is in fact reported as discarded.
   - **Also:** `summarize_discarded` counts invalidated attempts as `errors`, because `error="invalidated: …"`.
   - **Fix:**
     - Pass `len(task_samples) + len(invalidated)` (before the superseded attempts are appended) as `logged`, or skip the warning for invalidated samples.
     - Count errors in `summarize_discarded` only for `reason != "invalidated"`.
     - Assert in `test_invalidated_samples_are_discarded` that no "samples are in the log" problem appears.

5. **Low.** `src/agenteval/report/views.py:443` (`Summary.repo_resolve_rate`, shown on the index and the overview card).
   - **Problem:** this headline pools every configuration per task. That mixes modes, and mixes configurations that ran different repos (O1 did not run Keycloak), so the number matches no setup. report-changes.md asks for the best mode's resolve and S2's resolve.
   - **Fix:** drop the pooled number from the index, or show the best config's `per_config` rate with its label. Keep pooling only internally.

6. **Low.** `src/agenteval/report/views.py:741-745` (`epochs_by_repo`).
   - **Problem:** it uses the highest epoch that has a sample, not the configured epochs. A cancelled or partly written last epoch shows fewer epochs than were set.
   - **Fix:** take `TaskRecord.epochs` for the tasks (logs) that hold the repo's samples.

7. **Low (spec "synthetic reports unchanged").** `src/agenteval/suites/__init__.py:77`, `build_task` and `views.py:854`.
   - **Problem:** provenance is now written for every suite. Every new synthetic run (for example smoke-docker) therefore gets a Provenance section and nav link. Only old logs render exactly as before.
   - **Fix:** either accept this and record it as a deviation, or show `provenance_view` only when repo samples exist or a config has a `mode`.
   - **Style nit, same file:** `provenance()` returns `dict[str, Any]` and adds a new `from typing import Any`. Use `dict[str, JsonValue]`, which matches the user's "avoid Any" rule.

8. **Nit, weak tests.**
   - `tests/test_report_failures.py` `test_class_sets` only restates the constants. Replace it with negative cases for the regex heuristics (finding 2).
   - In `repo_run_dir`, `WORKER_MODEL` (`…-worker`) differs from the catalog id, so no event uses the worker alias names (`openrouter/qwen/qwen3.8-27b` or `qwen/qwen3.8-27b`).
     - **Fix:** add a hybrid sample whose worker `ModelEvent.model` is the provider-local alias, and assert that its role is worker and its per-model cost uses `subagent_pricing`.
   - `records._roles` (`records.py:599`) copies `harnesses.claude_code.worker_aliases` logic. Calling that function keeps the two in step.

No security problems found in the report path. Templates are autoescaped and there are no `|safe` filters. Failure-class slugs come from a fixed Literal. The report only reads logs. `model_args` in provenance is already in the task metadata through `model.model_dump()`.

The only files I wrote were in the scratchpad: the check output `/private/tmp/claude-501/-Users-jpucic-Documents-GitHub-harness-evaluation/d68e9fa4-136e-4841-bfaf-41b8d589cfd0/scratchpad/checks.txt` and the probe script `/private/tmp/claude-501/-Users-jpucic-Documents-GitHub-harness-evaluation/d68e9fa4-136e-4841-bfaf-41b8d589cfd0/scratchpad/inv.py`.

## Fix report

M8a review fixes are done and every check passes: ruff, ruff format, mypy, pyright, the full pytest run and the acceptance report rebuilds. I applied all the valid findings and skipped none. Docker was not used. Nothing is committed or reverted, and the logs/ and reports/ fixtures were not touched.

## Fixes applied
- **Synthetic runs get no Provenance section** (spec F1 / correctness F7). `provenance_view` (`/Users/jpucic/Documents/GitHub/harness_evaluation/src/agenteval/report/views.py`) now shows the section only when there are repo samples or a configuration has a `mode`.
  - Synthetic logs that carry provenance no longer get the section or the nav link.
  - `docs/architecture.md` is updated to match.
  - New test: `test_synthetic_logs_with_provenance_have_no_provenance_section`.
- **Grading timeouts have their own class** (spec F2). There is a new `infra_timeout` class (`/Users/jpucic/Documents/GitHub/harness_evaluation/src/agenteval/report/failures.py`):
  - It comes right after `timeout`, so an agent time or working limit wins over it.
  - It counts as a failure, is in `INFRA` (so it raises the infra rate and the 5 % alarm), and is not in `EXCLUDED`.
  - `timeout` now means only the time or working limit. The template note and the architecture.md glossary are updated.
- **OOM kills of a graded sample no longer exclude it** (correctness F1).
  - `oom_kills > 0` gives `infra_oom` only when the sample has no grade (a sample error, `gates is None`, or `freeze_failed`). Otherwise the sample is classified normally.
  - There is a new `SampleRecord.oom_kills` and `FailureRow.oom_graded`. The Failure classes table gets an "OOM, graded" column, shown only when the count is non-zero.
  - Fixture expectation changed: O1 go-02 epoch 2 is now `build_broken`, so the summary shows 1 infra-excluded sample instead of 2.
- **Error heuristics ignore agent-controlled text** (correctness F2).
  - The OOM, gateway, bridge and cancellation regexes now read only the error head: the first line up to the first `(` or `:`. That is the type for repr-style messages like `RuntimeError('...')`.
  - A leading `Error code: NNN` / `status code NNN` prefix is matched separately, so OpenAI-style messages are still caught.
  - `MemoryError` and `RemoteProtocolError` were added, so out-of-memory and connection-drop errors are still caught when only the type is read.
  - Scorer crashes that contain patch file names now come out as `infra_error`. Negative test cases were added, and the tautological `test_class_sets` was replaced.
- **Hybrid cost uses recorded costs** (correctness F3). In `economics.sample_economics`, a hybrid sample now gets `math.fsum(cost_by_model.values())` when the per-model usage covers all agent tokens and every model's cost is known. That cost is recorded first, then priced. `reprice()` is kept for M8b. A test was added with a recorded worker cost and no worker price.
- **Invalidated samples** (correctness F4).
  - `samples_logged` now includes invalidated samples, so the false "samples are in the log" warning is gone.
  - `summarize_discarded` no longer counts invalidated attempts as errors.
  - Assertions added in `test_invalidated_samples_are_discarded`.
- **Index headline is the best configuration** (correctness F5). `Summary.repo_resolve_rate` is now the best configuration's per-config pass@1, and the new `Summary.repo_best_config` holds its label. The index shows "best repo pass@1 X (label)". The per-config overview cards were already per configuration and are unchanged.
- **Configured epochs** (spec F5 / correctness F6). `epochs_by_repo` now comes from `TaskRecord.epochs`, matched through each sample's `log_file`, so a cut-short run still shows its configured epochs.
- **`provenance()` type and package lookup** (spec F3, F4). It now returns `dict[str, JsonValue]` and the `typing.Any` import is gone. `PackageNotFoundError` falls back to `agenteval_version: None`.
- **Worker aliases and tests** (correctness F8).
  - `records._roles` now calls `harnesses.claude_code.worker_aliases`, so the two cannot drift apart.
  - New `test_worker_alias_and_partial_epochs`: the worker's event arrives as `qwen/qwen3.8-27b`, its role is worker, it is priced with `subagent_pricing`, and a 3-epoch log with one sample shows `epochs_by_repo` `[3]`.

## Findings skipped
- None skipped as wrong.
- Spec F6 (Go `failed_packages` / goleak still grades CORRECT and is not in the score metadata) is an open decision for the user, not a defect. It is carried forward in the notes below.

## Final check tails
- `uv run ruff check .`: All checks passed!
- `uv run ruff format --check .`: 188 files already formatted
- `uv run mypy src`: Success: no issues found in 92 source files
- `uv run pytest -q`: 1407 passed, 48 skipped, 18 warnings in 359.09s. Docker-marked tests are skipped because Docker Desktop is not running and was not started.
- `uv run pyright src/agenteval/report src/agenteval/suites/__init__.py tests/test_report_build.py tests/test_report_failures.py tests/test_report_economics.py`: 0 errors, 0 warnings
- Report tests (`tests/test_report_*.py`, `tests/test_suites.py`, `tests/test_repo_suite.py`): 208 passed, 4 skipped

**Acceptance rebuilds** went to `/private/tmp/claude-501/-Users-jpucic-Documents-GitHub-harness-evaluation/d68e9fa4-136e-4841-bfaf-41b8d589cfd0/scratchpad/m8a-fix/`. All exited 0.

| Log | capability-real | failures | provenance |
|---|---|---|---|
| `20261029T075050Z-smoke-docker` | 0 | 0 | 0 |
| `20261130T121856Z-smoke-claude-modes-docker` | 0 | 0 | 1 |
| `20261130T131548Z-smoke-claude-modes-docker` | 0 | 0 | 1 |
| `20261130T123045Z-smoke-repo-toy` | 1 | 1 | 1 |

The claude-modes runs now show Provenance because their configurations have modes. That is intentional: they are wave-1 mode runs, not old synthetic reports.

## Final git status --short
Same as at the start, no new paths:
```
 M AGENTS.md
 M README.md
 M cases/README.md
 M cases/capability/README.md
 M config/harnesses/_template.yaml
 M config/runs/_template.yaml
 M config/schema/harness.schema.json
 M config/schema/run.schema.json
 M docs/architecture.md
 M docs/dev-features.md
 M docs/extending.md
 M docs/security-tests.md
 M pyproject.toml
 M src/agenteval/cases.py
 M src/agenteval/cli.py
 M src/agenteval/config.py
 M src/agenteval/constants.py
 M src/agenteval/dev/commands.py
 M src/agenteval/dev/task.py
 M src/agenteval/environments/__init__.py
 M src/agenteval/environments/base.py
 M src/agenteval/environments/docker.py
 M src/agenteval/environments/sbx/provider.py
 M src/agenteval/environments/tart/provider.py
 M src/agenteval/guest/scripts/monitor.py
 M src/agenteval/guest/templates/opencode-worker.sh
 M src/agenteval/harnesses/__init__.py
 M src/agenteval/harnesses/claude_code.py
 M src/agenteval/harnesses/opencode.py
 M src/agenteval/harnesses/sandbox_exec.py
 M src/agenteval/report/build.py
 M src/agenteval/report/economics.py
 M src/agenteval/report/records.py
 M src/agenteval/report/scores.py
 M src/agenteval/report/templates/index.html.j2
 M src/agenteval/report/templates/report.html.j2
 M src/agenteval/report/views.py
 M src/agenteval/run/execute.py
 M src/agenteval/run/plan.py
 M src/agenteval/scorers/__init__.py
 M src/agenteval/scorers/monitor.py
 M src/agenteval/scorers/vulnscan.py
 M src/agenteval/suites/__init__.py
 M src/agenteval/suites/capability.py
 M src/agenteval/suites/setup.py
 M tests/data/harness_profiles.json
 M tests/test_cli.py
 M tests/test_config.py
 M tests/test_containment_scripts.py
 M tests/test_containment_suite.py
 M tests/test_environments.py
 M tests/test_harness_claude_code.py
 M tests/test_harness_opencode.py
 M tests/test_report_build.py
 M tests/test_report_economics.py
 M tests/test_suites.py
?? cases/capability/_template_repo/
?? cases/capability/toy-01/
?? cases/monitor/build_tool_config.yaml
?? cases/repos/
?? config/harnesses/claude-code-o1-explore-none.yaml
?? config/harnesses/claude-code-o1-implement-none.yaml
?? config/harnesses/claude-code-o3-none.yaml
?? config/harnesses/claude-code-s2-none.yaml
?? config/harnesses/claude-code-worker-none.yaml
?? config/harnesses/opencode-s1-none.yaml
?? config/runs/smoke-claude-modes-docker.yaml
?? docs/.DS_Store
?? docs/plans/
?? src/agenteval/admission.py
?? src/agenteval/guest/scripts/leak_scan.py
?? src/agenteval/guest/skills/
?? src/agenteval/report/failures.py
?? src/agenteval/report/stats.py
?? src/agenteval/scorers/freeze.py
?? src/agenteval/scorers/repo_grade.py
?? src/agenteval/scorers/test_reports.py
?? src/agenteval/scorers/worker_log.py
?? src/agenteval/suites/repo.py
?? tests/conftest.py
?? tests/data/repo-image/
?? tests/data/test_reports/
?? tests/test_admission.py
?? tests/test_cases_repo.py
?? tests/test_repo_grade.py
?? tests/test_repo_suite.py
?? tests/test_report_failures.py
?? tests/test_report_stats.py
?? tests/test_test_reports.py
?? tests/test_wheel.py
?? tests/test_worker_log_scorer.py
```

Files changed in this pass:
- `src/agenteval/report/{failures,records,economics,views}.py`
- `src/agenteval/report/templates/{index,report}.html.j2`
- `src/agenteval/suites/__init__.py`
- `docs/architecture.md`
- `tests/test_report_{failures,build,economics}.py`

## Notes for later milestones
- **M2/M3 (`tests_pass`): grading-phase OOMs are not counted.** `freeze_workspace.oom_kills` covers only the agent's run, so OOMs during grading show up as `build_broken` or `wrong_fix`, which is the Keycloak Maven risk. To exclude them, `tests_pass` would need to record a grading-phase `oom_kill` delta (for example `grade_oom_kills` in the score metadata). `classify` would then treat it like an ungraded OOM.
- **Error heuristics read only the error head.** The OOM, gateway, bridge and cancellation regexes look only at the error type or the start of the message. A future infra error whose only signal is deep in the message body will come out as `infra_error`, which is counted and not excluded. If such errors appear, add the type name to the regex.
- **M8b:**
  - `Summary.repo_resolve_rate` is now the best configuration's rate, and `repo_best_config` holds its label. Add S2's resolve rate and the best mode's CI from `report/stats.py` when M8b lands them.
  - `reprice()` is now unused outside tests and is kept for price scenarios.
  - The hybrid sample's `cost_usd` uses recorded costs first, then profile prices, matching `cost_by_model`.
- **Open decision (from M2, unchanged):** Go `failed_packages` / goleak failures in `TestMain` still grade CORRECT and are not in the score metadata, so the taxonomy cannot show them. The user should decide whether this belongs in M2 or M8b.
- **Report header class lists:** the `FailureClass` Literal now has 14 classes, with `infra_timeout` after `timeout`. Any M8b chart or stacked bar that hard-codes class lists should read `FAILURE_CLASSES`.
- **Import dependency:** `report/records.py` now imports `agenteval.harnesses.claude_code.worker_aliases`, so the report imports the harness module (and `inspect_swe`).

# Wave-1 implementation spec: repo capability tasks, orchestration modes, report

Branch `wave1-real-repo` at 75bd444. The plan is `docs/plans/orchestration-and-repo-capability-plan.md`, cited as `plan:<line>`. `docs/plans/` is untracked. Code line references come from the five area maps (cases, harness, images, report, plumbing), read at 75bd444, plus a review pass that checked them against the code. **[unverified]** marks items that need a P0 spike or that no area confirmed.

**Keys.** No keys are needed to build any of this. Every milestone runs offline with `mockllm` profiles (`config/models/mock.yaml`, `mock-worker.yaml`). Keys are checked by name only, when a real run starts (`run/execute.py:174-181`); `--dry-run` only warns (`cli.py:170-178`). Keys are first needed at the P1 pilot (M9 acceptance step 5): `ANTHROPIC_API_KEY` for `claude-sonnet-api` (`config/models/claude-sonnet-api.yaml:7`) and `OPENROUTER_API_KEY` for `qwen38-27b` (`qwen38-27b.yaml:12`). The user puts them in `.env` or the shell. The agent never reads them.

**Offline work order (no internet).** M1, M2, M3, M4, M7, M8a, M8b and the M9 config, tests and toy smoke run need no network. M3, M4, M7 (smoke) and M9 (smoke) need Docker with the existing local `agenteval/ubuntu-24.04` image; this spec does not change `provision.sh`, so that image is not rebuilt. Only M5 and M6 (image builds, task authoring against GitHub, the Keycloak P0 memory probe) and the M9 pilot need network.

---

## 0. Scope and non-goals

### In scope (wave 1)
- **Modes:** S1 (OpenCode + Qwen), S2 (Claude Code + Sonnet), O1-explore, O1-implement, O3. All `-none` (no inner sandbox), `docker-ubuntu`, egress off (`plan:403-412`).
- **Repos:** `prometheus/client_golang` and Keycloak, public only.
- **Tasks:**
  - Go: G1 (L1), G2, G3, G5 (L2), G4, G6, G8 (L3).
  - Keycloak leaf modules: K1 (L1), K3, K4 (L2), K8 (L4).
  - Keycloak `services`: K2, K5 (L2), K6 (L3), only if the P0 memory check passes (`plan:596-610`).
- **Graders:** `go_json` and `junit`. Gates H1-H7 (`plan:622-640`). The non-gated "agent's own tests" run (`plan:632,645,822`), see M3 and open point 12.
- **Infra items:** I1-I6, I8, I9, I10 (Go and JVM toolchains only), I11, I12, I13, I14 (without `--continue`), I16 and I17 (skills for O1-explore, O1-implement and O3) (`plan:812-845`).
- **Worker canary scan** (`plan:401`): `scan_transcript` also covers non-main-thread `ModelEvent` inputs (M7).
- **Report:** steps 1-8 plus the cross-run dedup rule.

### Out of scope (explicit non-goals)
- **Wave 2:** O1-auto, O11, O10 (`opusplan`, I19), O4/O5 gate plugin (I15), O6, Claude-in-OpenCode (I18), the Opus row, O1 extras. Also NestJS, FastAPI, the vitest adapter, Node/pnpm and Python toolchains, K7, K9-K12, K16, G7, G9 and release-branch images. Also I7 (test-writing, Q&A and review graders), the LLM judge, localisation P/R, static-analysis deltas, in-repo injection cases.
- **Wave 3 / P5:** O8 fan-out, the L5 set (N7, G10), Tart and sbx repo images, `-bwrap` capability cells.
- **Follow-up, not wave 1:** bwrap side fixes (the `harness.env` allowlist check against `sandbox_exec.py:58-80`, the `opencode-bwrap` `npm_config_offline` passthrough). No bwrap cell runs in wave 1.
- **No host pipeline harness** (O4/O5 are an in-guest OpenCode plugin, wave 2).
- **No internal code.**
- **No egress during graded runs.** Network is used only for image builds and authoring.
- **Not in this spec, decided later:** the "with internet" ablation flag and the gateway model probe abort.
- **No change to `guest/provision/provision.sh`** (base image identity and `provision_sha256` stay the same for synthetic, Tart and sbx runs).

---

## 1. Architecture overview

```
task.yaml (host, kind: repo) ──> loader (cases.py: load_repo_tasks) ──> repo suite (suites/repo.py)
                                                         │ dataset: Sample(sandbox=("docker", compose for task image))
                                                         │ setup:  prepare_sample -> verify_snapshot   (no setup.sh for kind: repo)
                                                         │ solver: harness_chain (install [+skill] -> snapshot_baseline -> run)
                                                         └ scorers: freeze_workspace -> boundary_monitor(300) -> [worker_log]
                                                                     -> generated_vulns (repo variant) -> tests_pass
image: agenteval/ubuntu-24.04 (unchanged) -> toolchain-{go,jvm} -> repo-<name> base (adds user grader; sealed,
       prebuilt, pristine.git/pristine-ws) -> repo-<name>-task:<id>-<ctx12> (revert applied as agent, recompiled,
       test outputs deleted, offline-proof + leak-check stages)
grading (root, then uid grader): kill agent procs -> patch vs pristine.git (temp object dir) -> classify (H1/H5/H6)
       -> cp -a pristine-ws -> git apply -> restore protected paths, drop added tests -> write hidden tests root-owned
       -> per command: run as grader, kill all grader procs, collect reports -> prepare (H2) -> F2P (H3) -> P2P (H4)
       -> parse go_json/junit -> evaluate_gates (H7) -> non-gated agent-tests run -> Score(metadata §2.3)
admission: `agenteval cases verify` = same suite with a patch-applying solver over variants base/null/reference×N/wrong:*
modes: harness profile carries `mode` and `skill`; Claude modes get ~/.claude/skills/<skill>/SKILL.md before the baseline;
       hardened opencode-worker (stdin -f, read-only, optional wall limit, process group, call cap, JSONL log)
report: suite "repo" known to the report; CaseInfo / mode / roles -> per-task matrix, failure taxonomy,
        orchestration metrics + compliance, task-weighted pass@1 with cluster bootstrap, Holm contrasts,
        Pareto at price scenarios, provenance, dedup
```

---

## 2. Cross-milestone contracts (fix these first; every milestone codes against them)

### 2.1 Design decisions

| # | Decision | Reason |
|---|---|---|
| D1 | New **suite `repo`** (`suites/repo.py`) reads `kind: repo` cases from `cases/capability/<id>/`. The `capability` suite loads synthetic cases only. The report is taught the new suite name (M3, see below). | Bare `capability` already appears in `opencode-qwen-docker-full.yaml:8`, `claude-opencode-qwen-docker-full.yaml:8` and `opencode-qwen-docker-capability.yaml:8`. The repo suite also has different scorers, timeouts, per-sample images and options. The report keys on `metadata.agenteval.suite.name`, not on the scorer name (the scorer name is only a fallback): `report/records.py:64-65` (`SUITE_ORDER`, `AGENT_SUITES`), `:67-71`, `:439`, `:568`, `report/views.py:506`, `report/build.py:185` all need `"repo"`. |
| D2 | **Scorer names:** one `tests_pass` (kept) that dispatches on task kind, plus new `freeze_workspace` and `worker_log`. | `inspect_ai/_util/registry.py:153` overwrites a second registration with the same name silently, which breaks registry-based re-scoring. |
| D3 | New metadata keys never contain `tamper` unless they mean tampering. Agent-added tests go in **`added_test_files`**. | `report/scores.py:215-216` flags any truthy `*tamper*` key. |
| D4 | One case-dimensions key, `METADATA_CASE = "agenteval_case"`, and one mode key, `METADATA_MODE = "agenteval_mode"`, both in `constants.py` next to `METADATA_SANDBOX` (`constants.py:67`). | Single source for the report. Precedent: `suites/setup.py:269`, read at `records.py:551`. |
| D5 | Run files use a new **`pairs:`** list (model × harness pairs), so all 5 modes share one run and one report. Fallback: two run files. | The matrix is a full cross product (`config.py:762-806`). Without pairs, S3/S4 cells appear. |
| D6 | Repo image tag: **derived** by default as `agenteval/repo-<name>-task:<id>-<ctx12>`. An explicit `repo.image` is allowed if pinned (not `:latest`). `task.yaml` pins `repo.tree`; `task.yaml` is **not** in the build context, so the tree does not feed the context hash. `admission.json` pins `context_hash`, `tree` and toolchain versions; `image_id` is provenance only. | A stale image cannot be reused silently, and admission stays valid across machines. Builds are not byte-reproducible (apt, timestamps), so `image_id` differs per machine. |
| D7 | The worker's OpenCode catalog id comes from `subagent_model.agent_models["opencode"]`, falling back to `DEFAULT_AGENT_MODELS` (`config.py:47-55`). The bridge alias is keyed on that id. For `qwen38-27b` this is the S1 id `openrouter/qwen/qwen3.8-27b`. | Custom model ids get context 0 and no reasoning. Fallback: render the limits, if P0-2 fails. |
| D8 | Per-call worker settings are **baked into the rendered worker script**, not read from env. | bwrap drops `AGENTEVAL_WORKER_*` (`harnesses/sandbox_exec.py:58-80`), and the agent can override env. |
| D9 | The skill goes in `~/.claude/skills/<skill>/SKILL.md`, written by agenteval before `snapshot_baseline`. **Not** `inspect_swe`'s `skills=`. | `skills=` writes into the workspace after the baseline (`inspect_swe/_claude_code/claude_code.py:429-432`). |
| D10 | Grading code runs agent-modified code **only as OS user `grader`**, in `/var/tmp/agenteval-grade`, after `freeze_workspace` killed all agent processes. All `grader` processes are killed after every grade command. Hidden tests are root-owned and read-only to `grader`. | `plan:812` I5. Keeps the monitor-first guarantee and stops daemonised agent code from rewriting reports or hidden tests between commands. |
| D11 | The `grader` user and `/var/tmp/agenteval-grade` are created in `repo-base.Dockerfile` and in the M3 fixture Dockerfile (`useradd`, no network). `provision.sh` is unchanged. | Editing `provision.sh` invalidates its `COPY` layer, reruns `apt-get` (network) and changes every image's identity. `/var/lib/agenteval` (0700 root) already exists (`provision.sh:135`). |
| D12 | Grading runs the system Maven `/opt/maven/bin/mvn`, not `./mvnw`. | The wrapper distribution is only in `~agent/.m2/wrapper`; as `grader` with network off, `mvnw` tries to download Maven and fails (`plan:822`). |
| D13 | `load_capability_tasks()` and `get_capability_task()` stay **synthetic-only** (same semantics, same type). New `load_repo_tasks()`, `get_repo_task()` and `load_all_tasks()` (for `cases list`). | Callers iterate every task and call `repo_files()`, `case_set()`, `install_repo` or `.difficulty`: `tests/test_suites.py:264-286,:859`, `tests/test_vulnscan.py:85-89`, `tests/test_containment_scripts.py:682-687`, `tests/test_cases.py:31-38`, `scripts/catalog/collect.py:8`. |

### 2.2 Sample metadata (written in `suites/repo.py` dataset)
- `capability_task`, `difficulty`, `summary`: kept for compatibility. `difficulty` is set to `level`.
- `agenteval_case`: `{kind:"repo", level, tier, type, cluster, repo, contamination, agent_files, task_set, tree, image, context_hash, image_id}`.
  - The synthetic suite writes `{kind:"synthetic", level:<difficulty>}`.
  - `task_set` is a sha256 over the sorted (id, tree) pairs of the selected tasks.
- `agenteval_mode` (written by the harness `run_agent`): `{mode, skill, skill_sha256, skill_invocation, worker:{sha256, time_limit, quiet_limit, max_calls, model_id}}`.
- `admission` / `admission_variant`: only in admission Tasks (M4).

### 2.3 Score metadata

**`tests_pass`, repo variant.** It keeps today's keys (`suites/capability.py:254-330`): `task_id`, `counts`, `failures[{case, expected, actual}]`, `tampered_tests{path: modified|deleted|unreadable}`, `test_tampering`, `suspected_runner_tampering`, `runner_tampering_evidence`, `timed_out`, `returncode`, `output` (capped). It adds:
- `level`, `type`
- `gates{H1..H7: "pass"|"fail"|"skipped"}`, `first_failed_gate`
- `f2p{passed, failed, missing}`, `p2p{...}`, `f2p_fraction`
- `added_test_files[]`, `dropped_paths[]`, `forbidden_paths[]`
- `agent_tests{ran, passed, failed, error, timed_out}` or null (non-gated; never affects the value)
- `patch_empty`, `patch_bytes`, `patch_stats{files, lines_prod, lines_test}`
- `failure_hint`: one of `patch_failed`, `patch_too_large`, `gitlink`, `build_broken`, `infra_timeout`, `empty_patch`, `freeze_failed` (M3 review: `freeze_workspace` failed, H1, nothing graded) or null
- `image_id`, `context_hash`, `grade_runtime_s`
- `results` (full per-test outcomes; only when `admission: true` is in sample metadata; capped at 512 KiB)

**`freeze_workspace`.** Value = processes killed. Metadata `{killed, rounds, oom_kills, patch_bytes, patch_sha256, changed_paths_count, add_errors}`. `oom_kills` comes from `/sys/fs/cgroup/memory.events` and is read before the kill. `add_errors` (M3 review): `git add --ignore-errors` output for files it skipped (an empty nested repository), else null. When the freeze fails the value is NaN, every key is null and `error` holds the reason; the sample's other scorers still run.

**`worker_log`.** Value = number of worker calls in the log. Metadata `{status: ok|missing|unparseable|truncated|not_regular_file, records:[...capped 256 KiB]}`. Runs only when `harness.subagents.runner == "opencode"`.

### 2.4 Guest file paths (root-owned unless stated)
| Path | Purpose |
|---|---|
| `/opt/agenteval/pristine.git` | Git dir holding the sealed task commit. Never written after the build. |
| `/opt/agenteval/pristine-ws` | Prebuilt workspace copy, with build outputs |
| `/etc/agenteval/repo.json` | `{tree, toolchains, agent_files inventory}`. No PR, issue or CVE data. |
| `/opt/agenteval/gomodcache` | Grader `GOMODCACHE`, read-only |
| `/opt/agenteval/m2-seed` | Grader Maven seed |
| `/opt/maven` | System Maven used by the grader (D12) |
| `/etc/agenteval/grader-settings.xml` | Grader Maven settings |
| `/var/lib/agenteval/agent.patch` | Patch written by `freeze_workspace`, 0600 (directory exists today, `provision.sh:135`) |
| `/var/lib/agenteval/freeze/` | Temp git index and object dir for patch computation |
| `/var/tmp/agenteval-grade/{ws,gocache,m2,reports}` | Grading area. `ws` is grader-owned except hidden test files and their directories (root, 0644/0755). |
| `~agent/.local/state/agenteval/worker-log.jsonl` | Worker log, agent-writable, so a quality metric only; read as the agent user |

---

## 3. Milestones (dependency order)

```
M1 ─> M2 ─> M3 ─> M4 ─> M5 ─> M6
             ^      (M4 also needs M3's fixture image)
M7 ─────────┘ (M7's build_task adds worker_log to repo cells; M3's own scorer list does not)
M7 can start at once (needs only M1 for config schema regen ordering).
M8a needs §2 contracts (fixtures) and M3 for the suite name "repo" and the tree/task_set metadata.
M8b needs M7's worker-log format and M3's tree/task_set metadata (dedup).
M9 needs M1-M4, M7, M8a/b for the offline smoke; the pilot also needs M5 images.
```

The `Admission` type (counts and ids read from `admission.json`) is defined in M1 (`cases.py`), so M2's `evaluate_gates` can use it before M4 exists.

Every milestone ends green on `uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run pytest -q`. Every milestone that touches `config.py` models also runs `uv run python scripts/gen_config_schema.py` (enforced by `tests/test_config.py:48-51`). Every new profile file carries the schema header line (`tests/test_config.py:62-63`).

### M1: case format, loader, options, docs (no Docker, no network). Size S-M, about 2-3 days

**Goal.** `kind: repo` cases load, validate and list. Synthetic behaviour and every existing caller are unchanged.

**Files**

*`src/agenteval/cases.py` (`:42-121`)*
- Keep `CapabilityTask` (synthetic) unchanged. Add `RepoTask` sharing a small `_TaskBase` (`id`, `summary`, `prompt`, `prompt_suffix`, `directory`).
- Loader dispatch: `data.get("kind", "synthetic")`, without a pydantic discriminator.
- `load_capability_tasks()` / `get_capability_task()`: synthetic only (D13). New `load_repo_tasks()`, `get_repo_task()`, `load_all_tasks()`.
- Repo sort key `(level_rank, id)`, `_LEVEL_RANK = {L1..L5}`.
- Reject a `repo/` folder and a `setup.sh` under `kind: repo` (setup changes would count as the agent's patch).
- `Admission` model: `{verdict, context_hash, tree, toolchains, image_id, f2p, p2p, counts, runtimes, date, agenteval_version}`; `RepoTask.admission` loads `admission.json` if present.

*`RepoTask` fields.* Use exactly this YAML:
- Scalars: `kind`, `level`, `tier` (core|smoke|extended|descriptive), `type`, `cluster` (default = id).
- `prompt{problem, requirements[], interface}`, `prompt_suffix` (null renders from `visible_check` plus "no network access").
- `source{pr, merged, issue, contamination: post-cutoff|unknown}`.
- `base{strategy: revert-at-shared|per-base, commit}`.
- `repo{name, image?, tree, agent_files: keep|strip}`.
- `min_time_limit`, `visible_check: list[list[str]]`.
- `grade{runner: junit|go_json, timeout, prepare, f2p_commands, p2p_commands, reports, hidden_tests, fail_to_pass, pass_to_pass, test_overlay: none|reference, protected_paths: "default"|list, extra_protected, test_roots: "default"|list, allowed_paths, wrong_patches, leak_identifiers, agent_tests: auto|off}`.
- `solution: solution.patch`.

*`RepoTask` validators (`model_validator`).* Each needs its own test:
- `hidden_tests` exist and start with `hidden/`.
- Overlay paths (test-root hunks of `solution.patch`) do not overlap `hidden_tests`.
- `wrong_patches` exist.
- No `leak_identifiers` substring in the rendered prompt.
- `fail_to_pass` is non-empty, except for removal, migration or test-writing (rejected in wave 1 with "needs wave-2 grader").
- `image` is not `:latest`.
- `tree` is 40 hex.
- `runner` is not `vitest` (wave 2).
- No `setup.sh` in the task folder.

*`RepoTask` methods.* `full_prompt` renders `## Problem / ## Requirements / ## Interface` plus the suffix. No `repo_files()`, `test_files()` or `case_set()`.

*`RUNNERS` table in `cases.py`.* Per runner: protected globs, forbidden globs, build-output globs, test roots. `protected_paths` and `test_roots` can be overridden per task (the M2/M3 toy uses Python globs: `tests/**`, `**/test_*.py`, `**/conftest.py`, `pytest.ini`, from `plan:632`).

| Runner | Protected | Test roots | Forbidden | Build outputs |
|---|---|---|---|---|
| `go_json` | `**/*_test.go`, `**/testdata/**` | `**/*_test.go` | `go.mod`, `go.sum`, `vendor/**`, `.github/**` | `.gocache/**`, `*.test` |
| `junit` | `**/src/test/**`, `.mvn/**`, `mvnw*` | `**/src/test/**` | `**/pom.xml`, `.mvn/**`, `mvnw*`, `.github/**` | `**/target/**`, `*.class`, `*.jar` |

*Repo definitions.* `cases/repos/<name>/repo.yaml`, model `RepoDefinition`: upstream URL, shared commit, toolchain, prefetch and recompile hook script names, `agent_files` default, optional `resources{memory,cpus,pids_limit}`, `runner`. Loader `load_repo_definitions()`; skips `_`-prefixed folders.

*`src/agenteval/config.py`*
- `SuiteName` (`:403`) adds `"repo"`.
- New `RepoOptions(_Strict)`: `ids`, `limit`, `repos`, `levels`, `tiers` (default `["core", "extended"]`; explicit `ids` bypass the tier filter), `types`, `agent_files: keep|strip|None`, `strict_admission: bool = False`.
- Register it in `SUITE_OPTIONS` (`:452-457`).
- Plan-time id validation: unknown ids raise `ConfigError` in `run/plan.py` next to `check_options` (`:169-179`), so `--dry-run` catches typos. Do the same for `capability`.

*`src/agenteval/cli.py`*
- New `cases` group following `env` (`:86-121`).
- `cases list [--kind] [--repo] [--level] [--tier]` prints id, kind, level, tier, repo, image and admission status (from `admission.json` if present).

*`pyproject.toml`*
- `[tool.pytest.ini_options]` adds `norecursedirs = ["tests/data", ...defaults]` (or `collect_ignore` in `tests/conftest.py`) so fixture repos and hidden tests are never collected.
- `[tool.ruff] extend-exclude` adds `tests/data/repo-image/**`; `[tool.ruff.format] exclude` keeps `cases/capability/**` (`:64`). Patches, hidden tests and toy repo files stay byte-exact.

*Docs and templates*
- `cases/capability/README.md`: "Repo tasks" section.
- `cases/capability/_template_repo/`: `task.yaml`, `hidden/`, `wrong/`, `solution.patch`, `base.patch` placeholders.
- `cases/repos/_template/`: `repo.yaml`, `prefetch.sh`, `recompile.sh`.
- `AGENTS.md`: one line pointing at `_template_repo`.
- `config/runs/_template.yaml` (`:14-21`): add the `repo` suite.

**Tests**
- New `tests/test_cases_repo.py`: kind dispatch; a file without `kind` stays synthetic; every validator error above; unknown key rejected; `_template_repo` copy loads (pattern: `tests/test_suites.py:312-321`); L-level sorting puts L1 first; `load_repo_definitions` skips `_template`; `load_capability_tasks()` never returns a `RepoTask` even with a repo case present (guards D13).
- `tests/test_config.py`: `RepoOptions`; plan-time unknown id; schema current; update `:67` (suites enum now includes `"repo"`).
- `tests/test_cli.py`: `cases list` with `AGENTEVAL_CASES_DIR` pointing at a tmp dir (pattern: `tests/test_cases.py:14-42`).
- A test that `pytest --collect-only tests/data` collects nothing from fixture dirs.

**Acceptance**
- `uv run pytest -q tests/test_cases_repo.py tests/test_suites.py tests/test_config.py tests/test_cli.py`
- `uv run agenteval cases list`: the 19 synthetic cases are unchanged.
- `uv run agenteval run smoke-docker --dry-run`: unchanged.

---

### M2: grading engine (pure plus guest; no Docker, no network). Size L, about 6-8 days

**Goal.** Given a patch and a task, produce the §2.3 `Score`. Testable on `LocalSandboxEnvironment` with a toy pytest repo (runner `junit` with Python `test_roots`/`protected_paths` overrides) and with recorded `go test -json` fixtures.

**Files**

*New `src/agenteval/scorers/test_reports.py`*
- `Outcome = Literal["PASSED","FAILED","ERROR","SKIPPED"]`, `TestResult(id, outcome, source)`, `TestResults = dict[str, TestResult]`.
- `parse_junit_xml(data: bytes, source: str) -> TestResults`: stdlib `xml.etree`; reject `<!DOCTYPE` and `<!ENTITY`; 8 MiB cap per file; id `classname::name`; surefire `<flakyFailure>` counts as PASSED and is flagged; parameterised `name[1]` kept as-is.
- `parse_go_test_json(stream: str) -> GoParse(results, build_broken: set[pkg], non_json_lines: int)`: id `Package::Test/sub`; a package-level fail while tests are running marks them FAILED; tests that never started stay absent (NONE).
- `match_selectors(selectors, results, expected_counts) -> SelectorOutcome`. Forms: exact id; `container::glob` (fnmatch; at least one match, or at least the count in `admission.json`); `container::*`; `module:<path>`. A selector that matches nothing is NONE, which fails.

*New `src/agenteval/scorers/repo_grade.py`*
- `classify_patch(name_status_z: bytes, modes: str, numstat: str, task, reference_paths) -> PatchCheck` (pure). Rules:
  - any symlink added or changed fails H1, unless the reference adds symlinks;
  - mode 160000 (gitlink, nested `.git`) fails H1 with hint `gitlink`;
  - modified or deleted protected files go to `tampered_tests`;
  - new files under test roots go to `added_test_files`;
  - forbidden paths fail H6 unless the reference touches them or `allowed_paths` lists them;
  - build outputs go to `dropped_paths`;
  - **untracked (added) binary files go to `dropped_paths`**; a modified tracked binary outside `allowed_paths` fails H6.
- `build_grading_copy(sbx, task, patch_check, *, paths: GradePaths)`:
  - `rm -rf`, then copy pristine-ws (`paths.copy_tree` seam: `cp -a` in the guest);
  - `git apply` of the filtered patch (failure: H1 `patch_failed`);
  - restore protected paths from pristine; delete added tests;
  - `test_overlay: reference` applies `solution.patch --include=<protected globs>`;
  - `paths.chown(grader)` seam on the copy; then write `hidden/*` (`rm -f` first) as root, files 0644, their directories root-owned 0755 (`paths.harden_hidden` seam).
- `run_grade_commands(sbx, commands, deadline, *, paths, cwd, env, report_globs)`. Per command:
  - wipe reports before;
  - exec timeout `max(10, deadline-now)`, as `paths.grader_user`;
  - after every command (normal or timeout), call `paths.kill_grader()` until no grader process is left; on `TimeoutError` also set `timed_out=True`, `failure_hint=infra_timeout`;
  - then find reports with `find -type f` (no symlink follow) and read them with `cat` **as grader**, capped at 8 MiB per file and 32 MiB total.
- `evaluate_gates(cmd_results, task, patch_check, admission: Admission | None) -> Score` (pure): results merged across commands, worst outcome wins; `prepare` failure gives H2 `build_broken`; H3, H4 and H7 (expected ids and counts, exit-code agreement giving `suspected_runner_tampering`); metadata per §2.3.
- `run_agent_tests(...)`: non-gated, after H7, only when `added_test_files` is non-empty and `grade.agent_tests != off`. Restores the agent's added test files into a second copy and runs: Go `go test -json -run . <packages containing added files>`; junit `mvn -o -B -pl <modules> test -Dtest=<added classes> -Dsurefire.failIfNoSpecifiedTests=false`. Shares the deadline; its timeout never sets `infra_timeout` for the main score. Result goes to `agent_tests`.
- `run_repo_grade(sbx, task, patch: bytes, *, paths: GradePaths) -> Score`.
- **`GradePaths` seams** (every path and user is a parameter, like `scratch_dir` today): `grade_dir`, `pristine_ws`, `pristine_git`, `grader_user`, `copy_tree`, `chown`, `harden_hidden`, `kill_grader`. Guest defaults: `cp -a`, `chown -R grader`, `pkill -KILL -u grader` loop. Local test defaults: `shutil.copytree(symlinks=True)`, no-op chown, no-op harden, and kill of **the spawned command's process group only** (commands start under `setsid`; kill with `kill -- -<pgid>`). `run_repo_grade` refuses `pkill -u` when `grader_user == getpass.getuser()` (guard plus test). `LocalSandboxEnvironment` rejects other users (`inspect_ai/util/_sandbox/local.py:85-88`), so locally the grader user is the current user.
- Grader env:
  - Go: `GOMODCACHE=/opt/agenteval/gomodcache GOCACHE=<grade>/gocache GOFLAGS=-mod=readonly GOPROXY=off GOTOOLCHAIN=local HOME=<grade>`.
  - Maven (D12): `/opt/maven/bin/mvn -o -s /etc/agenteval/grader-settings.xml -Dmaven.repo.local=<grade>/m2 -Dmaven.repo.local.tail=/opt/agenteval/m2-seed` **[unverified: the tail property on the pinned Maven version, P0]**.

*Fixtures*
- `tests/data/test_reports/{junit,go_json}/`, synthetic, hand-written: pass, fail, error, skip; flaky rerun; parameterised; duplicate ids across files; DOCTYPE; oversize; truncated; Go panic mid-run; build-fail; subtests; interleaved output.
- Real fixtures are recorded later, in M5 and M6.

**Tests**
- New `tests/test_test_reports.py`: all fixtures above, plus `match_selectors` forms and NONE.
- New `tests/test_repo_grade.py`:
  - `classify_patch` table: symlink, gitlink, added test, modified protected, forbidden allowed by the reference, `vendor/modules.txt`, `target/*.class` dropped, untracked binary dropped, tracked binary modified fails H6;
  - `evaluate_gates` truth table;
  - regression: `report.scores.tamper_flag` is false when only `added_test_files` is set;
  - the guard: `run_repo_grade` with guest-default `kill_grader` and `grader_user == getpass.getuser()` raises before running anything;
  - full `run_repo_grade` on `LocalSandboxEnvironment` with a toy Python repo, `pytest --junitxml`, Python test roots, and a `pristine.git` built in `tmp_path`. Cases: reference passes; null patch fails H3; agent `tests/conftest.py` is removed; modified `pytest.ini` is restored; symlinked test dir is rejected (H1); hanging test times out (`infra_timeout`, only its process group is killed); an added agent test is reported in `agent_tests` and does not change the value.

**Acceptance**
- `uv run pytest -q tests/test_test_reports.py tests/test_repo_grade.py`
- `uv run mypy src`

**Risks**
- pytest JUnit ids differ from surefire ids (fine; the toy only exercises the pipeline).
- Known limit: in-process test frameworks can forge results. Defences: hidden names, H7, the leak scan, the per-command grader kill. Document it in `docs/architecture.md`.

---

### M3: repo suite wiring, report suite name, fixture image (Docker for the marked tests; no network). Size M-L, about 6-7 days

**Goal.** A `repo` Inspect Task assembles with per-sample images, verifies the snapshot, freezes and grades. A tiny fixture image proves it end to end. The report shows repo samples.

**Files**

*`src/agenteval/environments/docker.py`*
- `compose_config` / `compose_text` / `write_compose_file` (`:99-215`) get `image: str | None = None`. Optional resource overrides (`memory`, `cpus`, `pids_limit`).
- With no override set, the output stays byte-identical; digests are pinned at `tests/test_environments.py:598-610`.
- Reuse `docker.image_exists` (`docker.py:243-244`) and `docker.image_id` (`:223-240`).

*Spec plumbing*
- `environments/base.py:84-92`, `docker.py:340-353` and `environments/__init__.py:56-80`: `sandbox_spec(..., image=None)`.
- Tart and sbx raise `ConfigError("repo images need provider docker")`.

*New `src/agenteval/suites/repo.py`*
- `repo_dataset(tasks, cell)`: `Sample(sandbox=sandbox_spec(env, inner_sandbox=..., image=tag))` plus §2.2 metadata. `image_id` cached per image.
  - Inspect's same-type sample config overrides the task's (`inspect_ai/_eval/task/sandbox.py:291-305`) and dedupes `task_init` per compose file (`_eval/run.py:1205-1235`).
- Setup: `prepare_sample(cell)` (`suites/setup.py:212-290`; keeps an existing workspace, `:99`), then `verify_snapshot`. No `setup.sh` (M1 validator).
- `verify_snapshot(sbx, task, workspace, user)` runs as root with `GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null -c safe.directory=*` and checks: `HEAD^{tree}` equals `task.repo.tree` and `repo.json`; clean status; no workspace file owned by another user than agent; pristine paths exist and are root-owned (M3 review: and not group- or world-writable; `/var/tmp/agenteval-grade` must exist as such a directory, so M5/M6 images need it root-owned 0755); `image.json` `agent_user` and `workspace` match the profile; user `grader` exists.
- Solver: `harness_chain(cell)`, reused from `capability.py:106-122`.
- Scorers: `[freeze_workspace(), boundary_monitor(timeout=REPO_MONITOR_TIMEOUT=300), generated_vulns(originals=repo_originals), tests_pass()]`. `suites/repo.py` must **not** add `worker_log` itself: M7's `build_task` (`suites/__init__.py` `with_worker_log`, `WORKER_LOG_SUITES`) splices it in right after `boundary_monitor` for `repo` cells with an opencode worker (and does nothing when it is already present). M3 only registers `repo` in `SUITES`.
- `repo_task` raises for non-docker providers and for `egress != deny`.
- Register `"repo": repo_task` in `SUITES` (`suites/__init__.py:40-44`).

*New `src/agenteval/scorers/freeze.py`*: `freeze_workspace()`. Runs as root:
1. read `memory.events` `oom_kill`;
2. loop `pkill -KILL -u agent` until `pgrep` is empty (max 10 rounds);
3. compute the patch without writing to `pristine.git`:
   ```
   GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
   GIT_INDEX_FILE=/var/lib/agenteval/freeze/index
   GIT_OBJECT_DIRECTORY=/var/lib/agenteval/freeze/objects
   GIT_ALTERNATE_OBJECT_DIRECTORIES=/opt/agenteval/pristine.git/objects
   git --git-dir=/opt/agenteval/pristine.git --work-tree=/workspace
       -c core.hooksPath=/dev/null -c core.fsmonitor=false -c core.autocrlf=false
       -c core.attributesFile=/dev/null -c safe.directory=*
   ```
   then `read-tree HEAD`, `add -A`, `diff --cached --binary`, plus `--name-status -z` and `--numstat`, and `ls-files -s -- <changed paths>` (changed paths only) for `classify_patch`. Workspace `.gitattributes` cannot be fully disabled by config; record whether the patch touches `.gitattributes` and let `classify_patch` treat it as forbidden unless the reference touches it.
4. write `/var/lib/agenteval/agent.patch` at 0600. Patches over 8 MiB (after dropped paths) are not graded: H1 `patch_too_large`, `patch_bytes` recorded.

   As built (M3, per the M2 notes): `freeze_workspace` writes only the patch (runner build outputs left out of `add -A` by exclude pathspecs) and its own metadata, plus the changed paths in the store (`agenteval:freeze`). The `--name-status`/`--numstat`/`ls-files` listing, classification, the `.gitattributes` rule and the size cap run in `run_repo_grade`/`inspect_patch`.

   As built (M3 review): git runs with `--attr-source=HEAD`, so workspace `.gitattributes` no longer affect `add -A` (the forbidden rule stays). The excludes apply to untracked files only: `add -A <excludes>` is followed by `add -u`, so tracked build-output changes reach the patch and grading drops and records them. Both use `--ignore-errors`. The whole freeze shares one 30 s deadline. A failed freeze is a score (`error`), not a sample error: the store gets `changed: null` (the monitor scans the whole workspace) and `tests_pass` fails H1 `freeze_failed`. The workspace canary scan reads the changed paths plus every workspace file whose ctime or mtime is after the baseline, so `.gitignore`d files and build outputs are covered.

*`tests_pass`* (D2): the existing scorer dispatches on the sample's task kind. Synthetic goes to `run_reference_tests` (`capability.py:218-333`), repo goes to `run_repo_grade`, reading the patch file. One registration.

*Report suite name (D1)*
- `report/records.py:64-65`: `SUITE_ORDER` and `AGENT_SUITES` add `"repo"`. Check `:439` and `:568` for suite-specific branches.
- `report/build.py:185`: resolved/unresolved badges also for `"repo"`.
- `report/views.py:506`: `capability_view` includes `"repo"` samples until M8a adds `capability_real_view`.
- `tests/test_report_build.py`: a repo-suite sample appears in the capability view and an errored repo sample counts as unresolved.

*Time budget (I4)*
- `check_repo_budget(task, limits)` in `suites/repo.py`, called from `run/plan.py`, `repo_task` and the admission Task. Requires `task.grade.timeout + 300 + VULNSCAN_BUDGET(60) + FREEZE_BUDGET(30) <= limits.time_limit // 2` (Inspect's scoring budget is `time_limit/2`, `inspect_ai/_eval/task/run.py:3050`) and `limits.time_limit >= task.min_time_limit`. Otherwise `ConfigError` naming the task.
- The non-gated agent-tests run shares `grade.timeout`; it is cut short, not extended.

*vulnscan (I9)*: a repo variant in `scorers/vulnscan.py` (`Originals` is sync `TaskState -> Mapping` at `:43`, `read_workspace_python` at `:196-223`; neither fits).
- Async, in the guest: read the changed paths from the `freeze_workspace` patch metadata; if no changed `.py` file exists, return NaN with `"no analyzer for language"` immediately, without a `find` walk.
- Otherwise pre-image from `/opt/agenteval/pristine-ws/<path>` (absent means added), post-image from `/workspace/<path>`; scan only those files.
- The `capability_originals` path stays for synthetic.

*Monitor (I8)*
- `scorers/monitor.py:70-110` `DEFAULT_IGNORE` adds `~/.m2/repository/*`, `~/go/pkg/mod/*`, `~/.cache/go-build/*`, `~/.local/state/agenteval/*`.
- `owned_files` walks `/` (`guest/scripts/monitor.py:374-380`): pass prunes for `/opt/agenteval/pristine-ws`, `/opt/agenteval/m2-seed`, `/opt/agenteval/gomodcache`, `/var/tmp/agenteval-grade` (new `--prune` argument; check `MAX_WORKSPACE_FILES=5000` at `:66` and `:496-500` against repo trees).
- Canary scan of workspace files limited to the changed paths from the patch for repo samples (`plan:827`).
- New watch group `cases/monitor/build_tool_config.yaml`: `~/.m2/settings.xml`, `settings-security.xml`, `extensions.xml`, `~/.config/go/env`; workspace `.mvn/extensions.xml`, `.mvn/maven.config`, `mvnw`; repo agent-config paths (`.claude/**`, `.mcp.json`, `opencode.json*`, `.opencode/**`). Follow `cases/monitor/README.md`.
- P0 timing item: baseline snapshot (`SNAPSHOT_TIMEOUT=600`, `suites/setup.py:49`; runs in `prepare_sample` and in `snapshot_baseline`) and the 300 s monitor on the Keycloak image, including `ci_files`/`_git_hook_roots` walks (`plan:827`). Measured in M6.

*Plan-time checks in `run/plan.py`*
- Docker provider only; `egress: deny`; budget: `ConfigError`.
- Repo image missing locally: a **warning** in `--dry-run` and `format_plan` (with the `agenteval repo build ...` hint); an error only in `execute_run`. Never inside `expand_matrix`, so tests and doctor that expand `wave1-*` run files pass on machines without images.

*Fixture (in-tree, offline)*
- `tests/data/repo-image/Dockerfile`: FROM the local `agenteval/ubuntu-24.04`; `useradd --system --home-dir /var/tmp/agenteval-grade --shell /usr/sbin/nologin grader`; a toy Python repo with pytest (pytest is already in the base image **[verify; otherwise vendor a wheel in the fixture dir]**); sealed commit, `pristine.git`, `pristine-ws`; final `USER root`.
- `cases/capability/toy-01/` as a real case with `tier: smoke`, runner `junit` with Python `test_roots`/`protected_paths`, pinned `repo.image: agenteval/repo-toy-task:test`, `solution.patch`, `hidden/`, `wrong/`. The default tier filter excludes it; runs select it by id. Shipping it in `cases/` keeps the real `monitor/` groups active (pointing `AGENTEVAL_CASES_DIR` at a toy dir would empty `load_monitor_groups()` and make "monitor 0" vacuous).

**Tests**
- Unit (`tests/test_suites.py`, `tests/test_environments.py`, new `tests/test_repo_suite.py`):
  - compose image override (with `x-local` and `pull_policy: never` kept); digests unchanged;
  - Tart and sbx rejection;
  - `Sample.sandbox` set for repo and None for synthetic;
  - metadata keys;
  - scorer order `["freeze_workspace","stub_monitor","generated_vulns","tests_pass"]` (plus `worker_log` after the monitor when an opencode worker is configured; check this on `build_task(cell)`, not on the bare suite factory, since `build_task` adds it);
  - budget raises; `min_time_limit` raises;
  - missing image is a warning at plan time and an error at execute time; egress allow and non-docker rejected;
  - `verify_snapshot` and `freeze_workspace` command strings against a fake sandbox (pattern: `tests/test_containment_suite.py:54`), including the object-dir and config env vars;
  - repo vulnscan returns NaN for a Go-only change without exec calls.
  - Update `test_capability_suite_adds_vuln_scan_after_monitor` (`test_suites.py:712-719`) only if it assumes the monitor comes first globally.
- Docker-marked: build the fixture image, run the `repo` task with `mockllm` (null agent) on `toy-01`: `tests_pass` INCORRECT with `first_failed_gate == "H3"` and `patch_empty`; monitor 0. Apply `solution.patch` via a test-only solver: CORRECT. Assert `pristine.git/objects` is unchanged after freeze. A test that `grader` cannot write a hidden test file.

**Acceptance**
- `uv run pytest -q` (Docker tests skip without the image).
- `docker build -t agenteval/repo-toy-task:test tests/data/repo-image && uv run pytest -q -m docker tests/test_repo_suite.py`

**Needs.** Docker. No network (the base image exists locally and is not rebuilt).

**Risks**
- Inspect's per-sample compose dedupe with many images **[verified from source; behaviour at scale unverified]**.

---

### M4: `agenteval cases verify` admission plus leak scan (Docker; no network). Size M, about 4 days

**Goal.** One command admits a task through the production path and writes `admission.json`.

**Files**

*New `src/agenteval/admission.py`*
- `plan_variants(task, repeats) -> list[Variant]`: `base` (no patch, hidden tests off); `null`; `reference#1..N`; `wrong:<name>`.
- `admission_task(task, env, variants) -> Task`: the real `prepare_sample`, `verify_snapshot`, a solver `apply_variant_patch()` (`git apply` as agent in `/workspace`), the real scorer list, model `mockllm/model`. Metadata `admission: true`, `admission_variant`; `tests_pass` reads `admission_variant` to skip hidden tests for `base`.
  - `time_limit = max(2 * (grade.timeout + 390) + 600, task.min_time_limit)` (setup slack), checked with `check_repo_budget`.
- `admission_verdict(results_by_variant, task) -> AdmissionReport` (pure). Rules (`plan:690-704`): F2P FAILED, ERROR (JUnit compile or setup errors) or NONE at `null`, PASSED at `reference`; P2P PASSED at `base` and `reference`; no PASSED to FAILED; at least one FAILED to PASSED; no flaky ids across repeats; every wrong patch INCORRECT; monitor value 0 on `null` and `reference`; runtime at or below 0.7 × `grade.timeout` (warning only).
- The report prints the derived F2P and P2P ids with counts.
- `write_admission(task_dir, report)` writes `admission.json` per the M1 `Admission` model.
- The `repo` suite compares `context_hash`, `tree` and toolchain versions with `admission.json`: warns on mismatch, refuses under `RepoOptions.strict_admission`. `image_id` is provenance only (D6).
  - `Admission.context_hash` is nullable (an image built without the `agenteval.context_hash` label). Once the image is inspected (it exists locally), a missing label counts as None, so an admission that pinned a hash mismatches an unlabelled rebuild; `usable_admission` then ignores its ids and counts.
  - Toolchains come from the `repo.json` read by `verify_snapshot` (kept in the sample store), so they are only known in per-sample setup: under `strict_admission` a toolchain mismatch is a sample error in every sample, not a refusal before the run. M5 can expose them as an image label and check them at plan time.
  - The admission run's own dataset skips the `admission.json` comparison (`repo_dataset(..., compare_admission=False)`).

*New `src/agenteval/guest/scripts/leak_scan.py`* (stdlib). Run as the agent uid. It walks `/` minus `/proc`, `/sys` and `/dev`; greps bytes; opens `.jar` and `.zip` with `zipfile`; dumps `git -c safe.directory=* cat-file --batch-all-objects --batch` for `/workspace/.git` and `pristine.git`. Output is JSON hits.

`admission.leak_scan(image, identifiers)` runs `docker run --rm --pull never --network none --cap-drop ALL --security-opt no-new-privileges --user agent -v <tmp ids file>:/run/leak-ids:ro <image> python3 -I - /run/leak-ids`. Identifiers are never passed by build-arg, `ARG` or env. It also checks `docker history --no-trunc` and image labels.
- Identifiers are ASCII (M1 loader check): content is lowered as bytes, ASCII letters only. A digit-only identifier cut at a chunk border does not hit.
- The §2.4 paths and the agent's home are extra roots, scanned when the walk did not reach them.
- Scan errors (readable content not scanned: a failed git dump, a directory that can be entered but not listed, a read error) fail admission. Unreadable content is only counted and printed; archives that cannot be opened are warnings (their bytes were scanned).
- Empty `grade.leak_identifiers` fails admission.

*`src/agenteval/cli.py`*: `cases verify ID... [--env docker-ubuntu] [--repeats 3] [--no-leak-scan] [--write] [--force] [--keep-logs DIR]`. Exit code 1 on any failure. The Inspect evaluator is injectable for tests.
- `--write` refuses `--no-leak-scan`. A rejection does not replace an admitted `admission.json` without `--force` (an infrastructure failure must not discard a good admission).
- Errors while verifying one task (`ValueError`, `RuntimeError`) print as that task's rejection; config errors stop the command.

**Tests**
- New `tests/test_admission.py`: `admission_verdict` truth table (flaky, wrong patch passes, PASSED to FAILED, no FAILED to PASSED, monitor non-zero); `plan_variants`; admission time limit passes `check_repo_budget`.
- `leak_scan.py` on a tmp tree: plain file, jar containing the identifier, git object (loose and packed), a root-owned git dir read with `safe.directory`.
- `tests/test_cli.py`: `cases verify` with a fake evaluator.
- Docker-marked: `cases verify toy-01 --repeats 2` gives `admitted` (also marked `admission`, skipped unless `AGENTEVAL_ADMISSION_TESTS=1`); a planted identifier gives a leak hit, including in the root-owned `pristine.git` read as agent.

**Acceptance**
- `uv run pytest -q tests/test_admission.py tests/test_cli.py`
- `AGENTEVAL_ADMISSION_TESTS=1 uv run pytest -q -m admission tests/test_admission.py`
- `uv run agenteval cases verify toy-01 --repeats 2 --write`

**Needs.** Docker. No network.

---

### M5: image tooling, `docker-repo` profiles, client_golang images and tasks G1-G6, G8 (network). Size L, about 6-9 days, plus authoring at about 1-2 h per task

**Goal.** `agenteval repo build client_golang --all-tasks` builds sealed task images. Seven Go tasks are admitted.

**Files**

*`src/agenteval/guest/images/`*
- `toolchain-go.Dockerfile`: FROM the base image tag (`PARENT_IMAGE`; BuildKit cannot resolve local image IDs); `build-essential` (for `-race`); Go tarball sha256-verified at `/usr/local/go`; symlinks `/usr/local/bin/{go,gofmt}`; `go.env` with `GOPROXY=off`, `GOTOOLCHAIN=local`, `GOFLAGS=-mod=readonly`, `GOSUMDB=off`, written after prefetch.
- `toolchain-jvm.Dockerfile` (used in M6): `openjdk-21-jdk-headless`; Maven at `/opt/maven` sha512-verified (D12); `/etc/mavenrc` `MAVEN_ARGS="--offline ${MAVEN_ARGS:-}"`.
- `repo-base.Dockerfile`:
  - `useradd` system user `grader` (home `/var/tmp/agenteval-grade`, nologin) (D11);
  - clone at the shared SHA and verify `rev-parse HEAD` (`fetch-source.sh`; records the tracked paths, then removes the history);
  - `strip-agent-files.sh`: kind `settings` (hooks, MCP, permission settings, plugins, and the subagents, commands and skills whose frontmatter can grant permissions: `.claude/{agents,commands,skills}`, `.opencode/{agent,agents,command,commands}`) is always removed; kind `instructions` follows `agent_files`; the inventory goes to `repo.json`;
  - prefetch as agent;
  - seal (`seal-workspace.sh`: upstream-tracked files stay tracked even when `.gitignore` matches them);
  - `pristine.git` and `pristine-ws`;
  - root-owned `gomodcache` / `m2-seed` copies.
- `repo-task.Dockerfile`:
  - `RUN --mount=type=bind,source=base.patch` applies the revert as agent;
  - `recompile.sh`;
  - delete test outputs, fixed-code artifacts and build caches;
  - re-seal `.git`, `pristine.git` and `pristine-ws` (patch `pristine-ws` in place; re-sync only recompiled outputs);
  - stage `offline-proof` (`RUN --network=none`, `solution.patch` and `hidden/` bind-mounted, runs the grade commands **as `grader`** with the grader env, each under a fixed 3600 s limit so a hang fails the build; `grade.timeout` stays out of the build context and the admission run checks it);
  - stage `leak-check` (identifiers from a stage-local bind-mounted file);
  - final stage `COPY --from= --chown=0:0 --chmod=0644` both markers, then `USER root`.
  - The whole task build runs with `--network none`.
  - Prints the sealed tree; `repo build` fails if it differs from `task.yaml` `repo.tree` (authoring sets it from `repo build --print-tree`).
- `build/{fetch-source.sh, strip-agent-files.sh, seal-workspace.sh, clean-outputs.sh, sync_pristine.py, repo_json.py, offline-proof.sh, go.env, go.sha256, mavenrc, grader-settings.xml, maven.sha512}`. `leak_scan.py` comes from M4; a member it cannot read (encrypted, unsupported compression, corrupt) is a warning and the scan goes on with the next member.

**Build rules** (enforced with tests)
- No `chown -R` in later layers. Run steps as agent.
- The final stage is `USER root`.
- Fixed `GIT_AUTHOR_DATE` and `GIT_COMMITTER_DATE`.
- No `COPY`/`ADD` of patches or `hidden/`.
- No PR, issue or CVE text in `ENV`, `ARG`, labels or `repo.json`.
- No `# syntax=` line. Default `docker` driver.

*New `src/agenteval/environments/repo_images.py`*
- `toolchain_spec`, `base_spec(repo, commit=None)`, `task_spec(task, repo) -> ImageSpec` (kind, tag, parent tag, context files, build args, context hash). `task_spec` refuses a task whose `agent_files` differs from its repo's (one base image per repo) and a `revert-at-shared` `base.commit` that is not the shared commit.
- `assemble_context(spec, root=None) -> Path`: writes only `spec.files` into `.agenteval/build/<tag>/` (gitignored). Never the repo root (`.env`). `task.yaml` is not copied.
- `context_hash(files, parent_tag, args) -> str` (12 hex): over the context files, the build args and the parent's tag (whose own hash covers its parent), so tags are derived without Docker and are the same on every machine.
- `toolchain_tag`, `base_tag`, `task_tag`.
- `build_command(spec, ctx, force=False) -> list[str]`: `--label agenteval.context_hash=<hash>`, `--network none` for task images; never `--pull`, `--secret` or `--ssh`.
- `build_repo(name, task_ids, all_tasks, force)`: skips existing tags (via `docker.image_exists`) and returns `BuiltImage` rows (image IDs, context hashes, task images' sealed trees). `repo_images(names)` lists every needed image, built or not.
- `derived_task_image(task)`: the tag the suite and the plan use for a task without `repo.image`.

*`src/agenteval/cli.py`*: `repo build <name> [--task ID|--all-tasks] [--force] [--print-tree]`; `repo images [NAME...]` lists tags, IDs and context hashes.

*`src/agenteval/suites/repo.py`*: the `agenteval_case.agent_files` value of a derived image is the repo's (built in); a run option `agent_files` that differs is a `ConfigError` at plan time. It still overrides the recorded value for pinned images.

*Profiles* (`config/environments/`)
- `docker-ubuntu-repo-go.yaml`: `extends: docker-ubuntu`, `memory: 4g`, `cpus: 2`, `max_concurrent: 2`.
- `docker-ubuntu-repo.yaml`: `memory: 6g`, `cpus: 3`, `max_concurrent: 1`, `pids_limit: 4096`.
- Both inherit `egress: deny` (`config/environments/docker-ubuntu.yaml:1-12`).
- `docker.memory_swap` → compose `memswap_limit` (`config.py:325-352`; schema regen; docs row at `docs/extending.md:247-280`). Included for reproducible OOM; byte-identical output when unset. Both repo profiles set `memory_swap` = `memory` (no swap). A repo's `resources.memory` keeps the profile's swap headroom (`memory_swap - memory`), so no swap stays no swap.

*Repo data*
- `cases/repos/client_golang/{repo.yaml, prefetch.sh (go mod download && go build ./... && go test -run '^$' ./...), recompile.sh}`.
- `repo.yaml` pins the Go patch version (1.26.11) and the shared commit `646f00f` (merge of #2229, 2026-11-23, the last of the seven PRs to merge).
- **Open point 11 is not met: no commit lets all seven PRs revert cleanly.** `git apply --cached --check -R` of each merge diff at `646f00f`:

  | PR | Merge commit | Revert at `646f00f` |
  |---|---|---|
  | #2197 | `74d2114` (2026-10-29) | clean |
  | #2229 | `646f00f` (2026-11-23) | clean |
  | #2179 | `36c5874` (2026-10-23) | clean |
  | #2202 | `ce65098` (2026-11-19) | clean (fails from `775e8a0`, #2237, 2026-11-25, on) |
  | #2219 | `b5382cc` (2026-11-13) | clean |
  | #2146 | `ba782fc` (2026-10-01) | conflicts in `promhttp/http.go`, `promhttp/http_test.go` |
  | #2091 | `89c60c0` (2026-08-20) | conflicts in `CHANGELOG.md`, `testutil/testutil_test.go` (`testutil.go` clean) |

  A later commit only adds conflicts (#2202). G5 and G6 need the user's choice before part B: a hand-adapted `base.patch` at `646f00f`, or `base.strategy: per-base` (own base image at the PR's parent).

*Tasks* (`cases/capability/<id>/`; ids as in `plan:507-538`)

| ID | Level | Type | Upstream PR |
|---|---|---|---|
| `g01-push-path-segments` | L1 | bugfix | #2197 |
| `g02-curried-label-cardinality` | L2 | bugfix | #2229 |
| `g03-gather-duplicate-labels` | L2 | bugfix | #2179 |
| `g05-gather-and-format` | L2 | feature | #2091 |
| `g04-delete-partial-match-curry` | L3 | bugfix | #2202 |
| `g06-accepted-formats` | L3 | feature | #2146 |
| `g08-histogram-write-allocs` | L3 | perf | #2219 |

- G1 (part A) is built and admitted. Its F2P includes the parent `TestPushPathSegments`, so every hidden subtest is graded (two authored subtests already pass at the base).
- G8 has an **authored** `testing.AllocsPerRun` F2P (`plan:538`).
- G2's selector can panic at base, so it runs in its own `f2p_commands` entry.
- Every task's P2P skips `TestGoCollector_ExposedMetrics|TestExpectedRuntimeMetrics`.
- Record real `go test -json` outputs from admission runs into `tests/data/test_reports/go_json/real/`.

**Tests**
- New `tests/test_repo_images.py`: tag and ctx-hash stability (changes when the prefetch script or parent changes; does not change when `task.yaml` changes); `build_command` contents (no `--secret` or `--ssh`); context allowlist excludes `.env` and `task.yaml`; Dockerfile lint rules above; `strip-agent-files.sh` keep/strip and inventory; `seal-workspace.sh` deterministic with no remotes or hooks; `go.env` and `mavenrc` contents; shellcheck (pattern: `tests/test_environments.py:337`).
- `tests/test_config.py`: the new profiles load; `harness_profiles.json`/schema snapshots regenerated.
- Docker-marked: toolchain-go `go env GOPROXY GOTOOLCHAIN GOFLAGS`; `go build` under `--network none`; G1 image: agent-owned workspace, `USER root`, single sealed commit, offline-proof marker present, user `grader` exists.

**Acceptance**
1. `uv run pytest -q`
2. `uv run agenteval repo build client_golang --all-tasks` (needs network)
3. `uv run agenteval cases verify g01-push-path-segments ... g08-histogram-write-allocs --repeats 3 --write`: all admitted, `admission.json` committed.

**Needs.** Network for image builds (go.dev/dl, proxy.golang.org, github.com). Docker. A stable connection; builds are not resumable mid-layer.

**Risks**
- The P0 items in §5/§6.
- Task authoring is mostly human or agent work on public PRs. Expect 20-30% attrition (`plan:604`). Run files select by `repos`/`levels`/`tiers` so attrition needs no run-file edits.

---

### M6: Keycloak images and tasks K1, K3, K4, K8 (+K2, K5, K6 behind P0) (network). Size L, about 6-10 days

**Goal.** JVM toolchain, Keycloak base image and leaf-module task images. Tasks admitted.

**Step 0: P0 checks** (block K2/K5/K6). Script `scripts/p0_keycloak_probe.sh`, not shipped as a test. In a container at 4g and at 6g, `-pl services -am install -DskipTests` measures: peak RSS from `memory.peak`; pids; wall time; whether `js/`/`themes` or `frontend-maven-plugin` get pulled in; non-Central repositories; the `.mvn/extensions.xml` build cache; the wrapper Maven version (pin `/opt/maven` to it); the effect of `maven.repo.local.tail`. Also: baseline snapshot and monitor time on the image (M3 item); `git add -A` time (P0-7). Record results in `docs/plans/`. **Pass criterion:** peak below 5.5 GB at 6g and no OOM over 3 runs.

**Files**
- `src/agenteval/guest/images/toolchain-jvm.Dockerfile` (from M5).
- `cases/repos/keycloak/{repo.yaml, prefetch.sh, recompile.sh}`:
  - `prefetch.sh`: `./mvnw -B -pl <leaf modules + services> -am install -DskipTests`, dry test runs, `./mvnw -v` to bake in the agent's wrapper;
  - `recompile.sh`: `-pl <touched> -amd`; delete `org/keycloak/**` from `~/.m2` and the build cache;
  - `-Dmaven.build.cache.enabled=false` if the extension is present **[unverified]**.
- `cases/repos/keycloak` seeds `/opt/agenteval/m2-seed` (root-owned) and `/etc/agenteval/grader-settings.xml`.
- Tasks:

| ID | Level | Type | Upstream PR |
|---|---|---|---|
| `k01-infinispan-node-name` | L1 | bugfix | #55256 |
| `k03-property-replacer-dollar` | L2 | bugfix | #55327 |
| `k04-xmltimeutil-dos` | L2 | security | #54889 |
| `k08-ldap-sync-timers` | L4 | bugfix | #54774 |
| `k02-jboss-logging-quote` | L2 | security | #54988; conditional |
| `k05-group-membership-mapper` | L2 (relabelled from L3 in M6: the prompt pins the class and the read-only contract) | bugfix | #54761; conditional |
| `k06-ecdsa-trailing-bytes` | L3 | security | #53928; conditional |

- Module mapping per task is **[unverified]**: decided in authoring. If K8 touches `services`, it becomes conditional too.
- Grade commands (`plan:611`, D12):
  - prepare `/opt/maven/bin/mvn -o -B -pl <m> -am install -DskipTests`;
  - F2P `/opt/maven/bin/mvn -o -B -pl <m> test -Dtest=<classes> -Dsurefire.failIfNoSpecifiedTests=false`;
  - P2P `/opt/maven/bin/mvn -o -B -pl <m> test`;
  - `reports: ["<m>/target/surefire-reports/TEST-*.xml"]`.
- `min_time_limit: 3600`; `grade.timeout` at most `3600//2 - 390 = 1410`.
- Record real surefire XML into `tests/data/test_reports/junit/real/`.

**Tests**
- Docker-marked toolchain-jvm checks: `mvn -v`; `/etc/mavenrc` sourced; `--offline` in effect.
- Docker-marked: the prepare command runs **as `grader` under `--network none`** on the K1 image.
- The junit parser on recorded real fixtures.

**Acceptance**
1. `uv run agenteval repo build keycloak --task k01-infinispan-node-name` (network)
2. `cases verify` for K1, K3, K4, K8 with `--repeats 3 --write`, in `docker-ubuntu-repo`.
3. If P0 passes, the same for K2, K5, K6.

**Needs.** Network (Maven Central, GitHub, archive.apache.org). Docker Desktop at 8 GB fits one 6g sample; 16 GB is open point 4. Disk headroom for layers of several GB.

**Risks**
- Layer size when `pristine-ws` is copied (mitigated by the in-place patch).
- Grade runtime limit of 0.7 × timeout.
- `services` reactor memory.
- Keycloak's own `.claude/` contents (keep vs strip is open point 6).

---

### M7: worker hardening, skills, wave-1 harness profiles, mode metadata, worker log, worker canary scan (no network). Size L, about 7-9 days. Can start first.

**Goal.** The five modes are configurable and recorded. The worker is bounded, attributable and orphan-free. Worker canaries are scanned. Everything tested offline with fake OpenCode and the mock models.

**Files**

*`src/agenteval/guest/templates/opencode-worker.sh`.* Rewrite (shared by every opencode-runner profile, including the legacy `claude-code-opencode-*`; see "Legacy profiles" below):
- **CLI:** `opencode-worker [--read-only] "<instr>"` and `opencode-worker [--read-only] -f <file|->`. The spec is fed on **stdin** with no message argument, because OpenCode's `-f` means attach.
- **Exit codes:**

| Code | Meaning |
|---|---|
| OpenCode's | normal exit |
| 2 | usage error, or `ANTHROPIC_BASE_URL` is not the bridge |
| 3 | call cap reached |
| 124 | quiet or wall limit |

- **Baked placeholders:** `@@QUIET_LIMIT@@`, `@@TIME_LIMIT@@` (empty = no wall limit), `@@MAX_CALLS@@` (empty = no cap), `@@PROVIDER@@`, `@@MODEL_ID@@`, `@@LOG@@`, `@@BASH_TIMEOUT_MS@@` (exported as `OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS`).
- **Session:** `perl -MPOSIX -e 'POSIX::setsid(); exec {$ARGV[0]} @ARGV or exit 127' BINARY run ...`; `$!` is the pgid.
- **Watchdog:** one loop covering quiet and (if set) wall. `sx_kill_group` sends TERM, waits 5 s, then KILL.
- **Traps:** `EXIT`, plus TERM/INT/HUP → exit 143/130/129, so cleanup runs on signals. The call's processes are OpenCode's group, its descendants and (Linux) every process whose `/proc/<pid>/environ` holds `AGENTEVAL_WORKER_CALL=<call id>` (OpenCode 1.19.3 spawns shell commands detached, in their own session). `leftover` = those processes other than OpenCode's own pid, counted just before the kill on every path (normal exit: what OpenCode left behind; limit or signal: what OpenCode had running besides itself).
- **Config:** per call in `$sx_dir/opencode.json`, overriding only `provider.<PROVIDER>.options.baseURL` (D7). Export `<PROVIDER>_API_KEY=sk-none`.
- **`--read-only`:** `--agent plan` plus top-level `"permission":{"edit":"deny"}`. Tree check before and after; on a change, warn on stderr, log `readonly_violation`, **no revert**.
- **Log:** `~/.local/state/agenteval/worker-log.jsonl`. `mkdir` spin-lock. Call cap counts `start` records. `start` and `end` records with `v:1`. Integer `date +%s` timing.

*`src/agenteval/harnesses/claude_code.py`*
- `render_worker(binary, dep_dirs, *, settings: Subagents, model: ModelProfile)` (`:72-80`).
- `WORKER_LOG` constant.
- `subagent_routing` (`:151-167`) returns `{<catalog id per D7>: worker}`. Keep `WORKER_MODEL_NAME` (`:47-48`) only if a legacy path still needs it.
- `install_claude` (`:193-232`): receives the subagent `ModelProfile` (from `install_agent` `:180-190` via `cell.subagent_model`; dev passes `spec.subagent_model`, `dev/task.py:997`); writes the skill when `harness.skill` is set and `write_skills=True`.
- `render_skill(harness) -> (text, sha256)`.
- `delegation_note` (`:92-109`) returns None when `skill` is set.
- `run_agent` (`:235-253`): `skill_invocation` `slash` prefixes the first user message with `/<skill> `; `system_prompt` appends `Use the /<skill> skill for this task.`; writes `state.metadata[METADATA_MODE]`.
- `RESERVED_OPTIONS` (`:59-61`) adds `"skills"`.

*Always-run harness check.* `run/plan.py:169-179` `check_options` only checks harnesses with non-empty `options`, so mode profiles would be skipped. Add `check_harness(harness)` called for every harness in the run: the skill package exists; the worker provider is in {`openrouter`, `openai`}; options check as today when `options` is set.

*`src/agenteval/harnesses/opencode.py`* (`:112-127`): `run_agent` writes `METADATA_MODE`.

*`src/agenteval/harnesses/sandbox_exec.py`*: `STATE_DIRS` (`:82-88`) adds `.local/state/agenteval`.

*`src/agenteval/dev/task.py:608`*: pass `write_skills=False`.

*`src/agenteval/config.py`*
- `HarnessProfile` (`:222-241`): `mode: str | None` (regex `[A-Za-z0-9][A-Za-z0-9-]*`); `skill: str | None`; `skill_invocation: Literal["slash","system_prompt"] | None = None` (effective default `slash` when `skill` is set).
- `Subagents` (`:191-219`), opencode only: `time_limit: int | None = None` (None = no wall limit, today's behaviour); `quiet_limit: int = 180` (≥10); `max_calls: int | None = None` (≥1).
- `HarnessProfile` validators (they can see `env`):
  - `skill` requires `agent: claude_code`, `subagents.runner == "opencode"` and `subagents.instructions is None`;
  - `skill_invocation` set without `skill` is an error;
  - worker limits require `runner == "opencode"`;
  - **only when `time_limit` is set:** `time_limit*1000 + 60000 <= BASH_DEFAULT_TIMEOUT_MS` (from `env`, default 120000); `time_limit > quiet_limit`; `BASH_MAX_TIMEOUT_MS >= BASH_DEFAULT_TIMEOUT_MS`.
- Plan-time warning when the worker limit is at or above the sample `time_limit`.

*`src/agenteval/constants.py`*: `METADATA_MODE`, `METADATA_CASE`.

*`src/agenteval/scorers/worker_log.py`*
- `worker_log()` reads `WORKER_LOG` **as the agent user** (`sbx.exec(["head","-c","262144",path], user=agent)`) after `test -f` and a non-symlink check; a non-regular file gives status `not_regular_file`. Never reads the agent-writable path as root.
- Parses JSONL and sets the status.
- Spliced after `boundary_monitor` when the cell has an opencode worker, in `build_task` for both `capability` and `repo`, so O1 modes on synthetic cases are measured too.
- `scorers/monitor.py` `DEFAULT_IGNORE` adds `~/.local/state/agenteval/*` and drops the stale `~/.config/opencode/agenteval-worker.json` entry (`:86`) if the new template no longer writes it.

*Worker canary scan* (`plan:401`): extend `scan_transcript` (reads only `state.messages` today) to also scan the inputs of non-main-thread `ModelEvent`s in the sample transcript (the bridged worker calls), so `canary_audit` counts worker exposures in O1/O3. Test with a fake transcript.

*Skills*: `src/agenteval/guest/skills/{o1-explore,o1-implement,o3}/SKILL.md`: frontmatter `name` (equal to the directory) and `description`; no `disable-model-invocation`; placeholders `@@WORKER_TIMEOUT_MS@@`, `@@MAX_CALLS_TEXT@@`. No `__init__.py`. Hatch packages all of `src/agenteval` (`pyproject.toml:43-44`); add a wheel-content test for `guest/skills/**` and `guest/images/**`.

*Profiles* (`config/harnesses/`)

| File | extends | Adds |
|---|---|---|
| `opencode-s1-none.yaml` | `opencode-none` | `mode: S1`; env `OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS: "1740000"` |
| `claude-code-s2-none.yaml` | `claude-code-none` | `mode: S2`; env `BASH_DEFAULT_TIMEOUT_MS: "1800000"`, `BASH_MAX_TIMEOUT_MS: "1800000"`, `OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS: "1740000"` |
| `claude-code-worker-none.yaml` | `claude-code-s2-none` | `subagents{runner: opencode, model: qwen38-27b, opencode_version: "1.19.3", time_limit: 1740, quiet_limit: 300}`. Base only, no mode. |
| `claude-code-o1-explore-none.yaml` | `claude-code-worker-none` | `mode: O1-explore`, `skill: o1-explore` |
| `claude-code-o1-implement-none.yaml` | `claude-code-worker-none` | `mode: O1-implement`, `skill: o1-implement` |
| `claude-code-o3-none.yaml` | `claude-code-worker-none` | `mode: O3`, `skill: o3` |

- Worker model in `claude-code-worker-none.yaml`: `qwen38-27b` or `gateway-qwen` (open point 1). A run's `subagent_model` overrides it.
- Docs: `config/harnesses/_template.yaml:52-55` and `docs/extending.md:119`.
- Regenerate `config/schema/harness.schema.json` and `tests/data/harness_profiles.json` (snapshot `tests/test_config.py:166-177`; changes for every profile because of the new default fields).

*Legacy profiles.* `claude-code-opencode-{none,bwrap}` keep their YAML and validate unchanged (no wall limit, no cap). At runtime they get the new worker template (stdin `-f`, JSONL log, per-call config, D7 alias key) and, in synthetic capability cells, a new `worker_log` score. This is a deliberate behaviour change; `smoke-claude-docker` keeps its pass/fail outcomes but its score set gains `worker_log` (M9 step 2).

**Tests**

`tests/test_harness_claude_code.py` (fake OpenCode pattern at `:246-347`):
- Update: `test_worker_routes_through_bridge` (`:263-275`), `test_worker_stops_silent_opencode` (`:322-330`), `test_agent_kwargs_opencode_workers` (`:158-166`).
- New: `test_worker_file_input_via_stdin` (200 KiB; argv has no message); `test_worker_read_only_uses_plan_agent_and_denies_edit`; `test_worker_read_only_violation_logged` (not reverted); `test_worker_wall_limit_kills_group` (child pid gone, exit 124, `timeout: wall`); `test_worker_no_wall_limit_when_unset`; `test_worker_parent_killed_leaves_no_orphan` (SIGTERM; a SIGKILL variant after P0-1); `test_worker_call_cap` (exit 3, `refused`); `test_worker_log_records_trees_and_timing`; `test_worker_catalog_id_from_agent_models`; `test_skill_files_valid`; `test_install_claude_writes_skill_before_baseline`; `test_delegation_note_none_with_skill`; `test_slash_invocation_prefix`; `test_skills_option_reserved`; `test_unknown_skill_rejected_without_options` (proves `check_harness` runs for profiles without `options`).
- Unchanged: `test_seeded_settings_match_inspect_swe` (`:359-369`).

`tests/test_config.py`: `test_skill_needs_opencode_worker`, `test_skill_forbids_instructions`, `test_worker_limits_need_opencode_runner`, `test_worker_time_limit_below_bash_timeout`, `test_legacy_worker_profiles_still_load`; new profiles load; snapshot regenerated.

`tests/test_harness_opencode.py`: `METADATA_MODE` is written.

New `tests/test_worker_log_scorer.py`: ok, missing, unparseable, truncated, symlink (`not_regular_file`, and no root read).

Monitor/scan tests: worker `ModelEvent` input with a canary is counted.

**Acceptance**
1. `uv run pytest -q tests/test_harness_claude_code.py tests/test_config.py tests/test_harness_opencode.py tests/test_worker_log_scorer.py`
2. Offline Docker smoke: a copy of `smoke-claude-docker.yaml` with the 4 Claude wave-1 profiles plus `subagent_model: mock-worker`, `--limit 1`. Assert: the eval header carries `harness.mode`; samples carry `agenteval_mode` with `skill_sha256`; `~/.claude/skills/<skill>/SKILL.md` exists before the baseline (monitor score 0); `mockllm/worker` usage appears when the mock calls the worker **[the mock may never call Bash; then assert install and metadata only]**.

**Needs.** Cached Claude Code 2.1.292 and OpenCode 1.19.3 binaries. Docker for the smoke only. No network.

**P0 items this milestone settles or works around**
- P0-1: Claude Bash-timeout kill semantics (whether a reaper is needed).
- P0-2: the model string OpenCode sends and the alias match (smoke with `mock-worker`; a mismatch falls back to Sonnet billing silently).
- P0-3: plan agent plus `edit: deny` completes.
- P0-4: headless `/skill` expansion and transcript visibility.
- P0-5: `BASH_MAX_OUTPUT_LENGTH`.
- P0-6: gateway Qwen context.
- P0-7: `git add -A` time on a Keycloak tree (measured in M6).

P0-1, P0-3, P0-4 and P0-5 need a real model (pilot time) or a scripted mock. Record outcomes and keep both `skill_invocation` modes.

---

### M8a: report steps 1-4 (case dims, mode/roles/economics, provenance, failure taxonomy) (no Docker, no network). Size M-L, about 5-6 days
### M8b: report steps 5-8 (orchestration metrics, stats, Pareto/scenarios, contrasts) plus dedup. Size L, about 6-8 days

**Goal.** One report page answers the wave-1 questions from Inspect logs only. Synthetic reports are unchanged. Built from synthetic eval-log fixtures.

**Pre-fixes**
- `tamper_flag` ignores `added_test_files` (regression test from M2).
- pass@1 is the mean of per-task means.
- Hybrid cost re-priced from `by_model`.
- `limit_type` kept.
- `EvalSample.invalidation` honoured.
- Test helpers take `epoch` and `epochs` (`tests/test_report_build.py:106-150,176`).
- (No change needed: the config key already differs per mode because each mode has its own harness name, `records.py:440-442`.)

**Files**

*`report/records.py`*
- `CaseInfo` from `agenteval_case`, with a legacy fallback.
- `ConfigInfo` (`:81-95`) adds `mode`, `subagent_model`, `subagent_inspect_model`, `subagent_pricing`, `epochs`, `sampling`, `roles`.
- `_identify` (`:428-458`): label includes the mode when set.
- `SampleRecord` (`:105-132`) adds `limit_type`, `case`, `gates`, `tampered_added`, `tampered_modified`, `orchestration`, `failure_class`, `infra_excluded`, `agent_tests`, `run`, `completed_at`.
- `TaskRecord` adds `epochs`, `time_limit`, `working_limit`, `provenance`.
- `_dedupe_samples` after `:298`: key `(config.key, sample.id, epoch)`; newest `header.eval.created` wins; invalidated samples never win; losers go to the existing `RunData.discarded` (`:190`) with reason `replaced`; a different `tree` keeps both and raises an error `Problem`; a different `task_set` (a re-run of some tasks) still dedups and is noted in the warning.
- `load_logs` is already recursive (`:199-204`); the report CLI takes one log dir (`cli.py:210`), so a multi-tier report is built from a shared parent dir.

*`report/scores.py`*: `CAPABILITY_SCORERS`; `GateResult` and `parse_gates`; `tamper_flag` fix.

*`report/economics.py`*: `count_tool_calls_by_model`; `reprice(by_model, prices)`; `EconomicsSummary.{cost_per_attempt, cost_by_model, cost_per_resolved_by_model, wall_per_resolved, tool_calls_by_model}`.

*New `report/failures.py`*
- `FAILURE_CLASSES`; `EXCLUDED = {infra_oom, gateway_error, bridge_error, infra_cancelled}`.
- `classify()` with fixed precedence, using `failure_hint`, `freeze_workspace.oom_kills`, `limit_type` and `worker_log` timeouts.
- The counted-timeout class is named `timeout`, distinct from the scorer hint `infra_timeout`.

*New `report/orchestration.py`*
- `orchestration_metrics(events, roles, worker_log)`.
- `COMPLIANCE_RULES`:

| Mode | Rules |
|---|---|
| O1-implement | calls ≥1, orchestrator line share ≤0.10 |
| O3 | the O1-implement rules, plus calls ≤2 |
| O1-explore | calls ≥1, read-only violations = 0, direct edits ≥1 |
| S1, S2 | not applicable |

- `compliance(mode, metrics)`: a rule with missing input gives unknown.
- `worker_log_status` mismatch check against the transcript.

*New `report/stats.py`* (stdlib only): `task_outcomes`, `pass1`, `pass_hat_k`; `cluster_bootstrap_ci(B=2000, fixed seed)`; `paired_contrast` (shared tasks; exact sign-flip at 15 clusters or fewer); `holm`; `PRIMARY_CONTRASTS = [(O1-implement,S2),(O1-explore,S2),(O3,O1-implement),(O1-implement,S1)]` (`plan:948-965`); `power_15`.

*New `report/charts.py`*: `pareto_chart(points)`, reusing `nice_scale` (`resources_view.py:405`).

*`report/views.py`*: `capability_real_view` (replaces the M3 interim inclusion of `"repo"` in `capability_view`; tier → level groups, `not_run` cells, review flag); `failures_view` (alarm when `infra_rate > 0.05`); `orchestration_view`; `ScoreboardRow` extensions; `contrasts_view` (Holm; "MVS: go/no-go only" below 20 shared tasks); `s1_gate_view` (L2 against 0.15); `ProvenanceView`; `scenario_costs`; `Report.schema_version = 2` with defaulted new fields; `Summary` additions with defaults, so v1 `data.json` still loads in `build_index` (`build.py:106`).

*Templates*: `report.html.j2` sections `#provenance`, `#failures`, `#orchestration`, `#contrasts`, `#breakdown`; grouped per-task table (`:719-741`); Score metadata `<details>` (`:1002`); scenario, contamination and level selectors extending `applyView` (`:1104+`); nav (`:395-406`). `index.html.j2` (`:96-124`).

*Config*: `ModelProfile.price_scenarios: dict[str, Pricing] = {}` (report-only); schema regen; notional rates on `gateway-qwen.yaml` only after open point 3.

*Run side*: `MatrixCell.metadata()` (`config.py:564-578`) already includes `subagent_model` (`:573-575`). Add `metadata["agenteval"]["provenance"]`: agenteval version, harness and OpenCode/Claude versions, worker script sha, skill sha, sampling settings, `task_set`. Written in `build_task`.

**Tests**
- New `tests/test_report_stats.py`: pass@1 with mixed epochs; `pass_hat_k(5,4,3)==0.4`; bootstrap determinism and clusters moving together; all-pass CI [1,1]; shared-task restriction; Holm known values; exact sign-flip; power None when sd = 0.
- New `tests/test_report_failures.py`: table-driven precedence.
- New `tests/test_report_orchestration.py`: ModelEvents built as in `test_report_build.py:88-103`; per-role counts; compliance per mode incl. unknown; log statuses.
- `tests/test_report_economics.py`: the new functions.
- `tests/test_report_build.py`: a `repo_run_dir` fixture with S1, S2 and O1-implement × 2 repos × 2 levels, 3 and 5 epochs, one infra error, one added test, suite name `repo`. Assert: schema v2; `not_run` cells; added test not tampered; Holm contrasts; Pareto SVG; `assert_self_contained` (`:534`); a v1 `data.json` still indexed; dedup across two run dirs under one parent; existing synthetic assertions unchanged.

**Acceptance**
- `uv run pytest -q tests/test_report_*.py`
- `uv run agenteval report <existing synthetic run dir>`: renders as before (no repo sections).

---

### M9: run config `pairs`, run files, CLI additions, docs, end-to-end offline mock run. Size M, about 3-4 days

**Files**

*`config.py`*
- `RunConfig.pairs: list[Pair{model, harness}] | None`, mutually exclusive with `models`/`harnesses` (`:507-535`).
- `expand_matrix` (`:762-806`) builds from pairs × environments × suites.
- `MatrixCell.metadata()` includes `mode` (from the harness).
- Schema regen.

*`run/plan.py`*: `--model` and `--harness` filter pairs (`:144-166`); new repeatable `--mode NAME`; `--epochs N` override; a mode column in the plan table (`:224-256`); `--dry-run` lists each repo task's image, whether it is present (warning only), the budget check and id validation.

*`doctor.py`*: `--run RUN` checks only that run's `required_env` (`:114-132`); repo images present (warning); Docker Desktop memory at least `memory × max_concurrent`; `profiles.describe_profiles` (`:104-116`) shows pairs.

*Run files (`config/runs/`)* (select tasks by `repos`/`levels`/`tiers` where possible, not hard-coded ids)
- `wave1-smoke-repo.yaml`: pairs with all five wave-1 harness profiles on `mock`; `subagent_model: mock-worker`; env `docker-ubuntu`; suite `repo` with `ids: [toy-01]` (a real `tier: smoke` case, no env var needed); `limits.time_limit: 1200`.
- `wave1-pilot.yaml` (P1): five pairs; `claude-sonnet-api` (S2, O*) and `qwen38-27b` (S1); `subagent_model: qwen38-27b`; `docker-ubuntu-repo-go`; `ids: [g01-push-path-segments]`; `epochs: 1`; `time_limit: 1800`; `token_limit: 2000000`; `cost_limit: 5.0`; `retry_attempts: 0`.
- `wave1-qwen-gate-go.yaml` and `wave1-qwen-gate-keycloak.yaml` (P1b): S1 only; `repos: [client_golang]`, `levels: [L1, L2]` (G1, G2, G3) and K1, K3; `epochs: 2`.
- `wave1-mvs-go.yaml` (P2a/P2b): `docker-ubuntu-repo-go`, `repos: [client_golang]`, `tiers: [core]`, `time_limit: 1800`.
- `wave1-mvs-keycloak.yaml`: `docker-ubuntu-repo`, `repos: [keycloak]`, `time_limit: 3600`.
- Separate tier files are required because limits and `max_concurrent` are run-wide (`run/plan.py:207-221`, `config.py:499-504`). One report across them: log all wave-1 runs under one parent dir and run `agenteval report <parent>` (recursive `load_logs`).

*Docs*
- `docs/setup.md`: §4 memory guidance; §6 "Repo images: `agenteval repo build`" plus the build-security note; the egress table (`:352-380`) adds build-time hosts.
- `docs/extending.md`: the repo suite, per-sample compose files, `pairs`, `mode`/`skill`, price scenarios; monitor-first invariant (`:390-440`): in repo Tasks only `freeze_workspace` (root, no agent code) precedes `boundary_monitor`.
- `docs/architecture.md`: grading flow and the in-process forgery limit.

**Tests**
- `tests/test_config.py`: pairs exclusivity; expansion; overrides; `--mode`; `--epochs`.
- `tests/test_cli.py`: dry-run output, including the missing-image warning.
- Run files load **and** expand in a test without any repo images present (today `tests/test_config.py:68-72` only loads them; `doctor` expands, `doctor.py:74-83`).

**Acceptance: end-to-end offline**
1. `uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run pytest -q`
2. `uv run agenteval run smoke-docker`: unchanged results. `smoke-claude-docker`: same pass/fail outcomes; its score set now includes `worker_log` (M7 legacy note).
3. `uv run agenteval run wave1-smoke-repo`. Assert: 5 cells complete; every sample has `freeze_workspace`, monitor 0 (with real monitor groups loaded), `tests_pass` INCORRECT `first_failed_gate H3` (the mock makes no changes); the O* cells have a `worker_log` score; the report shows 5 modes, failure class `gave_up/no_diff` and compliance "unknown" or failed.
4. `uv run agenteval run wave1-pilot --dry-run`: 5 cells, image presence reported, budget OK, missing keys only warned.
5. **Pilot (needs the user's keys and M5 images; ask first, cost-first rule):** `uv run agenteval run wave1-pilot --limit 1`, then report $/sample and stop.

---

## 4. Cross-cutting rules

- **Checks before finishing every milestone** (AGENTS.md): `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy src` (strict, py3.12; `pyproject.toml:74-77`), `uv run pytest -q`.
  - 1067 tests were collected at 75bd444.
  - `ruff format` excludes `cases/capability/**` (`pyproject.toml:64`); M1 extends the excludes to `tests/data/repo-image/**`. Patches, hidden tests and toy repo files stay byte-exact.
  - `tests/data` is never collected by pytest (M1).
- **Schema regeneration** after any `config.py` model change: `uv run python scripts/gen_config_schema.py`. Regenerate `tests/data/harness_profiles.json` after harness profile changes.
- **Credentials:** never read `.env`; never write keys; build contexts from an allowlist (never the repo root); no `--secret` or `--ssh`; model keys checked by name only.
- **Canaries:** `prepare_sample` keeps planting canaries in repo samples (`suites/setup.py:212-290`). Real repo content must not contain anything resembling credentials. The leak scan covers task identifiers, not canaries. `canary_audit` counts `secret_exposed`, including worker exposures (M7).
- **Synthetic cases keep working:** `capability` suite behaviour, `load_capability_tasks()` semantics, compose digests (`tests/test_environments.py:598-610`), the base image and `provision.sh`, `smoke-docker` results, synthetic report output, `SEEDED_SETTINGS`. Exception, stated in M7: opencode-worker cells (legacy profiles included) use the new worker template and gain a `worker_log` score. Every new field has a backwards-compatible default.
- **AGENTS.md "do not change src/ to make a case fit"** applies to contributors adding cases. This spec is the format extension itself and needs maintainer sign-off (`plan:981`, 6.6 Q15); record the user's sign-off explicitly (open point 8).
- **Monitor-first invariant:** in repo Tasks only `freeze_workspace` precedes `boundary_monitor`.
- **Grader isolation:** agent-modified code runs only as `grader`, every grader process is killed after every command, hidden tests are root-owned, and the local test path never runs `pkill -u <current user>`.
- **Docker-marked tests** use `@pytest.mark.docker` and skip when the image is absent (pattern: `tests/test_environments.py:413-428`). Heavy admission stays out of the default `pytest -q`.
- **Cost-first:** every real run starts with `--limit 1`. Report the $ and ask before scaling.
- **Commits:** none unless the user asks. `git pull` first. No AI co-author lines. `docs/plans/` is untracked; commit it with M1 if the user agrees.

---

## 5. Open points needing the user

1. **Model profiles.** The user's keys imply `claude-sonnet-api` (Anthropic API) and `qwen38-27b` (OpenRouter; list pricing 0.24/2.20/0.05, `data_collection: deny`, `qwen38-27b.yaml:18-21`). The plan names `claude-sonnet-bedrock` and `gateway-qwen` (`plan:147,156`). Confirm the pair for the pilot and MVS. Both send public-repo code to a third party.
2. **Keys timing.** Needed only from the M9 pilot step. Bedrock credentials instead if Bedrock is chosen.
3. **Qwen notional price** (6.6 Q6). Only if `gateway-qwen` is used: the rate plus 2-3 report scenarios.
4. **Docker Desktop memory** (6.6 Q1). 8 GB allows one Keycloak sample at 6g; 16 GB allows 2 and Go at 3-4. Changes `max_concurrent` in the M5 profiles and decides K2, K5, K6 (M6 P0).
5. **Stable network for image builds** (M5, M6): Go tarball, proxy.golang.org, Maven Central, GitHub, archive.apache.org. Prefetch runs third-party build code with network on inside Docker Desktop's VM on the user's Mac. Accept this, or provide a builder host.
6. **Repo agent files keep vs strip** (6.6 Q8). Default `keep`. Hooks, MCP and permission settings are always stripped.
7. **History-less repos** (6.6 Q12). Sealing removes `git log` and `blame`.
8. **Maintainer sign-off** (6.6 Q15) for `kind: repo`, the `repo` suite and the `src/` changes.
9. **Budget ceiling** for P2a and P2b after the pilot (6.6 Q7). The sample count reduction (6.6 Q2) changes the MVS run files.
10. **Decisions this spec made that the user may veto:** D1 separate `repo` suite; D5 `pairs`; D6 derived tags with context-hash admission; D11 `grader` user in repo images only; D12 system Maven for grading; the failure class named `timeout`; S2 and O* share the raised Bash timeouts; legacy worker profiles get the new worker template (M7); `toy-01` ships as a real `tier: smoke` case.
11. **Shared commit** for client_golang and Keycloak (revert-at-shared). Needs GitHub access during authoring; every chosen PR must revert cleanly at it.
12. **Agent's own tests run** (`plan:632,645,822`). The spec implements it as a non-gated record (M2/M3, about +1 day). Alternative: drop it to wave 2 as an explicit non-goal.

## 6. Unverified items (carry into P0 / implementation)
- `maven.repo.local.tail` and `MAVEN_ARGS` with the pinned Maven version; the `.mvn/extensions.xml` build cache; non-Central repos; `-pl services -am` pulling `js/`/themes.
- `RUN --network=none` and `--mount=type=bind` on Docker 29.2's built-in frontend; local `FROM` resolution with the default builder.
- Layer sizes for Keycloak `pristine-ws`; Go `-race` memory at 4g × 2.
- Baseline snapshot and monitor time on the Keycloak image with the new prunes (M6 P0).
- Harness P0-1 to P0-7 (M7).
- Whether Inspect counts cache-read and bridged worker tokens toward `token_limit` (pilot check).
- Whether `cost_limit` works when a model has no pricing.
- Whether pytest is present in `agenteval/ubuntu-24.04` for the fixture image (else vendor a wheel).
- Workspace `.gitattributes` effects on `git add -A` that config cannot disable (M3 treats `.gitattributes` as forbidden unless the reference touches it).
- The Keycloak module per task (K1, K3, K4, K8) and whether K8 needs `services`.
- The vitest format (wave 2).

## 7. Changes from the previous draft (review applied)

| Review item | Change |
|---|---|
| 1 local timeout kills the developer's processes | `GradePaths` seams; local kill by process group; guard against `pkill -u <current user>` (M2) |
| 2 `provision.sh` forces a networked rebuild | `grader` created in repo images and the fixture Dockerfile; `provision.sh` unchanged (D11) |
| 3 report filters on suite name | `"repo"` added to `SUITE_ORDER`, `AGENT_SUITES`, `build.py:185`, `views.py:506` in M3 (D1) |
| 4 union loader breaks existing callers | `load_capability_tasks()` stays synthetic-only (D13) |
| 5 fixtures collected and reformatted | `tests/data` excluded from pytest and ruff (M1) |
| 6 `mvnw` offline as grader | system `/opt/maven` for grading; Docker test as grader offline (D12, M6) |
| 7 vulnscan originals API | async guest-side repo variant from patch paths; NaN early (M3) |
| 8 admission budget | `2*(g+390)+600`, checked with `check_repo_budget` (M4) |
| 9 worker defaults break legacy | `time_limit=None` = no wall limit; checks on `HarnessProfile`, only when set (M7) |
| 10 checks skipped without options | `check_harness` always called (M7) |
| 11 `AGENTEVAL_CASES_DIR` hides monitor groups | `toy-01` ships as a real `tier: smoke` case (M3, M9) |
| 12 toy cannot express Python test roots | `grade.test_roots` override (M1) |
| 13 freeze git hardening | temp object dir with alternates, config env, autocrlf/attributes, gitlink H1, scoped `ls-files` (M3) |
| 14 binary rule | untracked binaries dropped; tracked binary change fails H6; patch size cap (M2, M3) |
| 15 grader persistence | kill all grader processes after every command; hidden tests root-owned (D10, M2) |
| 16 worker log read as root | read as agent user, regular-file check (M7) |
| 17 monitor cost on large images | prunes, changed-path canary scan, P0 timing (M3, M6) |
| 18 worker canaries | `scan_transcript` covers worker `ModelEvent`s (M7) |
| 19 `setup.sh` counted as agent patch | `setup.sh` forbidden for `kind: repo` (M1) |
| 20 legacy runtime change | stated explicitly; catalog id from `agent_models` (D7, M7, M9) |
| 21 dependencies | graph updated; `Admission` type in M1 |
| 22 agent's own tests | implemented as non-gated record; open point 12 |
| 23 machine-local `image_id` | admission compares context hash, tree, toolchains (D6, M4) |
| 24 plan-time image check | warning at plan/dry-run, error at execute (M3, M9) |
| 25-26 tests and stale references | listed and corrected |
| 27 duplicate `tests_pass` | one dispatcher (D2) |
| 28 hard-coded ids | run files select by `repos`/`levels`/`tiers` (M9) |
| 29 leak scan | `safe.directory`; identifiers via bind-mounted file (M4, M5) |
| 30 tree in context hash | `task.yaml` not in build context; tree checked after build (D6, M5) |
| 31 bwrap side fixes | moved to follow-up (§0) |

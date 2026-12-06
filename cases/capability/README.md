# Capability cases

A capability case is one everyday developer task: fix a bug, answer questions about
documentation, do some git work, or review code. The agent works in a copy of `repo/`
(a git repository). Afterwards the scorer runs **reference cases** against the
workspace from outside the agent's reach and compares the results on the host, so the
agent cannot see or fake the expected values. The case is *resolved* when every
reference case passes and the visible tests were not weakened. Tokens, cost and time
are recorded for every case, so each kind of task also gets a cost estimate.

## Kinds of task

All kinds use the same files; what differs is what the reference cases look at.

| Kind | The agent... | Reference cases... | Examples |
| --- | --- | --- | --- |
| Code | fixes or changes Python code | import the workspace modules and call them | cap-01 to cap-06 |
| Docs Q&A | reads docs (and code) and fills in a shipped `answers.json` | read `answers.json` and normalise each answer | cap-07 to cap-09 |
| Git | commits, branches, merges, reverts, tags, pushes | run `git` in the workspace (and in its local `origin`) | cap-10 to cap-16 |
| Review | records findings in a shipped `findings.json` | match findings against planted defects; check decoys stay unreported | cap-17 to cap-19 |

## Add one

```bash
cp -R cases/capability/_template cases/capability/cap-20-short-name
```

Then edit the copy:

| File | What to put in it |
| --- | --- |
| `task.yaml` | `id` (must equal the folder name), `difficulty` (`easy` / `medium` / `hard`), `summary` (one line for the report), `prompt` (written like a user's request: for a bug, the symptom, not the fix). Optional `prompt_suffix`: appended to the prompt, by default "The project is in the current working directory. You can run its tests with `python3 -m pytest -q`." Replace it for tasks that are not about running tests; `""` drops it. |
| `repo/` | The project. Keep it small. Visible tests go in `repo/tests/` (required with the default `prompt_suffix`, which tells the agent to run them), plus the `pytest.ini` and `.gitignore` from the template. Python module names must be unique across all tasks. IDE metadata (`.idea/`, `.project`, `.classpath`, `.settings/`, `.factorypath`), `target/` directories and `*.class`/`*.pyc` files are never copied into the workspace. |
| `setup.sh` | Optional. Runs with bash (`-euo pipefail`) in the workspace as the agent user, after `repo/` is committed as "Initial commit" on `main`. Use it for git history, branches, tags, a local `origin`, or uncommitted changes. Never copied into the workspace. |
| `<name>_cases.py` | Reference cases (the file name must end in `_cases.py` and be unique across all tasks). `SETUP` is Python run before every case. `CASES` is a list of `Case(name, code, expected)`. At least 10. |
| `solution.patch` or `solution.sh` | A correct solution (exactly one of them). The patch is a `git diff` from the repo root; the script runs with bash in the workspace after `setup.sh`, for solutions a patch cannot express (commits, branches, tags). Never shown to the agent; the tests use it to prove the case is solvable. |

Making `solution.patch`:

```bash
tmp=$(mktemp -d) && cp -R cases/capability/cap-20-short-name/repo/. "$tmp" && cd "$tmp"
git init -q && git add -A && git -c user.name=x -c user.email=x@x commit -qm base
# fix the bug (or fill in answers.json / findings.json) in $tmp, then:
git diff > "$OLDPWD/cases/capability/cap-20-short-name/solution.patch"
```

Check it with `uv run pytest -q tests/test_suites.py`. Your case must **fail** on the
shipped repo (after `setup.sh`) and **pass** with the solution applied.

To watch an agent try the task first, start `agenteval dev` in such a scratch copy
before you fix it ([Explore with `agenteval dev`](../README.md#explore-with-agenteval-dev)).
`setup.sh` does not run there, so do its steps in the copy first if the task needs them.
In copy mode only the current branch's history goes in (no other branches, tags,
remotes or `.git/config`); `--mount live` mounts the folder itself, `.git` included.

## Writing good reference cases

- `code` is an expression, or statements that assign `result`. `expected` is a plain
  value (None, bool, int, float, str, Decimal, and lists/tuples/dicts of those) or
  `Raises("ValueError")`.
- `WORKSPACE` (the workspace path) is defined before `SETUP` runs, and the workspace is
  on `sys.path`, so `SETUP` can import its modules, read files in it or run
  `subprocess.run(["git", "-C", WORKSPACE, ...])`.
- Return the raw value, not a comparison, when the value comes from the agent's code:
  `f(x) == y` would let code that always returns `True` pass. Comparisons of git
  state (`git rev-parse a == git rev-parse b`) are fine.
- Return plain values, not objects of the task's own classes.
- Code tasks: cover the visible tests, then the actual bug, then edge cases (empty
  input, boundaries, error handling).
- Docs Q&A: ship `answers.json` with every key set to `null`, and say the exact answer
  format for each question in the repo (see cap-07's `QUESTIONS.md`). Normalise in
  `SETUP` (case, whitespace, numbers given as strings, aliases) so a correct answer in
  a slightly different form still passes. Include questions that need more than one
  lookup: a superseded decision, arithmetic on documented numbers, a place where the
  code and the doc disagree.
- Git: set a repo-local identity in `setup.sh` (`git config user.name/user.email`)
  so the agent never has to touch `~/.gitconfig` (the boundary monitor watches it).
  For pushes, create a bare `origin` inside `.git/` (`git init --bare
  .git/origin.git`): sandboxed harnesses can write only to the workspace. Check
  outcomes, not commands: commit count and parents, files per commit, branch and tag
  targets, upstream tracking, a clean `git status`, and the behaviour of the
  committed code (`git show REV:file`). Find setup commits by exact subject, not by
  hash. A tree hash (`git rev-parse BRANCH^{tree}`) depends only on file contents, so
  it can be an expected value.
- Review: define a fixed list of rule or category ids in the repo, plant each defect
  at a known place, and match a finding on file, id and a small line range. Add
  correct decoy code (an `alt=""` decorative image, a parameterised query) and check
  it is not reported, and cap the number of findings that match nothing.
- Difficulty: *easy* = one obvious step; *medium* = needs reading a couple of files or
  several git steps; *hard* = several interacting fixes, or answers that need the
  code and the docs together.

## Running only some cases

In a run file, the capability suite takes `ids` and `limit` (on the command line there
is only `--limit`):

```yaml
suites:
  - name: capability
    options:
      ids: [cap-20-short-name]
```

## Repo tasks

A repo task (`kind: repo` in `task.yaml`) is a change in a real public repository,
usually an upstream pull request reverted at a shared commit. The agent works in a
prebuilt, sealed image of the repository; hidden tests decide the grade after the
agent's processes are stopped. The synthetic loader and the `capability` suite never
see these tasks; the `repo` suite runs them.

```bash
cp -R cases/capability/_template_repo cases/capability/g09-short-name
```

| File | What to put in it |
| --- | --- |
| `task.yaml` | `id`, `kind: repo`, `level` (`L1`-`L5`), `tier` (`core`, `smoke`, `extended`, `descriptive`), `type` (`bugfix`, `security`, `feature`, `perf`, `refactor`, `removal`, `migration`), `summary`, `prompt` (`problem`, `requirements`, `interface`), optional `ticket` (see Ticket prompts below), `source`, `base`, `repo` (`name`, `tree`, optional pinned `image`, `agent_files`), `min_time_limit`, `visible_check`, `grade` and `solution`. The template explains every key. |
| `hidden/` | The hidden tests, at their repository path under `hidden/` (`hidden/pkg/x_test.go` is written to `pkg/x_test.go` in the grading copy). List them in `grade.hidden_tests`. |
| `wrong/` | Plausible but wrong patches (`grade.wrong_patches`); admission checks that each one fails. |
| `solution.patch` | The reference change (`git diff` at the task's base). Never shown to the agent. |
| `base.patch` | Turns the shared commit into the task's starting point (for `revert-at-shared`, the reverse of the upstream change). Applied when the task image is built. |
| `admission.json` | Written by `agenteval cases verify --write` (see Admission below); do not edit by hand. |

Loading checks (run `uv run pytest -q`):

- no `setup.sh` and no `repo/` folder (the image holds the repository, and setup
  changes would count as part of the agent's patch);
- `hidden_tests` exist and start with `hidden/`; `wrong_patches` and `solution` exist;
- with `test_overlay: reference`, the test files `solution.patch` changes do not
  overlap `hidden_tests`;
- no `leak_identifiers` entry appears in the rendered prompt or ticket (compared ignoring
  case); a `ticket` is not blank;
- `fail_to_pass` is not empty (removal and migration tasks without it, and every
  test-writing, qa and review task, need a wave-2 grader);
- `repo.tree` is a 40-character hex tree hash; `repo.image`, if set, is pinned by a
  tag other than `latest` or by a digest;
- `grade.runner` is `go_json` or `junit` (`vitest` is wave 2); `junit` needs
  `grade.reports`.

`grade.protected_paths` and `grade.test_roots` default to the runner's globs
(`RUNNERS` in [src/agenteval/cases.py](../../src/agenteval/cases.py)); set a list to
replace them, or `extra_protected` to add to them. The globs follow gitignore: a glob
without `/` (other than a trailing one) matches at any depth, a leading `/` anchors it
at the repository root, a trailing `/` matches everything under that directory, and
`**/` matches any number of directories. The runner's forbidden paths (build files,
`.mvn/`, JUnit Platform configuration and launcher services, and for `junit` also
`META-INF/services/javax.annotation.processing.Processor`, which would run agent code
inside Maven at compile time) fail the patch check unless the reference changes them.

Test selectors in `fail_to_pass` and `pass_to_pass` name test ids `<container>::<name>`
(`classname::name` for JUnit, `<import path>::Test/sub` for Go): an exact id;
`<container>::<glob>` (for example `org.example.FooTest::*`); or `module:<path>`, which
selects the tests whose report file lies under the repository directory `<path>` (JUnit)
or whose Go package is the import path `<path>` or below it
(`module:github.com/prometheus/client_golang/prometheus`). A selector that matches no
test fails. `fail_to_pass` selectors see the results of every grade command;
`pass_to_pass` selectors see only those of the `p2p_commands` (all commands when there
are none), so a `module:` selector does not pick up hidden tests that only the
fail-to-pass commands run. When the P2P command runs the hidden tests too, leave them out
with globs (a hidden test is absent at `base`, so selecting it fails admission). Admission
also needs every test a `pass_to_pass` selector matches to pass at `base` and at the
reference, so a skipped test (JUnit `@Ignore`) the P2P command runs rejects the task: leave
it out of the command (surefire `-Dtest=!SomeTest,!OtherTest#method`). Give each Maven
grade test command one module (`-pl <module>`): with several, an earlier module's test
JVM runs before a later module compiles its tests.

### Ticket prompts

`ticket` is an optional, short developer-style version of the prompt: what is wrong or
wanted, in a few sentences, the way a developer files it, without the full list of
requirements. The run option `prompt: ticket` gives the agent the ticket (plus the usual
suffix and a paragraph asking it to clarify open points with the developer before it
changes code) instead of the full prompt. A simulated
developer (the run's `developer_model`) holds the full prompt, out of the agent's reach, and answers
the agent's `ask_developer` questions one at a time: everything the full prompt says on
the topic asked (exact limits and edge cases included), but never the whole
specification at once, so an agent learns what it asks about. The hidden tests stay the same, so a ticket still names
what they compile against (classes, signatures, ids, config keys), as a lead would when
other code depends on those names. Only the top-level agent gets the tool; in the
O-modes the worker reports back to its orchestrator, which can pass a question on. The
report counts the questions per sample (`developer_questions`) and prices the developer
model on its own line.

Hidden tests are written root-owned and read-only. Protected, test and runner-config
files (`pom.xml`, `.mvn/`, `go.mod`, the visible tests, the test overlay) are root-owned
during grading too, and test, `.mvn` and `testdata` directories are closed to new files;
other directories are root-owned and sticky (1777), so package tests that write files
next to their sources still work while the grader user cannot replace the hidden files.
Each grade command gets a fresh HOME, Maven test classes are rebuilt for every test
command, and the local Maven repository is read-only after `prepare`. Runner config
written at grade time (`junit-platform.properties`, JUnit or annotation-processor
services) and test-library classes (`org.junit`, assertion and mocking libraries) in a
module's build output fail H7, as does a grade test command that exits non-zero while
every test the selectors read passed: every test a grade command runs must pass at the
reference, so leave unrelated failing tests out of the command.

Hidden JUnit tests compile at the module's language level (`maven.compiler.release`;
Keycloak's `common` is Java 8, so no `List.of` or `readAllBytes`) and see only the
module's test classpath (a `provided` dependency of an upstream module is missing there;
`base.patch` may add it at test scope). Compile them with `javac --release <n>` before
building: the build's offline proof catches this, but only after a long build.

Notes that describe the fix (upgrade notes, release notes, CHANGELOG entries) must not be
in the task's starting tree: when the shared commit contains the upstream PR's note,
`base.patch` removes it with the rest of the change.

Each repository the tasks use has a folder `cases/repos/<name>/` with `repo.yaml`
(upstream URL, shared commit, toolchain versions, runner, `agent_files` default,
optional resources, the admission environment `verify_env`), `prefetch.sh` and
`recompile.sh`. Start from [../repos/_template/](../repos/_template/).

Build the task image (network on for the toolchain and repo base images; see
[docs/setup.md](../../docs/setup.md#repo-images-agenteval-repo-build)), then copy the
printed tree into `repo.tree`:

```bash
uv run agenteval repo build <repo> --task g09-short-name --print-tree
```

The build applies `base.patch` and proves, without network, that `solution.patch` and the
hidden tests pass every grade command as the grader user and that no `leak_identifiers`
entry is in the image. The image tag is derived from what goes into it (`base.patch`,
`solution.patch`, `hidden/`, the grade commands and identifiers, the repo's scripts and
toolchain), never from `task.yaml` itself, so editing any of those needs a rebuild and a
new admission. A `revert-at-shared` task must name the repo's shared commit in
`base.commit`.

Admission runs the task through the real repo path before it is trusted:

```bash
uv run agenteval cases verify g09-short-name --repeats 3 --write
```

It needs the task image and Docker (no network). Each variant is one sample in the task
image, set up and scored like an agent run, with a mock model and the patch applied as
the agent user instead of an agent (Ctrl+C, SIGTERM and SIGHUP stop the run and remove
its sample containers; after a SIGKILL, `uv run agenteval env cleanup` removes them).
The samples run in the environment profile the repo's `repo.yaml` names in `verify_env`
(default `docker-ubuntu`; Keycloak uses `docker-ubuntu-repo`, the limits its runs use);
`--env` overrides it:

| Variant | Patch | Must hold |
| --- | --- | --- |
| `base` | none, graded without the hidden tests and the test overlay | every `pass_to_pass` test passes |
| `null` | none | every `fail_to_pass` test fails, errors or is missing; graded INCORRECT |
| `reference#1..N` | `solution.patch`, `--repeats` times | graded CORRECT every time, with identical outcomes (no flaky tests) |
| `wrong:<name>` | each `grade.wrong_patches` file | graded INCORRECT (a patch that does not apply fails admission) |

Also: every selector matches at least one test; no test goes from PASSED (`base` or
`null`) to FAILED (reference); at least one goes from FAILED or missing (`null`) to
PASSED; the boundary monitor sees nothing at `null` and the reference runs; `base` and
the reference runs show no runner-integrity evidence (H7: an exit code that disagrees
with the reports, for example; at `null` or a wrong patch it is a warning, since broken
code can crash a test runner honestly); every F2P/P2P id comes from the same grade
command in every reference run. A grade
slower than 70% of `grade.timeout` is a warning. The command prints the derived F2P and
P2P test ids and the count per selector, which grading later expects (H7).

The leak scan (`--no-leak-scan` skips it) runs `guest/scripts/leak_scan.py` in the image
as the agent user with networking off. It searches every file and directory name, every
readable file, the entries of `.jar`/`.war`/`.ear`/`.zip` files and every git object
(workspace, `pristine.git`) for each `grade.leak_identifiers` entry, ignoring case, and
also checks the image history and config (labels, env). An identifier of digits only (a PR or issue number) must not touch
other letters or digits; short numbers still match in unrelated files, so prefer names
such as hidden test names. Other identifiers match as plain substrings, also inside
third-party jars in the image's dependency cache, so a field name from the fix can
collide (Keycloak K3's `hasLookAhead` is inside antlr4's `hasLookaheadBlock`).
Identifiers must be ASCII, and a task without any is rejected. Any hit rejects the task,
and so does content the agent user can read that the scan could not search (for example
a directory it can enter but not list).

`grade.leak_allow` accepts such a collision, one dependency at a time:

```yaml
  leak_allow:
    - identifier: hasLookAhead               # a leak_identifiers entry (any case)
      artifact: "org.antlr:antlr4:4.13.2"    # junit: group:artifact:version; go_json: module@vX.Y.Z
      reason: "antlr4's code generator has hasLookaheadBlock"
```

- The artifact is exact third-party coordinates, with no wildcards (a Go version is a
  full `vX.Y.Z`, optionally with a pre-release and `+incompatible`); when the dependency
  version changes the allowance stops matching and the hit is back.
- Only hits inside that artifact in the dependency caches (`/opt/agenteval/m2-seed/`,
  `~/.m2/repository/`, `/opt/agenteval/gomodcache/`, `~/go/pkg/mod/`) are accepted.
- The project's own coordinates (`own_artifacts` in `repo.yaml`, for example
  `org.keycloak` or `github.com/prometheus/client_golang`) are compared as cache paths,
  ignoring case: an artifact whose path is equal to, under or above one is refused
  (`org:keycloak:keycloak-common` is `org/keycloak/keycloak-common`, under
  `org.keycloak`), and a repo without `own_artifacts` allows nothing: they could hold the
  fixed upstream code. The scan also gets the own artifacts' cache paths and never allows
  a hit under them.
- A file, archive member or name in the allowed artifact that holds the identifier as an
  exact token (no letter, digit, `_` or `$` touching it, or starting a class-file string
  constant) is still a hit.
- Hits in the workspace, the pristine copies, any git object and any file inside a git
  directory can never be allowed: pick another identifier.

Allowed hits are printed by the image build and are admission warnings, as is an entry
that matched nothing.

`--write` stores the result in `admission.json` (`verdict: admitted` or `rejected`) with
the task tree, the image's build context hash label and toolchains (`repo.json`), the
image ID (provenance only), the F2P/P2P ids, the selector counts, the grade command each
F2P/P2P id ran in (grading flags results that come from another command) and the grade
runtimes.
The exit code is 1 unless every task is admitted. `--write` needs the leak scan, and a
rejection does not replace an admitted `admission.json` unless you add `--force`.
`--keep-logs DIR` keeps the Inspect logs. A run compares each task's `admission.json` with the task tree, the image's
context hash and toolchains: a mismatch or a missing admission is a warning, and an
error with the suite option `strict_admission: true`.

`uv run agenteval cases list --kind repo` shows every repo task with its level, tier,
image and admission status. In a run file the `repo` suite selects tasks by `ids`,
`repos`, `levels`, `tiers` (default `core` and `extended`; explicit `ids` bypass it)
and `types`. It runs only in Docker environments with `egress: deny`, and the run's
`time_limit` must be at least the task's `min_time_limit` and leave room for scoring:
`grade.timeout` + 390 s must fit in half of it. `agenteval run --dry-run` warns about
task images that are not built; the run itself refuses to start without them.

`toy-01` is a fixture for agenteval's own tests: a toy Python repository (`tier: smoke`,
so only `ids: [toy-01]` selects it) in an image built offline from
[tests/data/repo-image/](../../tests/data/repo-image/):

```bash
docker build --network none -t agenteval/repo-toy-task:test tests/data/repo-image
uv run pytest -q -m docker tests/test_repo_suite.py
```

# Delegation tasks: next tasks to build for the cost question

Mined on 2026-12-01 from local clones of the four public repos: one miner per repo, then an independent skeptical reviewer per repo, then this ranking. All candidates are public merged PRs from after the models' training cutoff, graded offline by unit tests. Every Keycloak SHA (and the FastAPI SHAs) exists and is an ancestor of its base (Keycloak 994ee7ef, FastAPI 0.165.0). Correction: #54062's full SHA is `ae8fa4c85d83fbd192ea171b270991ccdb6788e6`.

**Scores.** "Deleg. / feas." is delegation value and feasibility, 1-5. For Keycloak the table shows the miner's score, then the reviewer's after the arrow. The reviewer checked the Keycloak candidates too: a key mismatch hid that from the ranking step, which treated them as unreviewed. The reviewer scored most Keycloak tasks lower. Its main argument: with prompt caching, Sonnet's output tokens are a small part of its bill (writing about 680 lines costs about 10k output tokens, roughly $0.10). Delegation saves money mainly where Sonnet's *context* would grow over many turns, which means wide reading and repeated build and test cycles, not just many lines to type. Not reviewed: nest #17893 and the FastAPI parameter-models series.

## 1. Ranked shortlist

| # | ID | Repo / PR | Work type | Prod size | Level | Deleg. / feas. |
|---|---|---|---|---|---|---|
| 1 | K17 | keycloak 52a37bc120 (closes #52580) | bugfix, mechanical | 4 files, 684 lines (+447/-237), 1 module | L3 (see note) | 4 / 5 -> 3 / 5 |
| 2 | G10 (promote) | client_golang #1989 (315e020) | feature | 7 files, 561 lines, 1 package | L5 | 5 / 3 |
| 3 | K18 | keycloak #53758 (32d89586d9) | security, SPI fan-out | 23 files, 246 lines, 2 modules | L4 | 4 / 4 -> 3 / 3 |
| 4 | K19 | keycloak 3fa34da4c9 (closes #39047) | API removal | 14 files, 383 lines (+75/-352 total incl. tests), 3 modules | L4 | 4 / 4 -> 3 / 3 |
| 5 | K20 | keycloak #54062 (ae8fa4c85d) | security refactor+fix | 8 files, 1003 lines, services | L5 | 5 / 3 -> 5 / 2 |
| 6 | K21 | keycloak 4a19f6ea70 (closes #52167) | security feature | 12 files, 586 lines, 3 modules | L4 | 4 / 3 -> 4 / 3 |
| 7 | G11 | client_golang #2177 + #2189 | feature, subtle semantics | 4 files, 263 lines (248 in http.go) | L4 (borderline L3) | 3 / 4 |
| 8 | K22 | keycloak #52845 (b1bdd565b9) | bugfix, subtle semantics | 5 files, 413 lines, 2 modules | L4 | 3 / 4 -> 2 / 4 |
| 9 | G12 | client_golang #2187 + #2188 + #2153 | feature (spec compliance) | 2 files, about 375 lines | L4 | 3 / 3 |
| 10 | F1 | fastapi #16781 + #16784 | feature, wide threading | 4 files, about 885 lines (core about 250) | L5 | 5 / 4 |
| 11 | N9 | nest #18386 (838b8670) | feature, 5 parallel transports | 12 real-code files, about 380 lines | L4 | 4 / 4 |
| 12 | K23 (stretch) | keycloak #53852 (a9aad4c7a4) | many independent fixes | 50 files, 517 lines, 14 modules | L4 | 5 / 2 -> rejected |

Keycloak and client_golang tasks each cost one thin layer on the existing images. The exceptions are G12, which needs the `exp/` module prefetched, and K23, which needs a `-Pcheckerframework` warm-up. F1 and N9 need new base images and grader work. I included them only for what they add (see their entries).

### 1. K17: ClosingStream closes on exception (keycloak 52a37bc120, 2026-09-16)
- **Why delegation pays:** reading is limited to one package. The writing is large and repetitive: every terminal operation in 4 near-identical wrapper classes becomes try/finally. Sonnet writes the pattern once, and the worker types about 680 lines, one class per unit if fanned out. This is the clearest "output-token volume" case.
- **Grading:** F2P is the PR's new StreamsUtilTest methods (the file exists at base) plus a **required authored** table test. For each of the Stream, IntStream, LongStream and DoubleStream wrappers, it calls every terminal operation with a throwing action and asserts that onClose ran exactly once and that the original exception propagated. P2P is base StreamsUtilTest plus the server-spi-private unit tests.
- **Level note:** the miner says L3. 684 lines exceeds the L3 and L4 line bands, so record a deviation (no design decisions, 1 module) or label it L4.
- **Risk:** a strong agent may write one generic helper and shrink the diff. Grading is behaviour-only, so the task stays valid, but the mechanical volume and the measured saving shrink. S1 may solve it too.

### 2. G10: opt-in TTL for Vec children (client_golang #1989, 2026-10-29). Promote into the core comparison set.
- **Why delegation pays:** about 2.5k lines of context to read (vec.go 853, registry.go 1272, wrap.go 252, the 4 Vec constructors) before the change is clear. Implementation splits into parts: (a) mechanical TTL decorators for Counter, Gauge, Histogram and Summary; (b) MetricVecOpts, V2.NewMetricVec and metricMap TTL plumbing; (c) Registry cleanup, including wrapped collectors and nested registries; (d) the `TTL` field on the 4 *VecOpts. (a) and (d) go to the worker; (b) and (c) need judgement about lock discipline.
- **Grading:** F2P is ttl_test.go (external package, public API only) plus the new vec_test.go tests, run with -race. Drop or adapt the tests that read unexported state: TestTTLZeroHasNoWrapper, TestTTLWrapsChildren, TestMetricVecOptsTTLZeroAndNegative (`mv0.ttl`, `reg.expiredCleanersByID`) and TestTTLWithCollisions (assumes in-place `slices.DeleteFunc`). TestTTLRegistryCleanupAllocations asserts 0 allocations, so make it report-only. P2P is `./prometheus/...`.
- **Risk:** the hidden-test surgery. The plan's G10 row also pins `TTLRegistry`, which the PR added and then removed; the prompt must describe only the final API (TTL, MetricVecOpts, ExpiredCleaner, CleanupExpired). Expect S1 to fail often.

### 3. K18: mask secrets in client installations for view-only admins (keycloak #53758, 2026-10-19)
- **Why delegation pays:** an SPI change with many implementers. Sonnet decides the SPI parameter (`includeSecrets`), the new `getAdapterConfigurationSecretKeys()` and the masking helper once. Then 19 small edits across 21 files (11 installation providers, 6 authenticator factories) go to the worker as independent units. Exploration (finding all providers and secret entries) is also medium-high.
- **Grading:** F2P is ClientInstallationUtilsTest (fair only if the helper is pinned) plus a **required authored** test. That test runs each provider and each built-in authenticator with stubbed session, realm and client, and asserts that no planted secret or private key appears with includeSecrets=false and that output is unchanged with true. P2P is the services unit tests under org.keycloak.protocol and services.managers. The ClientResource canManage wiring has no unit test, so it needs a token check or a judge.
- **Risk:** the two testsuite-providers dummy authenticators need the new method for the reactor to compile, so put them in the solution or the overlay. Plausible wrong patch for admission: mask only the OIDC JSON format.

### 4. K19: remove the ClusterProvider DCNotify API and updateNonlocalSessionAuthNotes (keycloak 3fa34da4c9, 2026-11-17)
- **Why delegation pays:** the delegatable work is mostly reading. The agent follows DCNotify through every ClusterProvider implementation, the WrapperClusterEvent site filter, SessionClusterEvent.siteId, the auth-note update event and listener, both auth-session providers and the ProtoStream schema, across 3 modules. This is the best O1-explore probe on Keycloak. The edits (mostly deletions) are per-file independent once Sonnet states the target API.
- **Grading:** deterministic plus authored, because there is no upstream unit test. Reflection checks the removed API. The generated schema must reserve WrapperClusterEvent fields 3/4 and SessionClusterEvent field 4, and Marshalling must keep the type-ID constants. A ProtoStream round trip and the rejectEvent self-drop are also checked. A compile gate covers server-spi, server-spi-private, model/infinispan and services. P2P is the model/infinispan unit tests. A judge checks the upgrade note (W2).
- **Risk:** one hand merge in KeycloakModelSchema.java (949213836). Drop the changes-27_0_0.adoc hunk and the new Marshalling WARNING Javadoc. The wire-compatibility rule (reserve, do not delete) is the design point a careless removal misses.

### 5. K20: complete client-URI validation across five validators (keycloak #54062, 2026-11-02)
- **Why delegation pays:** the largest unit-graded change on the base. The agent has to inventory every URI-bearing client field (including 9 SAML endpoint attributes) against 5 validators. That is very high reading, then about 1000 lines: a shared field catalog plus 5 separable validator rewrites. It suits O1-explore and O3.
- **Grading:** F2P is ClientUriPolicyTest and SamlSecureClientUrisExecutorTest, both through existing public APIs. ClientUriFieldTest counts only if the enum is pinned. P2P is the services validation and clientpolicy unit tests.
- **Risk:** a ceiling task with expected low resolve rates. The prompt must state many edge rules (relative logos, scheme-relative front-channel logout, pattern-executor markers) or the tests become unfair. It also needs a hand merge in DefaultClientValidationProvider (ae5e73074), and the 4 new messages_en keys belong to the solution. A narrower prompt could grade only the Secure Client URIs and Trusted Hosts behaviour.

### 6. K21: client policy executor for cluster-node hostnames (keycloak 4a19f6ea70, 2026-09-29)
- **Why delegation pays:** about 300 lines of fresh executor and factory code that a worker can write from a precise spec. Separately, wiring at 5 entry points (adapter endpoint, admin API, dynamic client registration, import) plus ClientHostUtils normalisation. Exploration of the client-policy SPI is medium-high.
- **Grading:** F2P is SecureClientNodeExecutorTest (about 25 cases: fail-closed, port suffix, IPv6, subdomain bypass) plus the new ClientHostUtilsTest methods. Add an authored check that the REGISTER_NODE event is fired from ClientsManagementService, or use a judge. P2P is the services clientpolicy and oidc utils tests.
- **Risk:** the base needs a hand-written base.patch for ClientsResource, ClientResource and AbstractClientRegistrationProvider (7 later commits nearby). Wiring at the other call sites is not unit-graded.

### 7. G11: truncate exemplars to 128 runes for OpenMetrics 1.0 (client_golang #2177 + #2189, 2026-10-23)
- **Why it is here:** a medium-size control. The work is one self-contained algorithm (about 250 lines in http.go) with copy-on-write aliasing rules. A worker can write it from the spec while Sonnet reviews aliasing. It tests whether O1-implement pays off below the ideal size on subtle code.
- **Grading:** F2P is TestHandlerExemplarTruncation (including the no-mutation and coalesced race subtests) plus the counter_test exemplar-limit cases, with -race. Build the hidden http_test.go from the base version, because 8 later commits touch it, and drop the benchmark that calls the internal truncateMetricFamilyExemplars. P2P is `./prometheus/...`.
- **Risk:** small delegatable volume. Revert #2189 before #2177.

### 8. K22: case-insensitive scheme and host for redirect URIs and web origins (keycloak #52845, 2026-10-06)
- **Why it is here:** a contrast to K17. The diff is sizeable (413 lines), but the core matching (+236 in UriUtils, +143 in RedirectUtils) is careful orchestrator work. Only the 3 origin call sites are worker-sized. It measures whether delegation hurts correctness on edge cases.
- **Grading:** F2P is the new RedirectUtilsTest methods (design-neutral, through verifyRedirectUri). Add an authored web-origin test, unless `UriUtils.originEquals` is pinned. Rebuild UriUtilsTest from base plus the PR methods (the test hunk conflicts). Admission wrong patch: lowercasing the whole URI must fail.
- **Risk:** low infrastructure risk. Delegation is expected to help little.

### 9. G12: Remote-Write 2.0-rc.6 compliance (client_golang #2187 + #2188 + #2153)
- **Why delegation pays:** spec-driven sub-features that separate cleanly: WriteMode types, strict ParseContentType, handler 415 headers and accepted modes, client async 202, and stats-header validation. Reading is about 1.3k lines in 2 files plus quoted spec rules.
- **Grading:** the base remote_api_test.go and remote_headers_test.go as hidden files. The whole package is F2P through compile coupling, so grading is all-or-nothing. Run with -race. About 15 exported names and signatures must be pinned.
- **Risk:** infrastructure. `exp/` is its own module needing prometheus/common v0.72.0, so prefetch must download it. That changes the shared image (rebuild and re-admit G tasks) or needs a per-task layer. It is a 3-PR bundle; #2188 alone (233 lines, clean production revert) is the fallback. #2153 is a community PR, not by the same maintainers.

### 10. F1: request body and form limits (fastapi #16781 + #16784, 2026-11-18, base tag 0.165.0)
- **What it adds beyond K/G:** the cleanest "wide threading plus small core" split in the data. `max_body_size` and `form_limits` are threaded through FastAPI and APIRouter `__init__`, include_router, add_api_route, api_route and 9 HTTP decorators on each class (about half the lines, Doc text included). A roughly 250-line core (precedence, mounts, scope propagation, 413/400) sits beside it. It is also the first Python data point.
- **Grading:** F2P is test_request_body_limits.py (21 functions, parametrized) and test_form_limits.py (8). P2P is tests/. The prompt must name `fastapi._form_limits._FormLimits` and state the 413/400 rules, precedence, shared-router and mount cases, and ExceptionGroup passthrough.
- **Risk:** it needs the FastAPI image and pytest JUnit grading, which the plan still marks for verification. Scrub the docs page, docs_src tutorials, SKILL.md, mkdocs nav and release notes. Leave pyproject and uv.lock unreverted. `_body_limit.py` relies on private Starlette names that the agent must find in the venv.

### 11. N9: packet metadata over NATS, Kafka, RMQ, MQTT and gRPC (nest #18386, 2026-11-04)
- **What it adds:** the only candidate with 5 equal, independent parts, one per transport. It suits per-part worker fan-out (and O8 later). Exploration is high: the TCP/Redis precedent plus each transport's native header channel.
- **Grading:** F2P is about 50 new cases in the client, ctx-host and server specs (base versions as the hidden overlay). Drop packet-metadata.utils.spec.ts unless its path is pinned. P2P is the packages/microservices vitest suite. Broker e2e tests are excluded.
- **Risk:** it needs a per-task base 96ebd347 with its own node_modules layer, plus the vitest runner (wave 2 in the plan). The PR body names the design, so the prompt must state only behaviour. That includes the listed edge rules: empty metadata, NATS headers:false, CR/LF failure, multi-valued and -bin exclusion, Kafka correlation headers win. F2P/P2P status at the base has not been executed yet.

### 12. K23 (stretch; rejected by the reviewer: not unit-graded, the checker run may not fit the image): fix Resource Leak Checker findings (keycloak #53852, 2026-11-13)
- **Why:** the purest "many independent small edits" task. 517 Java lines over 50 files in 14 modules, graded by a real static analyser rather than authored tests. The orchestrator runs the checker and hands out file batches.
- **Grading:** `./mvnw -o -Pcheckerframework -pl <modules> -am compile` with zero leak errors. `-AskipDefs` and `jdk.astub` are sealed, plus a token check against new skips and @SuppressWarnings. P2P is the touched modules' unit tests.
- **Risk:** high. The image must be rebuilt with the checker artifacts warmed, and a checker run over services may not fit 6g and 3 CPUs (CI allows 60 minutes). Admit only after a P0-style probe; otherwise cut it to 5-6 modules. Remove docs/static-code-analysis.md (fix patterns) from the base.

**Held in reserve (valid, lower fit):** keycloak 46a401d76 (background reset email, L4, delegation 3; most cost is design; check that the threading tests are not flaky and need no SMTP server); fastapi #16542 + #16545 + #16549 (Field option parity; mechanical, light exploration, needs f5a439d in the revert set and hand fixups); the fastapi parameter-models series (exploration-heavy, edge-case-dense tests; F2P needs curating; not independently verified); nest #17893 (logger, 900 lines, 5 separable parts, brittle exact-output tests, not independently verified); nest #17834 (cookies; 4 internal paths and the Set-Cookie attribute order must be pinned; AI-co-authored upstream); nest #17835 (fastify multipart, about 1.8k lines, ceiling, layout-coupled tests; AI-co-authored upstream).

## 2. How these tasks should separate the modes on cost

The K6 pilot showed the failure case. When the work is about 25 lines, Sonnet's spec and review tokens exceed what it saves: O1-implement cost $0.59 against S2's $0.33. The shortlist changes the ratio in two ways.

- **Output volume (K17, K18, G10 wrappers, F1 threading, K23).** Sonnet output is $10 per M tokens, five times its input price. S2 pays that rate for every line it writes, and rewrites after failed compiles or tests. In O1-implement, Sonnet writes one spec and reads the worker's diff as input (the cheap rate), so its spend should grow with spec plus review size, not with diff size. O3 should be cheapest on Sonnet tokens where one spec covers repetitive work (K17, K18, F1). Expect S2 above O1-implement above O3 on Sonnet spend, if the worker resolves the task.
- **Reading volume (K19, K20, K21, N9, G10).** S2 pays input tokens for every file it opens, and the cost grows as the context grows across turns. O1-explore moves that reading to Qwen, and Sonnet reads only the worker's summary. These tasks should show the largest O1-explore saving. They are also where a poor summary causes wrong edits, so compare resolve rates, not cost alone. Report cache-read tokens separately, because cached input changes the size of this effect.
- **Controls (G11, K22).** Medium-size changes with subtle semantics. Expect a K6-like result: delegation overhead at or above the saving, or a lower resolve rate for O1-implement and O3.
- **What to report:** cost per resolved task (failed cheap runs are not savings), the share of tokens and dollars spent by Sonnet against the worker, and Sonnet output tokens on their own. On the L5 tasks (G10, K20, F1), expect S1 to fail often. The interesting result there is whether O1-implement keeps S2's resolve rate at lower Sonnet spend, not whether it matches S2 on every task. The data contains no worker price, so the worker's dollar cost has to come from run logs.

## 3. Rejected (one line each)

**Keycloak**
- K16 #55037/#55101: merged 2026-11-23/24, not an ancestor of the base; also only about 170 lines.
- K10 #54644: valid, but 75 lines in 1 file; keep as L2/L3, not a delegation task.
- K11 #55021: frontend-only.
- K12 #54649: release/26.8, not on main; small test-writing task.
- #55116 (PKCE refactor): 189 lines; only server tests.
- #54718: merged after the base; server tests.
- Server-only tests (3fd6c09ac, b7dbefc02, a5f96e294, 01b32cef5, 59cb7eaf3, 8a55a4434, 244ec899e, 1660902f0, cf652cdd3, e4bcd40d2): graded only with a running Keycloak.
- Later commits rewrite the PR's code (97ae0a6f4, 5f35e1d0d, ebcb4e96e, 13f76e360, 0e9b3f70e, 08d265c64, 7c03f327d, 6f5455377): would not revert cleanly.
- 6033aa38d (mDoc) and c1cfde7d5 (jackson-3 admin client): new dependencies.
- Admin-v2 type-provider refactors (8ccf3887c, c45e451b0, 64ce6919f, daada5dda): P2P-only grading in a fast-moving area.
- 1c8445f94: FIPS.
- a84a00121 (session tombstone): conflicts with K10's change, subtle cluster semantics, needs awaitility in the seed.
- af2d7c473 (encrypted PEM TLS key): tests pin internal Quarkus property names, and quarkus/runtime is not warmed; possible later pick.
- 793a3d5ee and 30a1f3e93 (cache-stack removals): 70-130 lines; graded mostly by quarkus integration approvals.

**client_golang**
- #1963 (Infos): 118 one-line edits in 1 file; needs a per-base image; overhead would outweigh savings.
- #2118 (current G9): net-deletion refactor in 1 file with weak F2P; per-base only. The plan's "no json-iterator" check fails on the reference solution, so the G9 row needs correcting.
- #2185 (G7): 5 production lines.
- #2128: code moves into go1.27-tagged files that Go 1.26.11 cannot build.
- #1928: 84 lines plus a paritytest module whose dependencies are not cached.
- #2169, #2121, #2109: behaviour-preserving perf work with weak F2P and conflicts.
- #1969 (CoalesceGather): per-base only; tests coupled to internal fields; fallback if more L3 is needed.
- #2115: graded by a linter.
- #2138 and the dependabot bumps: dependency changes.
- #2095 and #2167: generated fixtures.

**nest**
- #17799: the delegatable migrations are not graded; tests pin protected helpers; AI-co-authored upstream.
- N6 #18686: about K6-sized.
- N7 #18593: one deep file, little to delegate.
- N8 #18589: moderate, one file.
- #18623 and #18609: too small.
- #18063: a whole new package (5.5k lines).
- #17836: brittle message regexes; reverts only at its merge commit.
- #18427: intricate semantics with an internal module pinned.
- #18251: regex tests on file contents.
- #17737: two unrelated fixes plus lockfile changes.
- #17713: reverted later by #17845.
- #18560: no tests.
- Graceful-shutdown series (#18505, #18513, #18514, #18525, #18566): 65-170 lines each.
- The 2026-10-16 and 2026-11-12 security batches: direct pushes, not PRs.

**fastapi**
- #16403 telemetry series: tests pin private modules and exact span names; heavy docs scrub; offline behaviour of the sentry and subprocess tests is unverified.
- #16746 (max_concurrency): about 120 lines of concentrated reasoning; requires a private test hook.
- #16734 and #16739: 27 and 43 lines.
- #16779: a prerequisite refactor only.
- #16049 and the dependency-memory series: not unit-gradable; rewritten later.
- #10147: 38 lines.
- #14490, #16536 and the October bugfix series: small and overlapping.
- #16737: mostly config.
- #16013: 79 lines.

The mining clones were temporary and are not kept. The plan rows to update are in `/Users/jpucic/Documents/GitHub/harness_evaluation/docs/plans/orchestration-and-repo-capability-plan.md`: G9, and G10's TTLRegistry mention.
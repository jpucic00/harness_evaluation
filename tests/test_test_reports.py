"""JUnit XML and ``go test -json`` parsing and selector matching (scorers/test_reports.py),
on the hand-written fixtures in tests/data/test_reports/."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agenteval.scorers import test_reports as tr

DATA = Path(__file__).parent / "data" / "test_reports"
PKG = "github.com/example/calc"


def junit(name: str) -> tr.TestResults:
    return tr.parse_junit_xml((DATA / "junit" / name).read_bytes(), f"reports/{name}")


def go(name: str) -> tr.GoParse:
    return tr.parse_go_test_json((DATA / "go_json" / name).read_text())


def outcomes(results: tr.TestResults) -> dict[str, str]:
    return {i: r.outcome for i, r in results.items()}


# --------------------------------------------------------------------------- junit


def test_junit_pass_fail_error_skip() -> None:
    results = junit("outcomes.xml")
    assert outcomes(results) == {
        "org.example.CalcTest::adds": "PASSED",
        "org.example.CalcTest::subtracts": "FAILED",
        "org.example.CalcTest::divides": "ERROR",
        "org.example.CalcTest::multiplies": "SKIPPED",
    }
    assert results["org.example.CalcTest::adds"].source == "reports/outcomes.xml"


def test_junit_flaky_rerun_passes_and_is_flagged() -> None:
    results = junit("flaky.xml")
    assert outcomes(results) == {
        "org.example.RetryTest::settles": "PASSED",
        "org.example.RetryTest::flakyError": "PASSED",
        "org.example.RetryTest::neverSettles": "FAILED",
    }
    assert results["org.example.RetryTest::settles"].flaky
    assert not results["org.example.RetryTest::neverSettles"].flaky


def test_junit_parameterised_names_kept() -> None:
    assert outcomes(junit("parameterised.xml")) == {
        "tests.test_calc::test_add[1-2-3]": "PASSED",
        "tests.test_calc::test_add[2-2-4]": "PASSED",
        "tests.test_calc::test_add[a]": "FAILED",
    }


def test_junit_duplicate_ids_across_files_keep_the_worst() -> None:
    merged = tr.merge_results([junit("dup_a.xml"), junit("dup_b.xml")])
    assert outcomes(merged) == {
        "org.example.DupTest::shared": "FAILED",
        "org.example.DupTest::onlyA": "PASSED",
        "org.example.DupTest::onlyB": "SKIPPED",
    }
    assert merged["org.example.DupTest::shared"].source == "reports/dup_b.xml"


@pytest.mark.parametrize("name", ["doctype.xml", "truncated.xml"])
def test_junit_rejects_doctype_and_truncated(name: str) -> None:
    with pytest.raises(tr.ReportError, match=name):
        junit(name)


def test_junit_rejects_entity_without_doctype_and_nul_bytes() -> None:
    with pytest.raises(tr.ReportError, match="entity"):
        tr.parse_junit_xml(b'<!entity x "y"><testsuite/>', "r.xml")
    with pytest.raises(tr.ReportError, match="UTF-8"):
        tr.parse_junit_xml("<testsuite/>".encode("utf-16"), "r.xml")


def test_junit_oversize_rejected() -> None:
    case = b'<testcase classname="C" name="t"/>'
    data = b"<testsuite>" + case * (tr.MAX_REPORT_BYTES // len(case) + 1) + b"</testsuite>"
    with pytest.raises(tr.ReportError, match="over"):
        tr.parse_junit_xml(data, "big.xml")
    fits = b"<testsuite>" + case + b"</testsuite>"
    assert list(tr.parse_junit_xml(fits, "ok.xml")) == ["C::t"]


# --------------------------------------------------------------------------- go test -json


def test_go_pass_fail_skip() -> None:
    parsed = go("pass_fail_skip.jsonl")
    assert outcomes(parsed.results) == {
        f"{PKG}::TestAdd": "PASSED",
        f"{PKG}::TestSub": "FAILED",
        f"{PKG}::TestDiv": "SKIPPED",
    }
    assert parsed.build_broken == frozenset() and parsed.non_json_lines == 0
    assert parsed.failed_packages == {PKG}


def test_go_package_failure_outside_tests() -> None:
    stream = "\n".join(
        [
            '{"Action":"start","Package":"x/p"}',
            '{"Action":"output","Package":"x/p","Output":"panic: init\\n"}',
            '{"Action":"fail","Package":"x/p","Elapsed":0}',
            '{"Action":"pass","Package":"x/q","Elapsed":0}',
        ]
    )
    parsed = tr.parse_go_test_json(stream)
    assert parsed.results == {} and parsed.build_broken == frozenset()
    assert parsed.failed_packages == {"x/p"}


def test_go_subtests() -> None:
    assert outcomes(go("subtests.jsonl").results) == {
        f"{PKG}::TestTable": "FAILED",
        f"{PKG}::TestTable/zero": "PASSED",
        f"{PKG}::TestTable/negative_values": "FAILED",
    }


def test_go_panic_mid_run_fails_running_tests() -> None:
    assert outcomes(go("panic.jsonl").results) == {
        f"{PKG}::TestFirst": "PASSED",
        f"{PKG}::TestPanics": "FAILED",
        f"{PKG}::TestPanics/inner": "FAILED",
    }


def test_go_build_fail() -> None:
    parsed = go("build_fail.jsonl")
    assert parsed.build_broken == {PKG}
    assert outcomes(parsed.results) == {f"{PKG}/internal/fmt::TestFormat": "PASSED"}
    legacy = tr.parse_go_test_json((DATA / "go_json" / "build_fail_legacy.txt").read_text())
    assert legacy.build_broken == {PKG} and legacy.non_json_lines == 2 and not legacy.results


def test_go_interleaved_packages() -> None:
    assert outcomes(go("interleaved.jsonl").results) == {
        f"{PKG}/a::TestShared": "PASSED",
        f"{PKG}/b::TestShared": "FAILED",
    }


def test_go_rerun_keeps_worst_and_truncated_stream_counts_bad_line() -> None:
    assert outcomes(go("rerun.jsonl").results) == {f"{PKG}::TestFlaky": "FAILED"}
    parsed = go("truncated.jsonl")
    assert outcomes(parsed.results) == {f"{PKG}::TestDone": "PASSED"}
    assert parsed.non_json_lines == 1


# --------------------------------------------------------------------------- selectors


def results_of(by_id: dict[str, tr.Outcome], source: str = "go") -> tr.TestResults:
    return {i: tr.TestResult(i, outcome, source) for i, outcome in by_id.items()}


def status(outcome: tr.SelectorOutcome) -> dict[str, str]:
    return {m.selector: m.status for m in outcome.matches}


def test_selectors_exact_glob_module_and_none() -> None:
    results = tr.merge_results(
        [
            junit("parameterised.xml"),
            go("pass_fail_skip.jsonl").results,
            go("interleaved.jsonl").results,
        ]
    )
    outcome = tr.match_selectors(
        [
            "tests.test_calc::test_add[1-2-3]",  # exact id, glob characters in it
            "tests.test_calc::test_add[a]",
            "tests.test_calc::test_add[[]1*",  # fnmatch on the name
            "tests.test_calc::*",
            f"{PKG}::TestAdd",
            f"{PKG}::TestDiv",  # skipped: an exact id must pass
            f"{PKG}::Test*",  # Add passed, Sub failed
            f"module:{PKG}/a",  # Go package by import path
            f"module:{PKG}",  # the package and its sub-packages: b failed
            "module:calc",  # a repo-relative path does not match Go import paths
            f"{PKG}::TestGone",
            "module:nope",
        ],
        results,
    )
    assert status(outcome) == {
        "tests.test_calc::test_add[1-2-3]": "PASSED",
        "tests.test_calc::test_add[a]": "FAILED",
        "tests.test_calc::test_add[[]1*": "PASSED",
        "tests.test_calc::*": "FAILED",
        f"{PKG}::TestAdd": "PASSED",
        f"{PKG}::TestDiv": "FAILED",
        f"{PKG}::Test*": "FAILED",
        f"module:{PKG}/a": "PASSED",
        f"module:{PKG}": "FAILED",
        "module:calc": "NONE",
        f"{PKG}::TestGone": "NONE",
        "module:nope": "NONE",
    }
    assert outcome.missing == ["module:calc", f"{PKG}::TestGone", "module:nope"]
    assert not outcome.all_passed
    glob = next(m for m in outcome.matches if m.selector == "tests.test_calc::test_add[[]1*")
    assert glob.ids == ("tests.test_calc::test_add[1-2-3]",)


def test_selector_glob_ignores_skips_but_needs_a_pass() -> None:
    results = results_of({"p::TestA": "PASSED", "p::TestB": "SKIPPED", "q::TestC": "SKIPPED"})
    assert status(tr.match_selectors(["p::*", "q::*"], results)) == {
        "p::*": "PASSED",
        "q::*": "FAILED",
    }


def test_selector_module_by_report_source() -> None:
    results = results_of({"org.example.A::x": "PASSED"}, "core/target/surefire-reports/A.xml")
    assert status(tr.match_selectors(["module:core", "module:cor"], results)) == {
        "module:core": "PASSED",
        "module:cor": "NONE",
    }


def test_selector_module_is_anchored_at_the_import_path() -> None:
    results = results_of(
        {
            "github.com/prometheus/client_golang/api::TestA": "PASSED",
            "github.com/prometheus/client_golang/prometheus::TestB": "PASSED",
            "github.com/prometheus/client_golang/prometheusx::TestC": "FAILED",
        }
    )
    outcome = tr.match_selectors(
        ["module:prometheus", "module:github.com/prometheus/client_golang/prometheus"], results
    )
    assert status(outcome) == {
        "module:prometheus": "NONE",
        "module:github.com/prometheus/client_golang/prometheus": "PASSED",
    }
    assert outcome.matches[1].ids == ("github.com/prometheus/client_golang/prometheus::TestB",)


def test_selector_expected_counts() -> None:
    results = results_of({"p::TestA": "PASSED", "p::TestB": "PASSED"})
    outcome = tr.match_selectors(["p::Test*"], results, {"p::Test*": 3})
    assert status(outcome) == {"p::Test*": "NONE"}
    assert outcome.matches[0].expected_count == 3
    assert tr.match_selectors(["p::Test*"], results, {"p::Test*": 2}).all_passed


# --------------------------------------------------------------------------- real go test -json


PUSH = "github.com/prometheus/client_golang/prometheus/push"
G1_F2P = [f"{PUSH}::TestPushPathSegments/{n}" for n in ("space_job", "space_grouping")]


@pytest.mark.parametrize("variant", ["null", "reference"])
def test_real_go_json_from_g1_admission(variant: str) -> None:
    """Go 1.26 output recorded in the G1 task image (null: base code; reference: the
    upstream fix), both with the hidden test file, as the grader runs the grade commands."""
    parsed = [go(f"real/g01-{variant}-{phase}.jsonl") for phase in ("f2p", "p2p")]
    assert all(p.non_json_lines == 0 and not p.build_broken for p in parsed)
    results = tr.merge_results(p.results for p in parsed)
    f2p = tr.match_selectors(G1_F2P, results)
    p2p = tr.match_selectors([f"{PUSH}::TestPushDotSegments*", f"{PUSH}::TestPush"], results)
    assert p2p.all_passed
    assert f2p.all_passed == (variant == "reference")
    if variant == "null":
        assert {m.status for m in f2p.matches} == {"FAILED"}
        assert parsed[0].failed_packages == {PUSH}
    else:
        assert not any(p.failed_packages for p in parsed)
    assert results[f"{PUSH}::TestPushPathSegments/dot_job"].outcome == "PASSED"


# --------------------------------------------------------------------------- real surefire XML


NODE_INFO = "org.keycloak.connections.infinispan.NodeInfoTest"
K1_F2P = [
    f"{NODE_INFO}::{name}"
    for name in (
        "testEmptyNodeNameIsTreatedAsAbsent",
        "testBlankNodeNameIsTreatedAsAbsent",
        "testTabNodeNameIsTreatedAsAbsent",
        "testMixedWhitespaceNodeNameIsTreatedAsAbsent",
        "testOnlyBlankNodeNamesAreReplaced",
    )
]
SUREFIRE = "model/infinispan/target/surefire-reports"


def real_junit(directory: str) -> tr.TestResults:
    files = sorted((DATA / "junit" / "real" / directory).glob("TEST-*.xml"))
    assert files
    return tr.merge_results(
        tr.parse_junit_xml(f.read_bytes(), f"{SUREFIRE}/{f.name}") for f in files
    )


@pytest.mark.parametrize("variant", ["null", "reference"])
def test_real_surefire_xml_from_k1_admission(variant: str) -> None:
    """Surefire XML (Maven 3.9.16, JUnit 4 provider) recorded in the K1 task image (null:
    base code; reference: the upstream fix), both with the hidden test class, as the
    grader runs the F2P and P2P commands."""
    f2p_results = real_junit(f"k01-{variant}-f2p")
    p2p_results = real_junit(f"k01-{variant}-p2p")
    assert set(f2p_results) == {*K1_F2P, f"{NODE_INFO}::testConfiguredNodeName"}
    assert all(r.source == f"{SUREFIRE}/TEST-{NODE_INFO}.xml" for r in f2p_results.values())
    f2p = tr.match_selectors(K1_F2P, f2p_results)
    assert f2p.all_passed == (variant == "reference")
    if variant == "null":
        assert {m.status for m in f2p.matches} == {"FAILED"}
        assert outcomes(f2p_results)[f"{NODE_INFO}::testConfiguredNodeName"] == "PASSED"
    p2p = tr.match_selectors(["module:model/infinispan"], p2p_results)
    assert p2p.all_passed and len(p2p.matches[0].ids) == 61
    assert set(outcomes(p2p_results).values()) == {"PASSED"}
    assert not any(i.startswith(f"{NODE_INFO}::") for i in p2p_results)
    jdbc = [i for i in p2p_results if i.startswith("org.keycloak.jgroups.protocol.JdbcPing2Test::")]
    assert len(jdbc) == 6  # the @Ignore'd method is left out by the P2P command


CAPABILITY = Path(__file__).parents[1] / "cases" / "capability"
# task -> (module of the flat report files, P2P module recorded whole, its test count).
# K2's reports sit in per-module subfolders; K6's come from four modules and K5's and
# K6's P2P fixtures hold a few classes only (the whole services run is about 7 MB).
REAL_KEYCLOAK: dict[str, tuple[str | None, str | None, int]] = {
    "k02-jboss-logging-quote": (None, "server-spi", 21),
    "k03-property-replacer-dollar": ("common", "common", 156),
    "k04-xmltimeutil-dos": ("saml-core", "saml-core", 144),
    "k05-group-membership-mapper": ("services", None, 0),
    "k06-ecdsa-trailing-bytes": (None, None, 0),
    "k08-ldap-sync-timers": ("model/storage-private", "model/storage-private", 10),
}


def real_keycloak(directory: str, module: str | None) -> tr.TestResults:
    root = DATA / "junit" / "real" / directory
    files = sorted(root.rglob("TEST-*.xml"))
    assert files

    def source(f: Path) -> str:
        folder = f.parent.relative_to(root).as_posix()
        owner = folder if folder != "." else module
        return f"{owner}/target/surefire-reports/{f.name}" if owner else f.name

    return tr.merge_results(tr.parse_junit_xml(f.read_bytes(), source(f)) for f in files)


@pytest.mark.parametrize("variant", ["null", "reference"])
@pytest.mark.parametrize("task", sorted(REAL_KEYCLOAK))
def test_real_surefire_xml_from_keycloak_admissions(task: str, variant: str) -> None:
    """Surefire XML recorded in each admitted Keycloak task image in the grading shape
    (grader, network none, 6g, 3 CPUs; null: base code, reference: the fix), checked
    against the ids the task's admission.json pins."""
    module, p2p_module, p2p_count = REAL_KEYCLOAK[task]
    admission = json.loads((CAPABILITY / task / "admission.json").read_text())
    f2p_ids: list[str] = admission["f2p"]
    f2p_results = real_keycloak(f"{task}-{variant}-f2p", module)
    p2p_results = real_keycloak(f"{task}-{variant}-p2p", module)
    assert set(f2p_ids) <= set(f2p_results)
    f2p = tr.match_selectors(f2p_ids, f2p_results)
    if variant == "null":
        assert {f2p_results[i].outcome for i in f2p_ids} <= {"FAILED", "ERROR"}
        assert not f2p.passed
    else:
        assert f2p.all_passed
        assert set(outcomes(f2p_results).values()) == {"PASSED"}
    assert set(outcomes(p2p_results).values()) == {"PASSED"}
    assert set(p2p_results) <= set(admission["p2p"])
    hidden = {i.partition("::")[0] for i in f2p_ids}
    assert not any(r.container in hidden for r in p2p_results.values())
    if p2p_module:
        p2p = tr.match_selectors([f"module:{p2p_module}"], p2p_results)
        assert p2p.all_passed and len(p2p.matches[0].ids) == p2p_count


def test_real_jupiter_ids_from_k3_admission() -> None:
    """The first JUnit 5 (Jupiter) fixtures: method names carry no ``()``, parameterized
    tests come out as ``method(String)[n]`` and nested classes as ``Outer$Inner``."""
    results = real_keycloak("k03-property-replacer-dollar-null-p2p", "common")
    names = [r.name for r in results.values()]
    assert not any(n.endswith("()") for n in names)
    assert any(n.endswith("(String)[1]") for n in names)
    assert any("$" in r.container for r in results.values())
    retry = [i for i in results if i.startswith("org.keycloak.common.util.RetryTest::")]
    assert len(retry) == 1  # the @Disabled method is left out by the P2P command


# --------------------------------------------------------------------------- Maven console

DOLLAR = "org.keycloak.common.util.StringPropertyReplacerDollarTest"


def console(name: str) -> tr.MavenConsole:
    return tr.parse_maven_console((DATA / "maven_console" / name).read_text())


def test_parse_maven_console_k3() -> None:
    """Maven 3.9.16 / surefire 3.5.6 console of the K3 null run (base code with the hidden
    test): the F2P command fails 4 tests, the P2P command passes 20 class lines."""
    f2p = console("k03-null-f2p.txt")
    assert f2p == tr.MavenConsole({DOLLAR: 4}, True, {DOLLAR: 0})
    p2p = console("k03-null-p2p.txt")
    assert not p2p.test_failures
    assert len(p2p.class_failures) == 19 and set(p2p.class_failures.values()) == {0}
    assert "org.keycloak.common.util.CollectionUtilTest" in p2p.class_failures
    assert not any("$" in name for name in p2p.class_failures)
    # CollectionUtilTest$PartitionTest (14) and CollectionUtilTest (0) add up.
    assert p2p.class_passed["org.keycloak.common.util.CollectionUtilTest"] == 14
    assert sum(p2p.class_passed.values()) == 156


def test_parse_maven_console_keeps_the_worst_line_and_strips_ansi() -> None:
    fake = (
        "Tests run: 4, Failures: 0, Errors: 0, Skipped: 0, Time elapsed: 0.1 s -- in org.x.ATest\n"
    )
    real = (
        "[\x1b[1;31mERROR\x1b[m] Tests run: 4, Failures: 3, Errors: 1, Skipped: 0, "
        "Time elapsed: 0.2 s <<< FAILURE! -- in org.x.ATest\r\n"
    )
    old = (
        "Tests run: 2, Failures: 0, Errors: 1, Skipped: 0, Flakes: 1, Time elapsed: 0.01 sec "
        "- in org.x.B$Inner\n"
    )
    parsed = tr.parse_maven_console(fake + real + fake + old)
    assert parsed == tr.MavenConsole(
        {"org.x.ATest": 4, "org.x.B": 1}, False, {"org.x.ATest": 0, "org.x.B": 1}
    )
    compiler = (
        "[ERROR] Failed to execute goal org.apache.maven.plugins:maven-compiler-plugin:3.16.0:"
        "testCompile (default-testCompile) on project keycloak-common: Compilation failure\n"
    )
    assert not tr.parse_maven_console(compiler).test_failures
    failsafe = (
        "[ERROR] Failed to execute goal org.apache.maven.plugins:maven-failsafe-plugin:3.5.6:"
        "verify (default) on project x: There are test failures.\n"
    )
    assert tr.parse_maven_console(failsafe).test_failures
    assert tr.parse_maven_console(f"zzzz{failsafe}").test_failures


def test_parse_maven_console_output_in_front_of_a_line_hides_nothing() -> None:
    """Surefire relays a fork's output without a newline as it comes, so a test can put
    text in front of Maven's own line (here a fake line of its own)."""
    real = (
        "[ERROR] Tests run: 4, Failures: 4, Errors: 0, Skipped: 0, Time elapsed: 0.04 s "
        "<<< FAILURE! -- in org.x.DollarTest\n"
    )
    for prefix in (
        "zz" * 50,
        "Tests run: 9, Failures: 0, Errors: 0, Skipped: 0, Time elapsed: ",
        "Tests run: 9, Failures: 0, Errors: 0, Skipped: 0, Time elapsed: 1 s -- in org.x.Fake",
    ):
        parsed = tr.parse_maven_console(prefix + real)
        assert parsed.class_failures["org.x.DollarTest"] == 4, prefix
        assert parsed.class_passed["org.x.DollarTest"] == 0, prefix
    skipped = "Tests run: 4, Failures: 0, Errors: 0, Skipped: 4, Time elapsed: 0.1 s -- in org.x.T"
    parsed = tr.parse_maven_console(f"{skipped}\n{skipped.replace('Skipped: 4', 'Skipped: 0')}")
    assert parsed.class_passed == {"org.x.T": 0} and parsed.class_failures == {"org.x.T": 0}

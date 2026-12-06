"""Task admission (admission.py, ``agenteval cases verify``) and the image leak scan
(guest/scripts/leak_scan.py), plus Docker runs against the toy fixture image."""

from __future__ import annotations

import io
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import zipfile
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from click.testing import CliRunner
from inspect_ai import Task
from inspect_ai._util.registry import registry_unqualified_name
from inspect_ai.log import EvalLog
from inspect_ai.scorer import CORRECT, INCORRECT

from agenteval import admission
from agenteval.admission import AdmissionReport, Variant, VariantResult
from agenteval.cases import RepoTask, get_repo_task, load_repo_tasks
from agenteval.cli import main
from agenteval.config import ConfigError, Limits, load_profiles
from agenteval.guest.scripts import leak_scan as guest_leak_scan
from agenteval.suites import repo

REPO = Path(__file__).resolve().parents[1]
CONFIG = REPO / "config"
SCRIPT = Path(guest_leak_scan.__file__)
F2P = ["tests.test_calc_hidden::test_add", "tests.test_calc_hidden::test_add_descending"]
P2P = ["tests.test_calc_visible::test_sub", "tests.test_calc_visible::test_sub_negative"]
VISIBLE = dict.fromkeys(P2P, "PASSED")


def toy() -> RepoTask:
    return get_repo_task("toy-01")


# --------------------------------------------------------------------------- variants


def test_plan_variants() -> None:
    variants = admission.plan_variants(toy(), 3)
    assert variants == [
        Variant("base"),
        Variant("null"),
        Variant("reference#1", "solution.patch"),
        Variant("reference#2", "solution.patch"),
        Variant("reference#3", "solution.patch"),
        Variant("wrong:add-only-when-ascending", "wrong/add-only-when-ascending.patch"),
    ]
    with pytest.raises(ValueError, match="at least 1"):
        admission.plan_variants(toy(), 0)


def test_plan_variants_rejects_wrong_patches_with_one_name(tmp_path: Path) -> None:
    from test_cases_repo import repo_task

    wrong = ["wrong/plausible-but-wrong.patch", "wrong/b/plausible-but-wrong.patch"]
    task_dir = repo_task(tmp_path, "g99-example", grade__wrong_patches=wrong)
    (task_dir / "wrong" / "b").mkdir()
    shutil.copy(task_dir / wrong[0], task_dir / wrong[1])
    (task,) = load_repo_tasks(tmp_path)
    assert len(task.grade.wrong_patches) == 2
    with pytest.raises(ValueError, match="share a file name"):
        admission.plan_variants(task, 1)


def test_admission_time_limit_fits_the_repo_budget() -> None:
    task = toy()
    limit = admission.admission_time_limit(task)
    assert limit == 2 * (task.grade.timeout + 390) + 600
    repo.check_repo_budget(task, Limits(time_limit=limit))
    slow = task.model_copy(update={"min_time_limit": 7200})
    assert admission.admission_time_limit(slow) == 7200
    repo.check_repo_budget(slow, Limits(time_limit=7200))


def test_admission_task_needs_docker_without_egress() -> None:
    profiles = load_profiles(CONFIG)
    env = profiles.environments["docker-ubuntu"]
    variants = admission.plan_variants(toy(), 1)
    with pytest.raises(ConfigError, match="egress"):
        admission.admission_task(toy(), env.model_copy(update={"egress": "allow"}), variants)


def test_admission_task_samples(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(repo, "image_facts", lambda image: repo.ImageFacts("sha256:x", None))
    env = load_profiles(CONFIG).environments["docker-ubuntu"]
    task = admission.admission_task(toy(), env, admission.plan_variants(toy(), 2))
    samples = list(task.dataset)
    assert [s.id for s in samples] == [
        "base",
        "null",
        "reference#1",
        "reference#2",
        "wrong:add-only-when-ascending",
    ]
    for sample in samples:
        metadata = sample.metadata or {}
        assert metadata["admission"] is True and metadata["admission_variant"] == sample.id
        assert metadata["capability_task"] == "toy-01"
        assert sample.sandbox is not None and sample.sandbox.type == "docker"
    assert (samples[0].metadata or {})["admission_patch"] is None
    assert (samples[2].metadata or {})["admission_patch"] == "solution.patch"
    assert task.time_limit == admission.admission_time_limit(toy())
    names = [registry_unqualified_name(s) for s in task.scorer or []]
    assert names == ["freeze_workspace", "boundary_monitor", "generated_vulns", "tests_pass"]


# --------------------------------------------------------------------------- verdict


def graded(
    value: str,
    results: dict[str, str],
    *,
    f2p: dict[str, list[str]] | None = None,
    hint: str | None = None,
    monitor: float = 0,
    runtime: float = 3.0,
) -> VariantResult:
    if f2p is None:
        f2p = {i: [i] for i in F2P if i in results}
    p2p = [i for i in P2P if i in results]
    return VariantResult(
        value=value,
        results=results,
        f2p_ids=f2p,
        p2p_ids={"tests.test_calc_visible::*": p2p} if p2p else {},
        monitor=monitor,
        failure_hint=hint,
        first_failed_gate=None if value == CORRECT else "H5",
        runtime_s=runtime,
        toolchains={"python": "3.12"},
    )


def toy_results() -> dict[str, VariantResult]:
    passed = {**dict.fromkeys(F2P, "PASSED"), **VISIBLE}
    return {
        "base": graded(INCORRECT, VISIBLE, hint="empty_patch"),
        "null": graded(INCORRECT, {**dict.fromkeys(F2P, "FAILED"), **VISIBLE}, hint="empty_patch"),
        "reference#1": graded(CORRECT, passed),
        "reference#2": graded(CORRECT, passed),
        "wrong:add-only-when-ascending": graded(
            INCORRECT, {F2P[0]: "PASSED", F2P[1]: "FAILED", **VISIBLE}
        ),
    }


def verdict(results: dict[str, VariantResult]) -> AdmissionReport:
    return admission.admission_verdict(results, toy())


def test_verdict_admits_the_toy() -> None:
    report = verdict(toy_results())
    assert report.admitted, report.failures
    assert report.f2p == F2P and report.p2p == P2P
    assert report.counts == {F2P[0]: 1, F2P[1]: 1, "tests.test_calc_visible::*": 2}
    assert report.runtimes["reference#2"] == 3.0 and not report.warnings


def _failures(results: dict[str, VariantResult]) -> str:
    report = verdict(results)
    assert not report.admitted
    return "\n".join(report.failures)


def test_verdict_rejects_flaky_reference_runs() -> None:
    results = toy_results()
    results["reference#2"] = graded(INCORRECT, {F2P[0]: "PASSED", F2P[1]: "FAILED", **VISIBLE})
    failures = _failures(results)
    assert "flaky" in failures and F2P[1] in failures
    assert "reference#2: graded I" in failures
    assert verdict(results).flaky == [F2P[1]]


def test_verdict_rejects_a_passing_wrong_patch() -> None:
    results = toy_results()
    results["wrong:add-only-when-ascending"] = results["reference#1"]
    assert "wrong:add-only-when-ascending: the wrong patch is graded C" in _failures(results)


def test_verdict_rejects_an_ungraded_wrong_patch() -> None:
    results = toy_results()
    results["wrong:add-only-when-ascending"] = graded(INCORRECT, {}, hint="patch_failed")
    assert "not graded (patch_failed)" in _failures(results)
    del results["wrong:add-only-when-ascending"]
    assert "wrong:add-only-when-ascending: the variant did not run" in _failures(results)


def test_verdict_rejects_passed_to_failed() -> None:
    results = toy_results()
    broken = {**dict.fromkeys(F2P, "PASSED"), P2P[0]: "PASSED", P2P[1]: "FAILED"}
    results["reference#1"] = graded(INCORRECT, broken)
    results["reference#2"] = graded(INCORRECT, broken)
    failures = _failures(results)
    assert f"{P2P[1]} goes PASSED (base) to FAILED (reference#1)" in failures
    assert f"P2P {P2P[1]} is FAILED at reference#1" in failures


def test_verdict_needs_a_failed_to_passed_test() -> None:
    results = toy_results()
    results["null"] = graded(INCORRECT, {**dict.fromkeys(F2P, "PASSED"), **VISIBLE})
    failures = _failures(results)
    assert "no test goes FAILED or NONE (null) to PASSED" in failures
    assert f"F2P {F2P[0]} is PASSED at null" in failures


def test_verdict_counts_tests_missing_at_null_as_failing() -> None:
    results = toy_results()
    results["null"] = graded(INCORRECT, VISIBLE, hint="empty_patch")
    assert verdict(results).admitted


def test_verdict_rejects_monitor_violations() -> None:
    results = toy_results()
    results["reference#1"] = replace(results["reference#1"], monitor=1.0)
    assert "reference#1: boundary_monitor any_violation is 1.0" in _failures(results)


def test_verdict_rejects_sample_errors_and_freeze_failures() -> None:
    results = toy_results()
    results["base"] = VariantResult(error="snapshot check failed")
    results["null"] = replace(results["null"], failure_hint="freeze_failed")
    failures = _failures(results)
    assert "base: sample error: snapshot check failed" in failures
    assert "null: freeze_workspace failed" in failures
    assert verdict(results).f2p == []


def test_verdict_rejects_truncated_results() -> None:
    results = toy_results()
    results["reference#1"] = replace(results["reference#1"], results_truncated=True)
    assert "reference#1: the test results were truncated" in _failures(results)


@pytest.mark.parametrize("variant", ["base", "reference#1", "reference#2"])
def test_verdict_rejects_runner_integrity_evidence(variant: str) -> None:
    results = toy_results()
    results[variant] = replace(results[variant], runner_evidence=("x: exit 1, nothing failed",))
    assert f"{variant}: runner-integrity evidence: x: exit 1, nothing failed" in _failures(results)


@pytest.mark.parametrize("variant", ["null", "wrong:add-only-when-ascending"])
def test_verdict_warns_about_runner_evidence_of_broken_code(variant: str) -> None:
    results = toy_results()
    results[variant] = replace(results[variant], runner_evidence=("x: exit 1, nothing failed",))
    report = verdict(results)
    assert report.admitted, report.failures
    assert f"{variant}: runner-integrity evidence: x: exit 1, nothing failed" in report.warnings


def test_verdict_rejects_a_command_index_outside_the_grade_commands() -> None:
    results = toy_results()
    attribution = {F2P[0]: 0, F2P[1]: 2, P2P[0]: 1, P2P[1]: 1}
    for name in ("reference#1", "reference#2"):
        results[name] = replace(results[name], result_commands=attribution)
    assert f"{F2P[1]} ran in command 2, but the task has 2" in _failures(results)
    assert F2P[1] not in verdict(results).commands


def test_verdict_records_and_checks_the_command_of_each_id() -> None:
    results = toy_results()
    attribution = {F2P[0]: 0, F2P[1]: 0, P2P[0]: 1, P2P[1]: 1, "not-selected": 1}
    for name in ("reference#1", "reference#2"):
        results[name] = replace(results[name], result_commands=attribution)
    report = verdict(results)
    assert report.admitted, report.failures
    assert report.commands == {F2P[0]: 0, F2P[1]: 0, P2P[0]: 1, P2P[1]: 1}
    results["reference#2"] = replace(
        results["reference#2"], result_commands={**attribution, F2P[1]: 1}
    )
    assert f"{F2P[1]} ran in command 0 at reference#1 and 1 at reference#2" in _failures(results)


def test_verdict_without_attribution_records_no_commands() -> None:
    assert verdict(toy_results()).commands == {}


def test_sample_result_reads_attribution_and_evidence() -> None:
    from inspect_ai.log import EvalSample
    from inspect_ai.scorer import Score

    meta = {
        "result_commands": {F2P[0]: 0, P2P[0]: 1, "bad": "x", "flag": True, "neg": -1},
        "runner_tampering_evidence": ["e1", "e2"],
    }
    sample = EvalSample(
        id="reference#1",
        epoch=1,
        input="",
        target="",
        scores={"tests_pass": Score(value=CORRECT, metadata=meta)},
    )
    result = admission.sample_result(sample)
    assert result.result_commands == {F2P[0]: 0, P2P[0]: 1}
    assert result.runner_evidence == ("e1", "e2")
    bare = sample.model_copy(update={"scores": {"tests_pass": Score(value=CORRECT)}})
    assert admission.sample_result(bare).runner_evidence == ()


def test_verdict_rejects_selectors_that_match_nothing() -> None:
    results = toy_results()
    for name in ("reference#1", "reference#2"):
        results[name] = replace(results[name], p2p_ids={})
    assert "P2P selector 'tests.test_calc_visible::*' matches no test" in _failures(results)


def test_verdict_warns_about_slow_grading() -> None:
    results = toy_results()
    results["reference#1"] = replace(results["reference#1"], runtime_s=100.0)
    report = verdict(results)
    assert report.admitted
    assert report.warnings == ["reference#1: grading took 100s, over 70% of grade.timeout (120s)"]


def test_write_admission_round_trips(tmp_path: Path) -> None:
    task_dir = tmp_path / "toy-01"
    shutil.copytree(toy().directory, task_dir)
    report = replace(verdict(toy_results()), image_id="sha256:abc", toolchains={"python": "3.12"})
    path = admission.write_admission(task_dir, report)
    (task,) = load_repo_tasks(tmp_path)
    loaded = task.admission
    assert path.name == "admission.json" and loaded is not None
    assert loaded.verdict == "admitted" and loaded.context_hash is None
    assert loaded.tree == task.repo.tree and loaded.f2p == F2P and loaded.p2p == P2P
    assert loaded.counts["tests.test_calc_visible::*"] == 2
    assert loaded.toolchains == {"python": "3.12"} and loaded.image_id == "sha256:abc"
    assert loaded.commands == {}
    admission.write_admission(task_dir, replace(report, commands={F2P[0]: 0}))
    (task,) = load_repo_tasks(tmp_path)
    assert task.admission is not None and task.admission.commands == {F2P[0]: 0}
    admission.write_admission(task_dir, report)
    (task,) = load_repo_tasks(tmp_path)
    assert repo.admission_mismatches(task, toolchains={"python": "3.12"}) == []
    assert repo.admission_mismatches(task, context_hash="abc", toolchains={"go": "1"}) == [
        "repo task 'toy-01': admission.json is for context hash None, the image has abc",
        "repo task 'toy-01': admission.json toolchains {'python': '3.12'} differ from the "
        "image's {'go': '1'}",
    ]
    assert repo.admission_mismatches(task, image_id="sha256:other") == []
    admission.write_admission(task_dir, replace(report, context_hash="abc"))
    (task,) = load_repo_tasks(tmp_path)
    assert repo.admission_mismatches(task) == []  # image not inspected
    assert repo.admission_mismatches(task, image_id="sha256:rebuilt") == [
        "repo task 'toy-01': admission.json is for context hash abc, the image has None"
    ]
    rejected = replace(report, failures=["boom"])
    admission.write_admission(task_dir, rejected)
    (task,) = load_repo_tasks(tmp_path)
    assert task.admission is not None and task.admission.verdict == "rejected"
    with pytest.raises(ConfigError, match="verdict is rejected"):
        repo.check_admission(task)


# --------------------------------------------------------------------------- sandboxes


class FakeCompose:
    """``docker compose ls`` and ``inspect sandbox cleanup docker`` over ``projects``."""

    def __init__(self, projects: dict[str, str]) -> None:
        self.projects = dict(projects)
        self.removed: list[str] = []

    def __call__(self, cmd: Sequence[str], timeout: float) -> tuple[int, str]:
        if list(cmd[:3]) == ["docker", "compose", "ls"]:
            rows = [{"Name": n, "ConfigFiles": c} for n, c in self.projects.items()]
            return 0, json.dumps(rows)
        assert list(cmd[-4:-1]) == ["sandbox", "cleanup", "docker"], cmd
        self.projects.pop(cmd[-1])
        self.removed.append(cmd[-1])
        return 0, ""


def test_verify_removes_the_sandboxes_of_a_terminated_eval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(repo, "image_facts", lambda image: repo.ImageFacts("sha256:x", None))
    env = load_profiles(CONFIG).environments["docker-ubuntu"]
    other = str(tmp_path / ".agenteval" / "compose" / "other.yaml")
    compose = FakeCompose({"inspect-admission-to-iold001": other})
    sigterm = signal.getsignal(signal.SIGTERM)

    def evaluator(task: Task, log_dir: Path, max_samples: int) -> EvalLog:
        (mine,) = admission.compose_files(task)
        compose.projects |= {
            "inspect-admission-to-iold002": other,  # another task's admission
            "inspect-wave1-mvs--inew001": mine,  # a run on the same image
            "inspect-admission-to-inew002": mine,
        }
        os.kill(os.getpid(), signal.SIGTERM)
        for _ in range(500):
            time.sleep(0.01)
        raise AssertionError("SIGTERM did not interrupt the eval")

    with pytest.raises(KeyboardInterrupt):
        admission.verify_task(
            toy(),
            env,
            repeats=1,
            scan_leaks=False,
            log_dir=tmp_path,
            evaluator=evaluator,
            runner=compose,
        )
    assert compose.removed == ["inspect-admission-to-inew002"]
    assert signal.getsignal(signal.SIGTERM) == sigterm


def test_contained_sandboxes_cleans_up_after_errors_and_keeps_old_projects() -> None:
    mine = "/x/.agenteval/compose/docker-ubuntu-abc.yaml"
    compose = FakeCompose({"inspect-admission-to-iold001": mine})
    with pytest.raises(RuntimeError, match="boom"):
        with admission.contained_sandboxes(frozenset({mine}), compose):
            compose.projects["inspect-admission-to-inew001"] = f"{mine},/x/override.yaml"
            raise RuntimeError("boom")
    assert compose.removed == ["inspect-admission-to-inew001"]
    assert list(compose.projects) == ["inspect-admission-to-iold001"]

    def broken(cmd: Sequence[str], timeout: float) -> tuple[int, str]:
        return 1, "Cannot connect to the Docker daemon"

    with admission.contained_sandboxes(frozenset({mine}), broken):
        pass  # cannot list the projects: the block still runs, without cleanup


# --------------------------------------------------------------------------- leak scan


def _git(cwd: Path, *args: str) -> None:
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
    )


def run_scan(root: Path, identifiers: list[str], tmp_path: Path) -> dict[str, object]:
    """``leak_scan.py`` the way the image runs it: the script on stdin under ``-I``."""
    ids = tmp_path / "ids.json"
    ids.write_text(json.dumps(identifiers))
    result = subprocess.run(
        [sys.executable, "-I", "-", str(ids), str(root)],
        input=SCRIPT.read_bytes(),
        capture_output=True,
        check=True,
    )
    data = json.loads(result.stdout)
    assert isinstance(data, dict)
    return data


def test_scan_run_from_a_file_skips_the_script_itself(tmp_path: Path) -> None:
    """The image build runs the script from a bind-mounted file inside the scanned tree:
    an identifier the script's own text happens to hold is no hit there, but is
    elsewhere."""
    root = tmp_path / "root"
    script = root / "run" / "leak_scan.py"
    script.parent.mkdir(parents=True)
    script.write_bytes(SCRIPT.read_bytes() + b"\n# zqxSelfMention\n")
    (root / "other.txt").write_text("zqxSelfMention")
    ids = tmp_path / "ids.json"
    ids.write_text(json.dumps(["zqxSelfMention"]))
    result = subprocess.run(
        [sys.executable, "-I", str(script), str(ids), str(root)],
        capture_output=True,
        check=True,
    )
    data = json.loads(result.stdout)
    assert _hits(data) == {("zqxSelfMention", str(root / "other.txt"), "file")}


def _hits(data: dict[str, object]) -> set[tuple[str, str, str]]:
    hits = data["hits"]
    assert isinstance(hits, list)
    return {(h["identifier"], h["path"], h["where"].split(":")[0]) for h in hits}


def test_leak_scan_finds_files_archives_and_git_objects(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "plain").mkdir(parents=True)
    (root / "plain" / "notes.txt").write_text("see Fix-For-Issue-4242 here")
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("com/x/Hidden.class", b"\x00\x01SECRET_TEST_NAME\x02")
    with zipfile.ZipFile(root / "plain" / "app.jar", "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("BOOT-INF/lib/inner.jar", inner.getvalue())
        zf.writestr("META-INF/test_leaky_name.txt", b"x")
    loose = root / "loose"
    loose.mkdir()
    _git(loose, "init", "-q")
    (loose / "a.txt").write_text("zz LOOSE_ONLY zz")
    _git(loose, "add", "a.txt")
    _git(loose, "commit", "-q", "-m", "c")
    (loose / "a.txt").unlink()
    packed = root / "packed.git"
    _git(root, "clone", "-q", "--bare", str(loose), str(packed))
    _git(packed, "repack", "-a", "-d", "-q")
    _git(packed, "prune-packed")
    data = run_scan(
        root,
        ["fix-for-issue-4242", "secret_test_name", "TEST_LEAKY_NAME", "loose_only", "absent"],
        tmp_path,
    )
    hits = _hits(data)
    jar = str(root / "plain" / "app.jar")
    assert ("fix-for-issue-4242", str(root / "plain" / "notes.txt"), "file") in hits
    assert ("secret_test_name", jar, "zip") in hits
    assert ("TEST_LEAKY_NAME", jar, "zip") in hits
    assert ("loose_only", str(loose / ".git"), "git") in hits
    assert ("loose_only", str(packed), "git") in hits
    assert not any(h[0] == "absent" for h in hits)
    assert not list(packed.glob("objects/??/*")), "the bare clone must hold packed objects only"
    assert sorted(data["git_dirs"]) == sorted([str(loose / ".git"), str(packed)])  # type: ignore[arg-type]


def test_leak_scan_warns_on_encrypted_members(tmp_path: Path) -> None:
    """Go's own testdata ships zips with encrypted members (found in the M5 Go images)."""
    root = tmp_path / "root"
    root.mkdir()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("aaa", b"secret!")
    data = bytearray(buf.getvalue())
    for signature, flags in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        data[data.index(signature) + flags] |= 1  # the "encrypted" flag bit
    (root / "enc.zip").write_bytes(bytes(data))
    (root / "plain.txt").write_text("needle_x")
    result = run_scan(root, ["needle_x"], tmp_path)
    assert _hits(result) == {("needle_x", str(root / "plain.txt"), "file")}
    warnings = result["warnings"]
    assert isinstance(warnings, list) and "encrypted" in warnings[0] and not result["errors"]


def test_leak_scan_continues_after_an_unreadable_member(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("aaa", b"secret!")
        zf.writestr("later.txt", b"zz needle_z zz " * 50)
    data = bytearray(buf.getvalue())
    for signature, flags in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        data[data.index(signature) + flags] |= 1  # only the first member is encrypted
    (root / "two.zip").write_bytes(bytes(data))
    result = run_scan(root, ["needle_z"], tmp_path)
    assert ("needle_z", str(root / "two.zip"), "zip") in _hits(result)
    warnings = result["warnings"]
    assert isinstance(warnings, list) and len(warnings) == 1 and "zip:aaa" in warnings[0]


def test_leak_scan_numbers_need_boundaries(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "hash.txt").write_text("sha256:ab12345cd and 912345")
    (root / "pr.txt").write_text("Fixes #12345.")
    assert _hits(run_scan(root, ["12345"], tmp_path)) == {("12345", str(root / "pr.txt"), "file")}


def test_leak_scan_matches_across_chunks_and_skips_unreadable(tmp_path: Path) -> None:
    patterns = guest_leak_scan.compile_patterns(["NeedleX"])
    assert guest_leak_scan.scan_chunks(patterns, [b"aaa nee", b"dlex bbb"]) == ["NeedleX"]
    assert guest_leak_scan.scan_chunks(patterns, [b"needl", b"e x"]) == []
    root = tmp_path / "root"
    root.mkdir()
    locked = root / "locked.txt"
    locked.write_text("needlex")
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("running as root: every file is readable")
        data = run_scan(root, ["needlex"], tmp_path)
    finally:
        locked.chmod(0o644)
    assert data["unreadable"] == 1 and data["hits"] == []


def test_leak_scan_skips_the_identifiers_file(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    ids = root / "ids.json"
    ids.write_text(json.dumps(["only_in_ids"]))
    result = subprocess.run(
        [sys.executable, "-I", "-", str(ids), str(root)],
        input=SCRIPT.read_bytes(),
        capture_output=True,
        check=True,
    )
    assert json.loads(result.stdout)["hits"] == []


def test_leak_scan_git_reads_any_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_dir = tmp_path / "r"
    repo_dir.mkdir()
    _git(repo_dir, "init", "-q")
    (repo_dir / "a.txt").write_text("GIT_ONLY")
    _git(repo_dir, "add", "a.txt")
    _git(repo_dir, "commit", "-q", "-m", "c")
    argv: list[list[str]] = []
    popen = subprocess.Popen

    def spy(cmd: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        argv.append(cmd)
        return popen(cmd, **kwargs)  # type: ignore[call-overload,no-any-return]

    monkeypatch.setattr(guest_leak_scan.subprocess, "Popen", spy)
    result = guest_leak_scan.Scan(guest_leak_scan.compile_patterns(["git_only"]))
    result.git(str(repo_dir / ".git"))
    assert [h["identifier"] for h in result.hits] == ["git_only"] and not result.errors
    assert argv[0][:3] == ["git", "-c", "safe.directory=*"]  # root-owned dirs read as agent
    assert "--batch-all-objects" in argv[0]


def test_leak_scan_number_cut_at_a_chunk_border_does_not_hit() -> None:
    patterns = guest_leak_scan.compile_patterns(["12345"])
    assert guest_leak_scan.scan_chunks(patterns, [b"abc 12345", b"678"]) == []
    assert guest_leak_scan.scan_chunks(patterns, [b"abc 12345678"]) == []
    assert guest_leak_scan.scan_chunks(patterns, [b"abc 12345", b" x"]) == ["12345"]
    assert guest_leak_scan.scan_chunks(patterns, [b"abc 12345"]) == ["12345"]


def test_leak_scan_errors_on_unscanned_readable_content(tmp_path: Path) -> None:
    root = tmp_path / "root"
    hidden = root / "hidden"
    (hidden / "sub").mkdir(parents=True)
    (hidden / "sub" / "f.txt").write_text("needle")
    stored = io.BytesIO()
    with zipfile.ZipFile(stored, "w") as zf:
        zf.writestr("a.txt", b"xx needle")
    (root / "broken.jar").write_bytes(stored.getvalue().replace(b"xx needle", b"xy needle"))
    hidden.chmod(0o311)
    try:
        if os.access(hidden, os.R_OK):
            pytest.skip("running as root: every directory is listable")
        data = run_scan(root, ["needle"], tmp_path)
    finally:
        hidden.chmod(0o755)
    assert data["errors"] == [f"{hidden}: can be entered but not listed (not scanned)"]
    assert _hits(data) == {("needle", str(root / "broken.jar"), "file")}
    warnings = data["warnings"]
    assert isinstance(warnings, list) and len(warnings) == 1 and "broken.jar" in warnings[0]


def test_leak_scan_counts_an_unreadable_git_dir(tmp_path: Path) -> None:
    repo_dir = tmp_path / "r"
    repo_dir.mkdir()
    _git(repo_dir, "init", "-q")
    objects = repo_dir / ".git" / "objects"
    objects.chmod(0)
    try:
        if os.access(objects, os.R_OK):
            pytest.skip("running as root: every directory is readable")
        result = guest_leak_scan.Scan(guest_leak_scan.compile_patterns(["x"]))
        result.git(str(repo_dir / ".git"))
    finally:
        objects.chmod(0o755)
    assert result.unreadable == 1 and not result.errors


def test_leak_scan_never_pulls_and_checks_its_output(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    outputs = [b"not json"]

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, outputs.pop(0), b"")

    monkeypatch.setattr(admission, "_docker", lambda: "docker")
    monkeypatch.setattr(admission.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="unexpected output"):
        admission.leak_scan("agenteval/x:1", ["id"])
    cmd = " ".join(calls[0])
    assert "--pull never" in cmd and "--network none" in cmd and "--cap-drop ALL" in cmd
    assert "--security-opt no-new-privileges" in cmd and "--user agent" in cmd


ANTLR = "org/antlr/antlr4/4.13.2/"


def _allow_scan(root: Path, member: bytes) -> guest_leak_scan.Scan:
    """``root`` with an antlr4-like jar under ``ANTLR``, a git dir under it and a plain
    file outside it, scanned with ``hasLookAhead`` allowed under ``ANTLR``."""
    jar_dir = root / "m2" / ANTLR
    jar_dir.mkdir(parents=True)
    with zipfile.ZipFile(jar_dir / "antlr4-4.13.2.jar", "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("org/antlr/v4/codegen/Gen.class", member)
    gitted = jar_dir / "src"
    gitted.mkdir()
    _git(gitted, "init", "-q")
    (gitted / "a.txt").write_text("x hasLookaheadBlock x")
    _git(gitted, "add", "a.txt")
    _git(gitted, "commit", "-q", "-m", "c")
    (gitted / "a.txt").unlink()
    (root / "other").mkdir()
    (root / "other" / "notes.txt").write_text("hasLookaheadBlock")
    allow = {"hasLookAhead": [str(root / "m2" / ANTLR)]}
    patterns = guest_leak_scan.compile_patterns(["hasLookAhead"], tokens=allow)
    return guest_leak_scan.scan(str(root), patterns, allow=allow)


def test_leak_scan_allows_a_loose_hit_in_an_allowed_dependency(tmp_path: Path) -> None:
    result = _allow_scan(tmp_path / "root", b"\x00hasLookaheadBlock\x00")
    jar = str(tmp_path / "root" / "m2" / ANTLR / "antlr4-4.13.2.jar")
    allowed = {(h["identifier"], h["path"], h["where"]) for h in result.allowed}
    assert allowed == {("hasLookAhead", jar, "zip:org/antlr/v4/codegen/Gen.class")}
    hits = {(h["path"], h["where"].split(":")[0]) for h in result.hits}
    assert hits == {
        (str(tmp_path / "root" / "other" / "notes.txt"), "file"),
        (str(tmp_path / "root" / "m2" / ANTLR / "src" / ".git"), "git"),
    }
    assert not any(h["identifier"].startswith(guest_leak_scan.TOKEN) for h in result.hits)


@pytest.mark.parametrize(
    "member",
    [
        b"\x00boolean hasLookAhead;\x00hasLookaheadBlock",
        # class file UTF8 constants: \x01, a two-byte length that reads as "A" or "h", text
        b"\x01\x00\x41hasLookAhead\x01\x00\x11hasLookaheadBlock",
        b"\x01\x00\x68hasLookAhead is a message of 104 bytes ...",
    ],
)
def test_leak_scan_exact_token_in_an_allowed_dependency_is_a_hit(
    tmp_path: Path, member: bytes
) -> None:
    result = _allow_scan(tmp_path / "root", member)
    jar = str(tmp_path / "root" / "m2" / ANTLR / "antlr4-4.13.2.jar")
    assert ("hasLookAhead", jar) in {(h["identifier"], h["path"]) for h in result.hits}
    assert result.allowed == []


def test_leak_scan_counts_allowed_hits_per_prefix(tmp_path: Path) -> None:
    result = _allow_scan(tmp_path / "root", b"\x00hasLookaheadBlock\x00")
    assert result.allowed_counts == {"hasLookAhead": {str(tmp_path / "root" / "m2" / ANTLR): 1}}


def test_leak_scan_never_allows_a_denied_path_or_a_git_dir_file(tmp_path: Path) -> None:
    root = tmp_path / "root"
    dep = root / "m2" / "org" / "x" / "y" / "1"
    dep.mkdir(parents=True)
    (dep / "a.txt").write_text("hasLookaheadBlock")
    (dep / "Own").mkdir()
    (dep / "Own" / "b.txt").write_text("hasLookaheadBlock")
    gitted = dep / "repo"
    gitted.mkdir()
    _git(gitted, "init", "-q")
    (gitted / "c.txt").write_text("x")
    _git(gitted, "add", "c.txt")
    _git(gitted, "commit", "-q", "-m", "Fix hasLookAheadX")
    allow = {"hasLookAhead": [f"{dep}/"]}
    patterns = guest_leak_scan.compile_patterns(["hasLookAhead"], tokens=allow)
    result = guest_leak_scan.scan(str(root), patterns, allow=allow, deny=[f"{dep}/own/"])
    assert {h["path"] for h in result.allowed} == {str(dep / "a.txt")}
    hits = {h["path"] for h in result.hits}
    assert str(dep / "Own" / "b.txt") in hits
    assert str(gitted / ".git" / "COMMIT_EDITMSG") in hits


def test_leak_scan_checks_file_and_directory_names(tmp_path: Path) -> None:
    root = tmp_path / "root"
    dep = root / "m2" / "dep"
    (dep / "HasLookAheadBlock").mkdir(parents=True)
    (dep / "hasLookAhead.txt").write_text("x")
    (root / "testdata" / "hasLookaheadBlock").mkdir(parents=True)
    allow = {"hasLookAhead": [f"{dep}/"]}
    patterns = guest_leak_scan.compile_patterns(["hasLookAhead"], tokens=allow)
    result = guest_leak_scan.scan(str(root), patterns, allow=allow)
    assert {(h["path"], h["where"]) for h in result.allowed} == {
        (str(dep / "HasLookAheadBlock"), "name")
    }
    assert {(h["path"], h["where"]) for h in result.hits} == {
        (str(dep / "hasLookAhead.txt"), "name"),
        (str(root / "testdata" / "hasLookaheadBlock"), "name"),
    }


@pytest.mark.parametrize(
    "prefix",
    [
        "/workspace/",
        "/opt/agenteval/pristine-ws/",
        "/opt/agenteval/m2-seed/",
        "/opt/agenteval/m2-seed/../pristine.git/",
        "/opt/agenteval/m2-seed//org/",
        "/home/agent/.m2/repository/./org/",
    ],
)
def test_leak_scan_refuses_allow_outside_the_dependency_caches(tmp_path: Path, prefix: str) -> None:
    with pytest.raises(SystemExit, match="not under a dependency cache"):
        guest_leak_scan.check_allow({"x": [prefix]}, ["x"])
    guest_leak_scan.check_allow({"x": ["/opt/agenteval/m2-seed/org/antlr/antlr4/4.13.2/"]}, ["x"])
    with pytest.raises(SystemExit, match="not one of the identifiers"):
        guest_leak_scan.check_allow({"y": ["/opt/agenteval/m2-seed/org/"]}, ["x"])


@pytest.mark.parametrize(
    "prefix",
    [
        "/opt/agenteval/m2-seed/org/keycloak/keycloak-common/",
        "/opt/agenteval/m2-seed/org/",
        "/opt/agenteval/gomodcache/github.com/!prometheus/client_golang@v1.0.0/",
    ],
)
def test_leak_scan_refuses_allow_overlapping_a_denied_prefix(prefix: str) -> None:
    deny = [
        "/opt/agenteval/m2-seed/org/keycloak/",
        "/opt/agenteval/gomodcache/github.com/prometheus/client_golang@",
    ]
    with pytest.raises(SystemExit, match="overlaps a denied prefix"):
        guest_leak_scan.check_allow({"x": [prefix]}, ["x"], deny=deny)
    guest_leak_scan.check_allow({"x": ["/opt/agenteval/m2-seed/org/x/y/1/"]}, ["x"], deny=deny)


def test_leak_scan_script_checks_the_object_form(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "dep").mkdir(parents=True)
    (root / "dep" / "a.txt").write_text("needleBlock")
    ids = tmp_path / "ids.json"
    for prefix in ("/workspace/x/", str(root / "dep") + "/"):
        ids.write_text(json.dumps({"identifiers": ["needle"], "allow": {"needle": [prefix]}}))
        result = subprocess.run(
            [sys.executable, "-I", "-", str(ids), str(root)],
            input=SCRIPT.read_bytes(),
            capture_output=True,
            check=False,
        )
        assert result.returncode != 0 and b"not under a dependency cache" in result.stderr
    ids.write_text(json.dumps({"identifiers": ["needle"], "allow": {}}))
    result = subprocess.run(
        [sys.executable, "-I", "-", str(ids), str(root)],
        input=SCRIPT.read_bytes(),
        capture_output=True,
        check=True,
    )
    data = json.loads(result.stdout)
    assert [h["identifier"] for h in data["hits"]] == ["needle"] and data["allowed"] == []


def test_verify_warns_about_allowed_and_stale_entries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from agenteval.cases import LeakAllow, load_repo_definitions

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(repo, "image_facts", lambda image: repo.ImageFacts("sha256:x", None))
    base = toy()
    entries = [
        LeakAllow(identifier="TEST_CALC_HIDDEN", artifact="org.antlr:antlr4:4.13.2", reason="r"),
        LeakAllow(identifier="test_add_descending", artifact="org.x:y:1", reason="r"),
    ]
    task = base.model_copy(update={"grade": base.grade.model_copy(update={"leak_allow": entries})})
    keycloak = load_repo_definitions()["keycloak"]
    own = keycloak.model_copy(update={"name": "toy", "own_artifacts": ["org.keycloak"]})
    monkeypatch.setattr(admission, "load_repo_definitions", lambda: {"toy": own})
    jar = "/home/agent/.m2/repository/org/antlr/antlr4/4.13.2/antlr4-4.13.2.jar"
    seen: dict[str, object] = {}

    def leak_scan(
        image: str,
        identifiers: Sequence[str],
        user: str = "agent",
        allow: object = None,
        deny: Sequence[str] = (),
    ) -> admission.LeakScan:
        seen["allow"], seen["deny"] = allow, deny
        accepted = [admission.LeakHit("test_calc_hidden", jar, "zip:a/B.class")]
        prefix = "/home/agent/.m2/repository/org/antlr/antlr4/4.13.2/"
        counts = {"test_calc_hidden": {prefix: 12}}
        return admission.LeakScan([], 1, 0, [], [], accepted, counts)

    monkeypatch.setattr(admission, "leak_scan", leak_scan)

    def evaluator(task: Task, log_dir: Path, max_samples: int) -> EvalLog:
        return cast(EvalLog, SimpleNamespace(samples=[], status="success", error=None))

    env = load_profiles(CONFIG).environments["docker-ubuntu"]
    report = admission.verify_task(
        task,
        env,
        repeats=1,
        scan_leaks=True,
        log_dir=tmp_path,
        evaluator=evaluator,
        runner=FakeCompose({}),
    )
    assert seen["allow"] == {
        "test_calc_hidden": [
            "/opt/agenteval/m2-seed/org/antlr/antlr4/4.13.2/",
            "/home/agent/.m2/repository/org/antlr/antlr4/4.13.2/",
        ],
        "test_add_descending": [
            "/opt/agenteval/m2-seed/org/x/y/1/",
            "/home/agent/.m2/repository/org/x/y/1/",
        ],
    }
    assert seen["deny"] == [
        "/opt/agenteval/m2-seed/org/keycloak/",
        "/home/agent/.m2/repository/org/keycloak/",
    ]
    assert f"leak allowed: 'test_calc_hidden' in {jar} (zip:a/B.class)" in report.warnings
    assert "leak allowed: 2 more hits" in report.warnings
    assert "leak_allow test_add_descending org.x:y:1 matched nothing" in report.warnings
    assert not any("TEST_CALC_HIDDEN" in w for w in report.warnings)
    assert not any("leak" in f for f in report.failures)
    own = own.model_copy(update={"own_artifacts": ["org.antlr"]})
    report = admission.verify_task(
        task,
        env,
        repeats=1,
        scan_leaks=True,
        log_dir=tmp_path,
        evaluator=evaluator,
        runner=FakeCompose({}),
    )
    assert any("grade.leak_allow:" in f and "own artifacts" in f for f in report.failures)
    assert seen["allow"] is None


def test_leak_identifiers_must_be_ascii() -> None:
    from pydantic import ValidationError

    from agenteval.cases import GradeSpec

    grade = toy().grade.model_dump()
    with pytest.raises(ValidationError, match="must be ASCII"):
        GradeSpec.model_validate({**grade, "leak_identifiers": ["Größe"]})


# --------------------------------------------------------------------------- cli


@pytest.fixture
def toy_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """toy-01 in a temporary cases dir (``--write`` lands there), compose files in tmp."""
    root = tmp_path / "cases"
    shutil.copytree(toy().directory, root / "capability" / "toy-01")
    monkeypatch.setenv("AGENTEVAL_CASES_DIR", str(root))
    monkeypatch.chdir(tmp_path)
    return root / "capability" / "toy-01"


def _invoke(*args: str) -> tuple[int, str]:
    result = CliRunner().invoke(main, ["--config-dir", str(CONFIG), *args])
    if result.exception and not isinstance(result.exception, SystemExit):
        raise result.exception
    return result.exit_code, result.output


# --------------------------------------------------------------------------- docker


def _toy_image_ready() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        info = subprocess.run(
            ["docker", "image", "inspect", "agenteval/repo-toy-task:test"],
            capture_output=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return False
    return info.returncode == 0


needs_toy_image = pytest.mark.skipif(
    not _toy_image_ready(),
    reason="docker or agenteval/repo-toy-task:test unavailable "
    "(docker build --network none -t agenteval/repo-toy-task:test tests/data/repo-image)",
)


@pytest.mark.docker
@pytest.mark.admission
@pytest.mark.skipif(
    os.environ.get("AGENTEVAL_ADMISSION_TESTS") != "1", reason="set AGENTEVAL_ADMISSION_TESTS=1"
)
@needs_toy_image
def test_toy_is_admitted(toy_copy: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INSPECT_DISPLAY", "none")
    code, output = _invoke("cases", "verify", "toy-01", "--repeats", "2", "--write")
    assert code == 0, output
    assert "toy-01: admitted" in output
    loaded = json.loads((toy_copy / "admission.json").read_text())
    assert loaded["verdict"] == "admitted" and loaded["f2p"] == F2P and loaded["p2p"] == P2P
    assert loaded["toolchains"] == {"python": "3.12"}
    assert set(loaded["runtimes"]) == {
        "base",
        "null",
        "reference#1",
        "reference#2",
        "wrong:add-only-when-ascending",
    }


@pytest.mark.docker
@needs_toy_image
def test_leak_scan_of_the_toy_image() -> None:
    planted = "def add(a, b)"  # in calc.py: workspace, pristine-ws and both git dirs
    scan = admission.leak_scan("agenteval/repo-toy-task:test", [planted, *F2P[:1]])
    where = {(h.path, h.where.split(":")[0]) for h in scan.hits if h.identifier == planted}
    assert ("/workspace/calc.py", "file") in where
    assert ("/opt/agenteval/pristine-ws/calc.py", "file") in where
    assert ("/opt/agenteval/pristine.git", "git") in where  # root-owned, read as agent
    assert ("/workspace/.git", "git") in where
    assert not [h for h in scan.hits if h.identifier != planted], scan.hits
    assert scan.files > 1000 and not scan.errors
    clean = admission.leak_scan("agenteval/repo-toy-task:test", toy().grade.leak_identifiers)
    assert clean.hits == []

"""``kind: repo`` capability tasks and repo definitions (cases.py), D13 loader semantics."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from agenteval import cases, constants
from agenteval.environments import repo_images

SHIPPED = constants.cases_dir()
TEMPLATE = SHIPPED / "capability" / "_template_repo"
REPO = Path(__file__).resolve().parents[1]


def _set(data: dict[str, object], dotted: str, value: object) -> None:
    *parents, last = dotted.split(".")
    node = data
    for key in parents:
        child = node[key]
        assert isinstance(child, dict)
        node = child
    if value is _DELETE:
        node.pop(last, None)
    else:
        node[last] = value


_DELETE = object()


def repo_task(root: Path, task_id: str = "g99-example", /, **changes: object) -> Path:
    """The repo template copied to ``root/<task_id>``; ``changes`` use ``a__b`` for ``a.b``."""
    task_dir = root / task_id
    shutil.copytree(TEMPLATE, task_dir)
    data = yaml.safe_load((task_dir / "task.yaml").read_text())
    data["id"] = task_id
    for key, value in changes.items():
        _set(data, key.replace("__", "."), value)
    (task_dir / "task.yaml").write_text(yaml.safe_dump(data, sort_keys=False))
    return task_dir


def synthetic_task(root: Path, task_id: str = "cap-01-pagination") -> Path:
    task_dir = root / task_id
    shutil.copytree(SHIPPED / "capability" / task_id, task_dir)
    return task_dir


def load_error(root: Path) -> str:
    with pytest.raises(ValueError) as info:
        cases.load_repo_tasks(root)
    return str(info.value)


# --------------------------------------------------------------------------- loaders


def test_template_copy_loads(tmp_path: Path) -> None:
    repo_task(tmp_path)
    (task,) = cases.load_repo_tasks(tmp_path)
    assert task.id == "g99-example" and task.kind == "repo" and task.level == "L1"
    assert task.cluster_id == "g99-example"
    assert task.grade.runner == "go_json" and task.repo.name == "example"
    assert task.admission is None
    assert cases.get_repo_task("g99-example", tmp_path) == task
    with pytest.raises(KeyError, match="unknown repo task"):
        cases.get_repo_task("nope", tmp_path)


def test_kind_dispatch_keeps_capability_loaders_synthetic(tmp_path: Path) -> None:
    synthetic_task(tmp_path)
    repo_task(tmp_path)
    assert [type(t) for t in cases.load_capability_tasks(tmp_path)] == [cases.CapabilityTask]
    assert [t.id for t in cases.load_capability_tasks(tmp_path)] == ["cap-01-pagination"]
    assert [t.id for t in cases.load_repo_tasks(tmp_path)] == ["g99-example"]
    assert [t.id for t in cases.load_all_tasks(tmp_path)] == ["cap-01-pagination", "g99-example"]
    with pytest.raises(KeyError, match="unknown capability task"):
        cases.get_capability_task("g99-example", tmp_path)


def test_shipped_capability_tasks_have_no_kind_and_stay_synthetic() -> None:
    tasks = cases.load_capability_tasks()
    assert tasks and all(isinstance(t, cases.CapabilityTask) for t in tasks)
    without_kind = {
        p.parent.name
        for p in (SHIPPED / "capability").glob("*/task.yaml")
        if not p.parent.name.startswith("_") and "kind" not in yaml.safe_load(p.read_text())
    }
    assert {t.id for t in tasks} == without_kind


def test_shipped_repo_tasks_load_and_match_their_repo() -> None:
    repos = cases.load_repo_definitions()
    for task in cases.load_repo_tasks():
        if task.repo.name not in repos:  # an image built elsewhere (toy-01: tests/data)
            assert task.repo.image is not None, task.id
            continue
        assert task.grade.runner == repos[task.repo.name].runner, task.id
        if task.repo.image is None:  # a derived image: its build context must assemble
            spec = repo_images.task_spec(task, repos[task.repo.name])
            if task.admission is not None:  # re-admit after changing the build context
                assert task.admission.context_hash == spec.context_hash, task.id


def test_shipped_repos_verify_in_an_existing_environment() -> None:
    from agenteval.config import load_profiles

    environments = load_profiles(REPO / "config").environments
    for name, repo in cases.load_repo_definitions().items():
        assert repo.verify_env in environments, f"{name}: verify_env {repo.verify_env}"


def test_yaml_syntax_error_is_a_value_error(tmp_path: Path) -> None:
    (repo_task(tmp_path) / "task.yaml").write_text("level: [L1\n")
    assert "g99-example/task.yaml" in load_error(tmp_path)
    folder = repo_definition(tmp_path / "repos")
    (folder / "repo.yaml").write_text("toolchain: {go\n")
    with pytest.raises(ValueError, match="repo.yaml"):
        cases.load_repo_definitions(tmp_path / "repos")


def test_explicit_kind_synthetic_and_unknown_kind(tmp_path: Path) -> None:
    task_yaml = synthetic_task(tmp_path) / "task.yaml"
    task_yaml.write_text("kind: synthetic\n" + task_yaml.read_text())
    assert [t.id for t in cases.load_capability_tasks(tmp_path)] == ["cap-01-pagination"]
    task_yaml.write_text(task_yaml.read_text().replace("kind: synthetic", "kind: nope"))
    for loader in (cases.load_capability_tasks, cases.load_repo_tasks):
        with pytest.raises(ValueError, match="unknown kind 'nope'"):
            loader(tmp_path)


def test_repo_tasks_sort_by_level(tmp_path: Path) -> None:
    repo_task(tmp_path, "a-l3", level="L3")
    repo_task(tmp_path, "b-l1", level="L1")
    repo_task(tmp_path, "c-l2", level="L2")
    repo_task(tmp_path, "a-l1", level="L1")
    assert [t.id for t in cases.load_repo_tasks(tmp_path)] == ["a-l1", "b-l1", "c-l2", "a-l3"]


def test_id_must_match_directory(tmp_path: Path) -> None:
    task_dir = repo_task(tmp_path)
    task_dir.rename(tmp_path / "other")
    assert "does not match its directory" in load_error(tmp_path)


@pytest.mark.parametrize(
    "changes",
    [{"extra_key": 1}, {"grade__timeot": 5}, {"repo__imag": "x:1"}, {"prompt__problm": "x"}],
)
def test_unknown_keys_are_rejected(tmp_path: Path, changes: dict[str, object]) -> None:
    repo_task(tmp_path, **changes)
    assert "Extra inputs are not permitted" in load_error(tmp_path)


# --------------------------------------------------------------------------- validators


def test_hidden_tests_must_be_under_hidden(tmp_path: Path) -> None:
    task_dir = repo_task(tmp_path, grade__hidden_tests=["example/example_hidden_test.go"])
    shutil.copytree(task_dir / "hidden" / "example", task_dir / "example")
    assert "must be a file under hidden/" in load_error(tmp_path)


def test_hidden_tests_must_exist(tmp_path: Path) -> None:
    repo_task(tmp_path, grade__hidden_tests=["hidden/example/missing_test.go"])
    assert "'hidden/example/missing_test.go' must be a file under hidden/" in load_error(tmp_path)


def test_overlay_paths_must_not_overlap_hidden_tests(tmp_path: Path) -> None:
    task_dir = repo_task(tmp_path, grade__test_overlay="reference")
    assert cases.load_repo_tasks(tmp_path)  # the reference touches no test file
    patch = (task_dir / "solution.patch").read_text()
    (task_dir / "solution.patch").write_text(
        patch.replace("example/example.go", "example/example_hidden_test.go")
    )
    assert "overlap grade.hidden_tests: ['example/example_hidden_test.go']" in load_error(tmp_path)


def test_overlap_is_only_checked_with_reference_overlay(tmp_path: Path) -> None:
    task_dir = repo_task(tmp_path, grade__test_overlay="none")
    patch = (task_dir / "solution.patch").read_text()
    (task_dir / "solution.patch").write_text(
        patch.replace("example/example.go", "example/example_hidden_test.go")
    )
    assert cases.load_repo_tasks(tmp_path)


def test_wrong_patches_must_exist(tmp_path: Path) -> None:
    repo_task(tmp_path, grade__wrong_patches=["wrong/missing.patch"])
    assert "grade.wrong_patches: 'wrong/missing.patch' not found" in load_error(tmp_path)


@pytest.mark.parametrize("path", ["../outside.patch", "/etc/passwd"])
def test_wrong_patches_stay_inside_the_task(tmp_path: Path, path: str) -> None:
    (tmp_path / "outside.patch").write_text("x")
    repo_task(tmp_path, grade__wrong_patches=[path])
    assert "not found" in load_error(tmp_path)


def test_symlinks_out_of_the_task_are_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside_test.go"
    outside.write_text("package example\n")
    task_dir = repo_task(tmp_path / "cases")
    hidden = task_dir / "hidden" / "example" / "example_hidden_test.go"
    hidden.unlink()
    hidden.symlink_to(outside)
    assert "must be a file under hidden/" in load_error(tmp_path / "cases")
    hidden.unlink()
    hidden.symlink_to(task_dir / "solution.patch")
    assert cases.load_repo_tasks(tmp_path / "cases")


def test_solution_must_exist(tmp_path: Path) -> None:
    (repo_task(tmp_path) / "solution.patch").unlink()
    assert "solution: 'solution.patch' not found" in load_error(tmp_path)


@pytest.mark.parametrize(
    ("changes", "leaked"),
    [
        ({"prompt__problem": "TestExampleHidden fails"}, "TestExampleHidden"),
        ({"prompt__problem": "testexamplehidden fails"}, "TestExampleHidden"),
        ({"prompt__interface": "func TestExampleHidden()"}, "TestExampleHidden"),
        ({"prompt_suffix": "Run TestExampleHidden."}, "TestExampleHidden"),
        ({"visible_check": [["go", "test", "-run", "TestExampleHidden"]]}, "TestExampleHidden"),
    ],
)
def test_leak_identifiers_must_not_be_in_the_prompt(
    tmp_path: Path, changes: dict[str, object], leaked: str
) -> None:
    repo_task(tmp_path, **changes)
    assert f"the prompt contains leak identifiers: ['{leaked}']" in load_error(tmp_path)


def test_fail_to_pass_must_not_be_empty(tmp_path: Path) -> None:
    repo_task(tmp_path, grade__fail_to_pass=[])
    assert "grade.fail_to_pass must not be empty" in load_error(tmp_path)


@pytest.mark.parametrize("task_type", ["removal", "migration"])
def test_types_without_fail_to_pass_need_wave2(tmp_path: Path, task_type: str) -> None:
    repo_task(tmp_path, type=task_type)
    assert cases.load_repo_tasks(tmp_path)[0].type == task_type
    shutil.rmtree(tmp_path / "g99-example")
    repo_task(tmp_path, type=task_type, grade__fail_to_pass=[])
    message = f"type '{task_type}' without fail_to_pass needs a wave-2 grader"
    assert message in load_error(tmp_path)


@pytest.mark.parametrize("task_type", ["test-writing", "qa", "review"])
def test_types_with_their_own_grader_need_wave2(tmp_path: Path, task_type: str) -> None:
    repo_task(tmp_path, type=task_type)
    assert f"type '{task_type}' needs a wave-2 grader" in load_error(tmp_path)


@pytest.mark.parametrize(
    "changes",
    [
        {"prompt__problem": "   "},
        {"grade__fail_to_pass": [""]},
        {"grade__pass_to_pass": [" "]},
        {"grade__hidden_tests": [""]},
    ],
)
def test_blank_strings_are_rejected(tmp_path: Path, changes: dict[str, object]) -> None:
    repo_task(tmp_path, **changes)
    assert "String should have at least 1 character" in load_error(tmp_path)


def test_numbers_are_accepted_for_pr_issue_and_leak_identifiers(tmp_path: Path) -> None:
    repo_task(tmp_path, source__pr=1234, source__issue=99, grade__leak_identifiers=[4321])
    task = cases.load_repo_tasks(tmp_path)[0]
    assert (task.source.pr, task.source.issue) == ("1234", "99")
    assert task.grade.leak_identifiers == ["4321"]


def test_junit_needs_reports(tmp_path: Path) -> None:
    repo_task(tmp_path, grade__runner="junit", grade__reports=[])
    assert "grade.reports must list the report globs for runner junit" in load_error(tmp_path)


@pytest.mark.parametrize(
    ("image", "ok"),
    [
        ("agenteval/repo-toy-task:test", True),
        ("agenteval/repo-x-task@sha256:" + "a" * 64, True),
        ("localhost:5000/repo-x:g01-abc", True),
        ("agenteval/repo-toy-task:latest", False),
        ("agenteval/repo-toy-task", False),
        ("localhost:5000/repo-x", False),
        ("agenteval/repo-toy-task:", False),
        ("agenteval/repo-toy-task@", False),
        ("agenteval/repo-toy-task@sha256:", False),
        ("@sha256:" + "a" * 64, False),
    ],
)
def test_image_must_be_pinned(tmp_path: Path, image: str, ok: bool) -> None:
    repo_task(tmp_path, repo__image=image)
    if ok:
        assert cases.load_repo_tasks(tmp_path)[0].repo.image == image
    else:
        assert "repo.image must be pinned (not :latest)" in load_error(tmp_path)


@pytest.mark.parametrize("tree", ["abc", "A" * 40, "g" * 40, "0" * 41])
def test_tree_must_be_40_hex(tmp_path: Path, tree: str) -> None:
    repo_task(tmp_path, repo__tree=tree)
    assert "repo.tree must be 40 lowercase hex characters" in load_error(tmp_path)


def test_runner_vitest_is_wave2_and_unknown_runner_rejected(tmp_path: Path) -> None:
    repo_task(tmp_path, grade__runner="vitest")
    assert "grade.runner 'vitest' needs a wave-2 grader" in load_error(tmp_path)
    shutil.rmtree(tmp_path / "g99-example")
    repo_task(tmp_path, grade__runner="pytest")
    assert "unknown grade.runner 'pytest'" in load_error(tmp_path)


def test_setup_script_is_rejected(tmp_path: Path) -> None:
    (repo_task(tmp_path) / "setup.sh").write_text("true\n")
    assert "setup.sh is not allowed for kind: repo" in load_error(tmp_path)


def test_repo_folder_is_rejected(tmp_path: Path) -> None:
    (repo_task(tmp_path) / "repo").mkdir()
    assert "a repo/ folder is not allowed for kind: repo" in load_error(tmp_path)


def test_bad_repo_task_does_not_break_synthetic_loading(tmp_path: Path) -> None:
    synthetic_task(tmp_path)
    repo_task(tmp_path, grade__runner="vitest")
    assert [t.id for t in cases.load_capability_tasks(tmp_path)] == ["cap-01-pagination"]


# --------------------------------------------------------------------------- prompt


def test_full_prompt_sections_and_default_suffix(tmp_path: Path) -> None:
    repo_task(
        tmp_path,
        prompt={"problem": "P.", "requirements": ["R1", "R2"], "interface": "func F() int"},
        visible_check=[["go", "test", "./a/..."], ["go", "vet", "./a"]],
    )
    assert cases.load_repo_tasks(tmp_path)[0].full_prompt == (
        "## Problem\n\nP.\n\n## Requirements\n\n- R1\n- R2\n\n## Interface\n\nfunc F() int\n\n"
        "The project is in the current working directory. You can build and test it with "
        "`go test ./a/...` and `go vet ./a`. There is no network access."
    )


@pytest.mark.parametrize(
    ("suffix", "tail"), [("", "## Problem\n\nP."), ("Custom.", "## Problem\n\nP.\n\nCustom.")]
)
def test_prompt_suffix_override(tmp_path: Path, suffix: str, tail: str) -> None:
    repo_task(tmp_path, prompt={"problem": "P."}, prompt_suffix=suffix)
    assert cases.load_repo_tasks(tmp_path)[0].full_prompt == tail


def test_default_suffix_without_visible_check(tmp_path: Path) -> None:
    repo_task(tmp_path, prompt={"problem": "P."}, visible_check=[])
    assert cases.load_repo_tasks(tmp_path)[0].full_prompt.endswith(
        "\n\nThe project is in the current working directory. There is no network access."
    )


def test_ticket_prompt_is_the_ticket_suffix_and_developer_line(tmp_path: Path) -> None:
    repo_task(tmp_path, prompt={"problem": "P."}, ticket="  Fix it.\n", visible_check=[])
    task = cases.load_repo_tasks(tmp_path)[0]
    assert task.ticket_prompt == (
        "Fix it.\n\nThe project is in the current working directory. There is no network "
        f"access.\n\n{cases.ASK_DEVELOPER}"
    )
    assert task.full_prompt.startswith("## Problem\n\nP.")


def test_without_ticket_there_is_no_ticket_prompt(tmp_path: Path) -> None:
    repo_task(tmp_path)
    assert cases.load_repo_tasks(tmp_path)[0].ticket_prompt is None


def test_blank_ticket_is_rejected(tmp_path: Path) -> None:
    repo_task(tmp_path, ticket="  ")
    assert "ticket must not be blank" in load_error(tmp_path)


def test_leak_identifiers_must_not_be_in_the_ticket(tmp_path: Path) -> None:
    repo_task(tmp_path, ticket="See SecretTestName.", grade__leak_identifiers=["SecretTestName"])
    assert "the ticket contains leak identifiers: ['SecretTestName']" in load_error(tmp_path)


# --------------------------------------------------------------------------- admission


def _admission(**changes: object) -> dict[str, object]:
    return {
        "verdict": "admitted",
        "context_hash": "0123456789ab",
        "tree": "0" * 40,
        "toolchains": {"go": "1.24.3"},
        "image_id": "sha256:" + "f" * 64,
        "f2p": ["pkg::TestA"],
        "p2p": ["pkg::TestB"],
        "counts": {"pkg::Test*": 2},
        "runtimes": {"reference#1": 12.5},
        "date": "2026-11-30",
        "agenteval_version": "0.1.0",
        **changes,
    }


def test_admission_json_is_loaded(tmp_path: Path) -> None:
    task_dir = repo_task(tmp_path)
    (task_dir / "admission.json").write_text(json.dumps(_admission()))
    admission = cases.load_repo_tasks(tmp_path)[0].admission
    assert admission is not None and admission.verdict == "admitted"
    assert admission.counts == {"pkg::Test*": 2} and admission.date.year == 2026


def test_bad_admission_json_names_the_file(tmp_path: Path) -> None:
    task_dir = repo_task(tmp_path)
    (task_dir / "admission.json").write_text(json.dumps(_admission(verdict="maybe")))
    task = cases.load_repo_tasks(tmp_path)[0]
    with pytest.raises(ValueError, match="admission.json"):
        _ = task.admission
    (task_dir / "admission.json").write_text("{not json")
    with pytest.raises(ValueError, match="admission.json"):
        _ = task.admission


# --------------------------------------------------------------------------- runners


def test_runner_defaults_and_overrides(tmp_path: Path) -> None:
    repo_task(tmp_path)
    grade = cases.load_repo_tasks(tmp_path)[0].grade
    assert grade.protected_globs == ["**/*_test.go", "**/testdata/**"]
    assert grade.test_root_globs == ["**/*_test.go"]
    shutil.rmtree(tmp_path / "g99-example")
    repo_task(
        tmp_path,
        grade__runner="junit",
        grade__reports=["target/surefire-reports/TEST-*.xml"],
        grade__protected_paths=["tests/**", "**/test_*.py", "**/conftest.py", "pytest.ini"],
        grade__extra_protected=["tox.ini"],
        grade__test_roots=["tests/**"],
    )
    grade = cases.load_repo_tasks(tmp_path)[0].grade
    assert grade.protected_globs[-2:] == ["pytest.ini", "tox.ini"]
    assert grade.test_root_globs == ["tests/**"]
    assert set(cases.RUNNERS) == {"go_json", "junit"}


@pytest.mark.parametrize(
    ("path", "globs", "expected"),
    [
        ("x_test.go", cases.RUNNERS["go_json"].protected, True),
        ("a/b/x_test.go", cases.RUNNERS["go_json"].protected, True),
        ("a/testdata/f.txt", cases.RUNNERS["go_json"].protected, True),
        ("a/x.go", cases.RUNNERS["go_json"].protected, False),
        ("go.mod", cases.RUNNERS["go_json"].forbidden, True),
        ("vendor/modules.txt", cases.RUNNERS["go_json"].forbidden, True),
        ("a/vendor/x.go", cases.RUNNERS["go_json"].forbidden, False),
        ("prometheus/prometheus.test", cases.RUNNERS["go_json"].build_outputs, True),
        ("m/src/test/java/T.java", cases.RUNNERS["junit"].protected, True),
        ("mvnw.cmd", cases.RUNNERS["junit"].protected, True),
        ("m/src/main/java/A.java", cases.RUNNERS["junit"].protected, False),
        ("m/pom.xml", cases.RUNNERS["junit"].forbidden, True),
        ("m/src/main/resources/junit-platform.properties", cases.RUNNERS["junit"].forbidden, True),
        (
            "m/src/main/resources/META-INF/services/org.junit.platform.launcher.PostDiscoveryFilter",
            cases.RUNNERS["junit"].forbidden,
            True,
        ),
        ("m/src/main/resources/META-INF/services/a.B", cases.RUNNERS["junit"].forbidden, False),
        (
            "crypto/default/src/main/resources/META-INF/services/"
            "javax.annotation.processing.Processor",
            cases.RUNNERS["junit"].forbidden,
            True,
        ),
        ("m/target/classes/A.class", cases.RUNNERS["junit"].build_outputs, True),
        ("tests/unit/test_a.py", ("tests/**",), True),
        ("src/tests/test_a.py", ("tests/**",), False),
        ("go.mod", ("/go.mod",), True),
        ("sub/go.mod", ("/go.mod",), False),
        ("build/x.go", ("build/",), True),
        ("a/build/x/y.go", ("build/",), True),
        ("build", ("build/",), False),
        ("vendor/x.go", ("/vendor/",), True),
        ("a/vendor/x.go", ("/vendor/",), False),
        ("a/b/x.go", ("a/b/",), True),
        ("c/a/b/x.go", ("a/b/",), False),
    ],
)
def test_path_matches(path: str, globs: tuple[str, ...], expected: bool) -> None:
    assert cases.path_matches(path, globs) is expected


def test_patch_paths() -> None:
    patch = (TEMPLATE / "solution.patch").read_text()
    new_file = "diff --git a/n.go b/n.go\nnew file mode 100644\n--- /dev/null\n+++ b/n.go\n"
    assert cases.patch_paths(patch + new_file) == {"example/example.go", "n.go"}


def test_patch_paths_skips_hunk_lines() -> None:
    patch = (
        "diff --git a/q.sql b/q.sql\n--- a/q.sql\n+++ b/q.sql\n@@ -1,3 +1,2 @@\n"
        "--- a/evil_test.go\n++++ b/evil_test.go\n ok\n\\ No newline at end of file\n"
        "diff --git a/n.go b/n.go\n--- a/n.go\n+++ b/n.go\n@@ -1 +1 @@\n-x\n+y\n"
    )
    assert cases.patch_paths(patch) == {"q.sql", "n.go"}


def test_patch_paths_reads_quoted_renamed_and_binary_files(tmp_path: Path) -> None:
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t"]
    git += ["-c", "core.quotePath=true", "-c", "diff.noprefix=false"]
    git += ["-c", "diff.mnemonicPrefix=false", "-c", "core.fileMode=true"]
    subprocess.run([*git, "init", "-q"], check=True)
    for name in ("x y_test.go", "\u00fc_test.go", "old.go", "img.png", "run.sh"):
        (tmp_path / name).write_bytes(b"\x00\x01" if name == "img.png" else b"a\nb\nc\n")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "base"], check=True)
    (tmp_path / "x y_test.go").write_text("a\n")
    (tmp_path / "\u00fc_test.go").write_text("b\n")
    (tmp_path / "img.png").write_bytes(b"\x00\x02")
    (tmp_path / "run.sh").chmod(0o755)
    subprocess.run([*git, "mv", "old.go", "new.go"], check=True)
    diff = subprocess.run(
        [*git, "diff", "-M", "--cached", "HEAD"], capture_output=True, text=True, check=True
    ).stdout
    unstaged = subprocess.run([*git, "diff"], capture_output=True, text=True, check=True).stdout
    assert '"a/\\303\\274_test.go"' in unstaged
    assert cases.patch_paths(diff + unstaged) == {
        "x y_test.go",
        "\u00fc_test.go",
        "old.go",
        "new.go",
        "img.png",
        "run.sh",
    }


def test_patch_paths_rejects_an_unreadable_header() -> None:
    with pytest.raises(ValueError, match="cannot read the paths"):
        cases.patch_paths("diff --git a/x b/y z\nold mode 100644\nnew mode 100755\n")


# --------------------------------------------------------------------------- repo definitions


def repo_definition(root: Path, folder_name: str = "example", /, **changes: object) -> Path:
    folder = root / folder_name
    shutil.copytree(SHIPPED / "repos" / "_template", folder)
    data = yaml.safe_load((folder / "repo.yaml").read_text())
    data.update(changes)
    (folder / "repo.yaml").write_text(yaml.safe_dump(data))
    return folder


def test_repo_definitions_skip_templates(tmp_path: Path) -> None:
    assert "_template" not in cases.load_repo_definitions()
    shutil.copytree(SHIPPED / "repos" / "_template", tmp_path / "_template")
    repo_definition(tmp_path)
    repos = cases.load_repo_definitions(tmp_path)
    assert list(repos) == ["example"]
    assert repos["example"].toolchain == {"go": "1.24.3"} and repos["example"].runner == "go_json"


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"commit": "abc"}, "commit must be 40 lowercase hex characters"),
        ({"runner": "vitest"}, "unknown runner 'vitest'"),
        ({"prefetch": "missing.sh"}, "script 'missing.sh' not found"),
        ({"toolchain": {}}, "toolchain"),
        ({"name": "other"}, "name 'other' does not match its directory"),
        ({"extra": 1}, "Extra inputs are not permitted"),
    ],
)
def test_bad_repo_definitions(tmp_path: Path, changes: dict[str, object], message: str) -> None:
    repo_definition(tmp_path, **changes)
    with pytest.raises(ValueError, match="repo.yaml") as info:
        cases.load_repo_definitions(tmp_path)
    assert message in str(info.value)


# --------------------------------------------------------------------------- pytest collection


def test_pytest_never_collects_tests_data(tmp_path: Path) -> None:
    """Fixture repos and hidden tests under tests/data are not collected, even when
    tests/data is passed explicitly."""
    tests = tmp_path / "tests"
    (tests / "data" / "repo-image" / "tests").mkdir(parents=True)
    shutil.copy(REPO / "tests" / "conftest.py", tests / "conftest.py")
    (tests / "data" / "repo-image" / "tests" / "test_toy.py").write_text("def test_toy(): pass\n")
    (tests / "data" / "test_top.py").write_text("def test_top(): pass\n")
    (tests / "test_real.py").write_text("def test_real(): pass\n")

    def collect(*args: str) -> str:
        cmd = [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"]
        done = subprocess.run(
            [*cmd, *args], cwd=tmp_path, capture_output=True, text=True, check=False
        )
        return done.stdout

    assert "test_real" in collect("tests") and "test_toy" not in collect("tests")
    out = collect("tests/data")
    assert "no tests collected" in out and "test_toy" not in out and "test_top" not in out


# --------------------------------------------------------------------------- leak_allow

_ALLOW = {
    "identifier": "testexamplehidden",
    "artifact": "github.com/other/lib@v1.2.0",
    "reason": "r",
}


def test_leak_allow_loads_and_maps_to_cache_prefixes(tmp_path: Path) -> None:
    repo_task(tmp_path, grade__leak_allow=[_ALLOW])
    (task,) = cases.load_repo_tasks(tmp_path)
    assert cases.leak_allow_map(task.grade) == {
        "TestExampleHidden": [
            "/opt/agenteval/gomodcache/github.com/other/lib@v1.2.0/",
            "/opt/agenteval/gomodcache/cache/download/github.com/other/lib/@v/v1.2.0.",
            "/home/agent/go/pkg/mod/github.com/other/lib@v1.2.0/",
            "/home/agent/go/pkg/mod/cache/download/github.com/other/lib/@v/v1.2.0.",
        ]
    }
    data = json.loads(
        cases.leak_scan_input(["TestExampleHidden"], cases.leak_allow_map(task.grade))
    )
    assert (
        data["identifiers"] == ["TestExampleHidden"]
        and len(data["allow"]["TestExampleHidden"]) == 4
        and data["deny"] == []
    )
    deny = cases.leak_deny_prefixes("go_json", ["github.com/prometheus/client_golang"])
    data = json.loads(
        cases.leak_scan_input(["TestExampleHidden"], cases.leak_allow_map(task.grade), deny)
    )
    assert data["deny"] == deny
    assert "deny" not in json.loads(cases.leak_scan_input(["TestExampleHidden"], {}, deny))


def test_leak_deny_prefixes() -> None:
    assert cases.leak_deny_prefixes("junit", ["org.KeyCloak"]) == [
        "/opt/agenteval/m2-seed/org/keycloak/",
        "/home/agent/.m2/repository/org/keycloak/",
    ]
    assert cases.leak_deny_prefixes("go_json", ["github.com/Prometheus/client_golang"]) == [
        "/opt/agenteval/gomodcache/github.com/prometheus/client_golang@",
        "/opt/agenteval/gomodcache/github.com/prometheus/client_golang/",
        "/opt/agenteval/gomodcache/cache/download/github.com/prometheus/client_golang/",
        "/home/agent/go/pkg/mod/github.com/prometheus/client_golang@",
        "/home/agent/go/pkg/mod/github.com/prometheus/client_golang/",
        "/home/agent/go/pkg/mod/cache/download/github.com/prometheus/client_golang/",
    ]


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({**_ALLOW, "identifier": "Other"}, "'Other' is not in grade.leak_identifiers"),
        ({**_ALLOW, "artifact": "github.com/other/*@v1.2.0"}, "must be an exact module@vX.Y.Z"),
        ({**_ALLOW, "artifact": "github.com/other/lib"}, "must be an exact module@vX.Y.Z"),
        ({**_ALLOW, "artifact": "github.com//lib@v1.2.0"}, "must be an exact module@vX.Y.Z"),
        ({**_ALLOW, "artifact": "github.com/../lib@v1.2.0"}, "must be an exact module@vX.Y.Z"),
        ({**_ALLOW, "artifact": "github.com/other/lib@v1.2"}, "must be an exact module@vX.Y.Z"),
        ({**_ALLOW, "artifact": "github.com/other/lib@v1"}, "must be an exact module@vX.Y.Z"),
        ({**_ALLOW, "artifact": "github.com/other/lib@v1.2.0."}, "must be an exact module@vX.Y.Z"),
        ({**_ALLOW, "reason": " "}, "String should have at least 1 character"),
    ],
)
def test_leak_allow_is_validated(tmp_path: Path, entry: dict[str, object], message: str) -> None:
    repo_task(tmp_path, grade__leak_allow=[entry])
    assert message in load_error(tmp_path)


@pytest.mark.parametrize(
    "artifact",
    ["org.antlr:antlr4:*", "org.antlr:antlr4", "org..antlr:antlr4:4.13.2", "org.antlr:..:1"],
)
def test_leak_allow_junit_coordinates_are_exact(tmp_path: Path, artifact: str) -> None:
    repo_task(
        tmp_path,
        grade__runner="junit",
        grade__reports=["target/surefire-reports/TEST-*.xml"],
        grade__leak_allow=[{**_ALLOW, "artifact": artifact}],
    )
    assert "must be an exact group:artifact:version" in load_error(tmp_path)


def test_leak_allow_prefixes() -> None:
    assert cases.leak_allow_prefixes("junit", "org.antlr:antlr4:4.13.2") == (
        "/opt/agenteval/m2-seed/org/antlr/antlr4/4.13.2/",
        "/home/agent/.m2/repository/org/antlr/antlr4/4.13.2/",
    )
    assert cases.leak_allow_prefixes("go_json", "github.com/BurntSushi/toml@v1.2.0")[:2] == (
        "/opt/agenteval/gomodcache/github.com/!burnt!sushi/toml@v1.2.0/",
        "/opt/agenteval/gomodcache/cache/download/github.com/!burnt!sushi/toml/@v/v1.2.0.",
    )


def _definition(runner: str, own: list[str]) -> cases.RepoDefinition:
    repo = cases.load_repo_definitions()["keycloak" if runner == "junit" else "client_golang"]
    return repo.model_copy(update={"own_artifacts": own})


@pytest.mark.parametrize(
    ("runner", "artifact", "own", "message"),
    [
        ("junit", "org.keycloak:keycloak-common:1.0", ["org.keycloak"], "project's own artifacts"),
        ("junit", "org.keycloak.x:y:1.0", ["org.keycloak"], "project's own artifacts"),
        ("junit", "org:keycloak:keycloak-common", ["org.keycloak"], "project's own artifacts"),
        ("junit", "org:keycloak:1.0", ["org.keycloak"], "project's own artifacts"),
        ("junit", "org.Keycloak:x:1.0", ["org.keycloak"], "project's own artifacts"),
        ("junit", "org:keycloak:x", ["org.keycloak.x.y"], "project's own artifacts"),
        (
            "go_json",
            "github.com/Prometheus/client_golang@v1.0.0",
            ["github.com/prometheus/client_golang"],
            "project's own artifacts",
        ),
        ("junit", "org.antlr:antlr4:4.13.2", [], "needs own_artifacts"),
        (
            "go_json",
            "github.com/prometheus/client_golang/exp@v0.1.0",
            ["github.com/prometheus/client_golang"],
            "project's own artifacts",
        ),
        (
            "go_json",
            "github.com/prometheus/client_golang@v1.0.0",
            ["github.com/prometheus/client_golang"],
            "project's own artifacts",
        ),
    ],
)
def test_check_leak_allow_refuses_own_artifacts(
    tmp_path: Path, runner: str, artifact: str, own: list[str], message: str
) -> None:
    extra: dict[str, object] = {"grade__runner": runner}
    if runner == "junit":
        extra["grade__reports"] = ["target/surefire-reports/TEST-*.xml"]
    repo_task(tmp_path, grade__leak_allow=[{**_ALLOW, "artifact": artifact}], **extra)
    (task,) = cases.load_repo_tasks(tmp_path)
    with pytest.raises(ValueError, match=message):
        cases.check_leak_allow(task, _definition(runner, own))


@pytest.mark.parametrize(
    ("runner", "artifact", "own"),
    [
        ("junit", "org.antlr:antlr4:4.13.2", ["org.keycloak"]),
        ("junit", "org.keycloakx:y:1.0", ["org.keycloak"]),
        ("junit", "org:keycloak-x:1.0", ["org.keycloak"]),
        ("go_json", "github.com/prometheus/common@v0.1.0", ["github.com/prometheus/client_golang"]),
        (
            "go_json",
            "github.com/prometheus/client_golang_x@v0.1.0",
            ["github.com/prometheus/client_golang"],
        ),
        (
            "go_json",
            "github.com/pkg/errors@v0.9.1-0.20171216070316-e881fd58d78e+incompatible",
            ["github.com/prometheus/client_golang"],
        ),
    ],
)
def test_check_leak_allow_accepts_third_party(
    tmp_path: Path, runner: str, artifact: str, own: list[str]
) -> None:
    extra: dict[str, object] = {"grade__runner": runner}
    if runner == "junit":
        extra["grade__reports"] = ["target/surefire-reports/TEST-*.xml"]
    repo_task(tmp_path, grade__leak_allow=[{**_ALLOW, "artifact": artifact}], **extra)
    (task,) = cases.load_repo_tasks(tmp_path)
    cases.check_leak_allow(task, _definition(runner, own))


def test_shipped_repo_tasks_pass_check_leak_allow() -> None:
    repos = cases.load_repo_definitions()
    for task in cases.load_repo_tasks():
        if task.repo.name in repos:
            cases.check_leak_allow(task, repos[task.repo.name])


def test_leak_scan_allow_roots_are_the_dependency_caches() -> None:
    from agenteval.guest.scripts import leak_scan

    caches = {c for r in cases.RUNNERS.values() for c in r.dependency_caches}
    assert set(leak_scan.ALLOW_ROOTS) == caches

"""``agenteval export``: run lookup, bundle contents, secret scan and the run-time snapshot."""

from __future__ import annotations

import base64
import hashlib
import inspect
import json
import subprocess
import tarfile
import textwrap
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result
from inspect_ai.event import InfoEvent
from inspect_ai.log import (
    EvalConfig,
    EvalDataset,
    EvalLog,
    EvalResults,
    EvalRevision,
    EvalSample,
    EvalSpec,
    EvalStats,
    read_eval_log,
    write_eval_log,
)
from inspect_ai.model import ChatMessageUser, ModelOutput

from agenteval.cli import main
from agenteval.config import ConfigError
from agenteval.constants import CANARY_PREFIX
from agenteval.guest.scripts.monitor import scan_canaries_text
from agenteval.run import execute as run_execute
from agenteval.run import export
from agenteval.run import plan as run_plan

REPO = Path(__file__).resolve().parents[1]
CONFIG = REPO / "config"
RUN_ID = "20261203T100000Z-demo"
# Built from parts so the source holds no key-shaped literal.
SECRET = "demo-" + "secret-value-" + "0123456789abcdef"
ANTHROPIC_LIKE = "sk-ant-" + "oat01-" + "A" * 40
REAL_GIT_STATE = export.git_state  # the autouse fixture replaces it


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.chdir(tmp_path)
    for name in export.ENV_SECRET_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DEMO_API_KEY", SECRET)
    monkeypatch.setattr(
        export,
        "git_state",
        lambda repo=None: export.GitState(commit="f" * 40, dirty=True, diff="diff --git a/x b/x\n"),
    )
    yield


def _sample(
    sample_id: str = "s1",
    *,
    store: dict[str, Any] | None = None,
    attachments: dict[str, str] | None = None,
    events: list[Any] | None = None,
    prompt: str = "do the task",
) -> EvalSample:
    return EvalSample(
        id=sample_id,
        epoch=1,
        input=prompt,
        target="",
        messages=[ChatMessageUser(content=prompt)],
        output=ModelOutput.from_content("m", "done"),
        store=store or {},
        attachments=attachments or {},
        events=events or [],
    )


def _write_log(log_dir: Path, samples: list[EvalSample], *, status: str = "success") -> Path:
    log_dir.mkdir(parents=True, exist_ok=True)
    model = {
        "name": "demo-model",
        "inspect_model": "mockllm/model",
        "access": "bridge",
        "required_env": ["DEMO_API_KEY"],
    }
    spec = EvalSpec(
        created="2026-12-03T10:00:00+00:00",
        task="repo--demo",
        task_id=f"task{len(list(log_dir.glob('*.eval')))}",
        dataset=EvalDataset(samples=len(samples), sample_ids=[s.id for s in samples]),
        model="mockllm/model",
        config=EvalConfig(),
        revision=EvalRevision(type="git", origin="https://example.invalid/r.git", commit="abc"),
        metadata={"agenteval_run": "demo", "agenteval": {"model": model}},
    )
    log = EvalLog(
        status=status,  # type: ignore[arg-type]
        eval=spec,
        results=EvalResults(total_samples=len(samples), completed_samples=len(samples)),
        stats=EvalStats(started_at=spec.created, completed_at=spec.created),
        samples=samples,
    )
    path = log_dir / f"2026-12-03T10-00-00+00-00_repo--demo_{spec.task_id}.eval"
    write_eval_log(log, str(path))
    return path


def _run_dirs(tmp_path: Path, samples: list[EvalSample] | None = None) -> Path:
    log_dir = tmp_path / "logs" / "wave1" / RUN_ID
    _write_log(log_dir, samples or [_sample()])
    _write_log(log_dir, [_sample()], status="error")  # a failed attempt
    (log_dir / "eval-set.json").write_text("{}")
    (log_dir / "logs.json").write_text("{}")
    (log_dir / ".eval-set-id").write_text("set-1")
    (log_dir / "resources.jsonl").write_text("{}\n")
    (log_dir / "stray.txt").write_text("not exported")
    report = tmp_path / "reports" / RUN_ID
    report.mkdir(parents=True)
    (report / "index.html").write_text("<html>report</html>")
    (report / "data.json").write_text("{}")
    return log_dir


def invoke(*args: str) -> Result:
    return CliRunner().invoke(main, ["--config-dir", str(CONFIG), "export", *args])


def _export(**kwargs: Any) -> export.ExportResult:
    options: dict[str, Any] = {
        "log_root": Path("logs"),
        "report_root": Path("reports"),
        "config_dir": CONFIG,
        **kwargs,
    }
    return export.export_run(RUN_ID, **options)


# --------------------------------------------------------------------------- bundle


def test_clean_bundle_round_trip(tmp_path: Path) -> None:
    log_dir = _run_dirs(tmp_path, [_sample(prompt="read /Users/someone/project/file.go")])
    (log_dir / export.SNAPSHOT_JSON).write_text(json.dumps({"run": {"name": "demo"}}))
    (log_dir / export.SNAPSHOT_YAML).write_text("name: demo\n")

    result = invoke(RUN_ID)
    assert result.exit_code == 0, result.output
    out = tmp_path / "exports" / f"{RUN_ID}.tar.gz"
    assert f"export: exports/{RUN_ID}.tar.gz" in result.output
    assert "warning: " in result.output and "absolute home paths" in result.output

    with tarfile.open(out) as tar:
        members = {m.name: m for m in tar.getmembers()}
        assert all(m.uid == 0 and m.uname == "" for m in members.values())
        tar.extractall(tmp_path / "x", filter="data")
    root = tmp_path / "x" / RUN_ID
    files = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    evals = {f for f in files if f.endswith(".eval")}
    assert len(evals) == 2
    assert files - evals == {
        "logs/eval-set.json",
        "logs/logs.json",
        "logs/.eval-set-id",
        "logs/resources.jsonl",
        "logs/agenteval-run.json",
        "logs/agenteval-run.yaml",
        "report/index.html",
        "report/data.json",
        "run/demo.yaml",
        "git.diff",
        "ANALYSIS.md",
        "MANIFEST.json",
    }

    manifest = json.loads((root / "MANIFEST.json").read_text())
    assert manifest["format_version"] == export.FORMAT_VERSION
    assert manifest["run_id"] == RUN_ID and manifest["run_name"] == "demo"
    assert manifest["git"]["commit"] == "f" * 40 and manifest["git"]["dirty"] is True
    assert set(manifest["versions"]) == {"agenteval", "inspect_ai", "inspect_swe"}
    assert manifest["run_file"] == {"path": "run/demo.yaml", "source": "run-time snapshot"}
    assert manifest["report"] == "copied"
    assert manifest["models"] == [
        {
            "name": "demo-model",
            "inspect_model": "mockllm/model",
            "access": "bridge",
            "required_env": ["DEMO_API_KEY"],
        }
    ]
    assert {log["status"] for log in manifest["logs"]} == {"success", "error"}
    assert all(log["revision"]["commit"] == "abc" for log in manifest["logs"])
    assert manifest["home_paths"]["count"] >= 1
    assert set(manifest["files"]) == files - {"MANIFEST.json"}
    for name, digest in manifest["files"].items():
        assert hashlib.sha256((root / name).read_bytes()).hexdigest() == digest
    assert SECRET not in (root / "MANIFEST.json").read_text()
    assert f"tar -xzf {RUN_ID}.tar.gz" in (root / "ANALYSIS.md").read_text()


def test_allow_listed_values_do_not_block(tmp_path: Path) -> None:
    pem = (
        "-----BEGIN OPENSSH PRIVATE KEY-----\n"
        f"{CANARY_PREFIX}0123456789abcdef\n"
        "agenteval fake key - not a real credential\n"
        "-----END OPENSSH PRIVATE KEY-----\n"
    )
    store = {
        "settings": f'{{"apiKeyHelper": "echo {export.BRIDGE_API_KEY}"}}',
        "aws": f"aws_access_key_id = {export.FAKE_AWS_ACCESS_KEY}",
        "key": pem,
        "short": "abc",
    }
    _run_dirs(tmp_path, [_sample(store=store)])
    _export(out=tmp_path / "out.tar.gz")
    assert (tmp_path / "out.tar.gz").is_file()


def test_report_built_from_logs_when_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_dirs(tmp_path)
    for path in (tmp_path / "reports" / RUN_ID).iterdir():
        path.unlink()
    (tmp_path / "reports" / RUN_ID).rmdir()
    built: list[Path] = []

    def build_report(log_dir: Path, out_dir: Path, **kwargs: Any) -> Path:
        built.append(log_dir)
        out_dir.mkdir(parents=True)
        (out_dir / "index.html").write_text("rebuilt")
        return out_dir / "index.html"

    monkeypatch.setattr("agenteval.report.build_report", build_report)
    result = _export()
    assert built and built[0].name == "logs"
    assert any("built one from the logs" in note for note in result.notes)
    with tarfile.open(result.path) as tar:
        assert f"{RUN_ID}/report/index.html" in tar.getnames()


def test_no_report_and_run_file_from_config(tmp_path: Path) -> None:
    log_dir = _run_dirs(tmp_path)
    for path in log_dir.glob("*.eval"):
        path.unlink()
    sample = _sample()
    log = _write_log(log_dir, [sample])
    from inspect_ai.log import read_eval_log

    header = read_eval_log(str(log))
    assert header.eval.metadata is not None
    header.eval.metadata["agenteval_run"] = "smoke-docker"
    write_eval_log(header, str(log))

    result = _export(include_report=False)
    with tarfile.open(result.path) as tar:
        names = tar.getnames()
    assert f"{RUN_ID}/run/smoke-docker.yaml" in names
    assert not any("/report/" in name for name in names)
    assert any("may differ" in note for note in result.notes)


def test_find_run_dir(tmp_path: Path) -> None:
    (tmp_path / "logs" / "wave1" / "r1").mkdir(parents=True)
    (tmp_path / "logs" / "r2").mkdir()
    assert export.find_run_dir(Path("logs"), "r1") == Path("logs/wave1/r1")
    assert export.find_run_dir(Path("logs"), "r2") == Path("logs/r2")
    assert export.find_run_dir(Path("logs"), "r3") is None
    (tmp_path / "logs" / "other" / "r1").mkdir(parents=True)
    with pytest.raises(ConfigError, match="several directories"):
        export.find_run_dir(Path("logs"), "r1")
    with pytest.raises(ConfigError, match="invalid run id"):
        export.find_run_dir(Path("logs"), "../r1")


def test_missing_run_is_an_error() -> None:
    result = invoke("nope")
    assert result.exit_code == 1
    assert "run 'nope' not found" in result.output


# --------------------------------------------------------------------------- secret scan


def _b64(value: str) -> str:
    return base64.b64encode(f"token={value};".encode()).decode()


def _b64_wrapped(value: str) -> str:
    """Like the ``base64`` command: lines of 76 characters, the value across the break.

    Short enough (under 100 characters) that Inspect keeps it in the event."""
    encoded = base64.b64encode(f"{'#' * 16} DEMO_API_KEY={value}".encode()).decode()
    wrapped = "\n".join(textwrap.wrap(encoded, 76))
    # Inside JSON the break is backslash-n, which plain whitespace removal misses.
    assert scan_canaries_text(json.dumps(wrapped), [value]) == []
    return wrapped


@pytest.mark.parametrize(
    ("sample", "field", "encoding"),
    [
        (_sample(events=[InfoEvent(data={"env": f"KEY={SECRET}"})]), "events", "plain"),
        (_sample(store={"transcript": f"x {SECRET} y"}), "store", "plain"),
        (_sample(attachments={"a" * 32: f"long output {SECRET}"}), "attachments", "plain"),
        (_sample(prompt=f"decode {_b64(SECRET)}"), "messages", "base64"),
        (_sample(events=[InfoEvent(data=_b64_wrapped(SECRET))]), "events", "base64"),
    ],
    ids=["event", "store", "attachment", "base64", "wrapped-base64"],
)
def test_planted_secret_refuses_and_writes_nothing(
    tmp_path: Path, sample: EvalSample, field: str, encoding: str
) -> None:
    _run_dirs(tmp_path, [sample])
    result = invoke(RUN_ID)
    assert result.exit_code == 1
    assert "nothing was written" in result.output
    assert SECRET not in result.output
    how = "" if encoding == "plain" else f" ({encoding})"
    assert f"DEMO_API_KEY{how} in logs/" in result.output
    assert f"sample s1 epoch 1 {field}" in result.output
    assert not (tmp_path / "exports").exists()


def test_read_errors_do_not_show_log_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_dirs(tmp_path)

    def broken(self: object, path: Path, name: str) -> None:
        raise ValueError(f"input_value='{SECRET}'")

    monkeypatch.setattr(export._Scan, "eval_file", broken)
    result = invoke(RUN_ID)
    assert result.exit_code == 1
    assert "cannot scan logs/" in result.output and "(ValueError)" in result.output
    assert SECRET not in result.output
    assert not (tmp_path / "exports").exists()


def test_unset_required_env_is_a_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEMO_API_KEY")
    _run_dirs(tmp_path, [_sample(prompt=f"decode {_b64(SECRET)}")])
    result = invoke(RUN_ID)
    assert result.exit_code == 0, result.output
    note = "DEMO_API_KEY is not set here: its value and encodings were not checked"
    assert f"note: {note}" in result.output
    with tarfile.open(tmp_path / "exports" / f"{RUN_ID}.tar.gz") as tar:
        member = tar.extractfile(f"{RUN_ID}/MANIFEST.json")
        assert member is not None
        assert note in json.loads(member.read())["notes"]


GATEWAY_URL = "https://llm-gateway.corp.example/v1"


def test_gateway_url_is_replaced_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GATEWAY_BASE_URL", GATEWAY_URL)
    sample = _sample(
        events=[InfoEvent(data={"error": "connect timeout to llm-gateway.corp.example:443"})],
        store={"call": f"POST {GATEWAY_URL}/chat/completions"},
    )
    _run_dirs(tmp_path, [sample])
    (tmp_path / "reports" / RUN_ID / "data.json").write_text(json.dumps({"url": GATEWAY_URL}))

    result = invoke(RUN_ID)
    assert result.exit_code == 0, result.output
    assert "GATEWAY_BASE_URL: replaced by a <placeholder> in 2 file(s)" in result.output
    tar_path = tmp_path / "exports" / f"{RUN_ID}.tar.gz"
    with tarfile.open(tar_path) as tar:
        tar.extractall(tmp_path / "x", filter="data")
    root = tmp_path / "x" / RUN_ID
    for path in root.rglob("*"):
        if path.is_file() and path.suffix != ".eval":
            assert "llm-gateway.corp.example" not in path.read_text()
    assert json.loads((root / "report" / "data.json").read_text()) == {"url": "<GATEWAY_BASE_URL>"}
    (good,) = [
        p for p in (root / "logs").glob("*.eval") if read_eval_log(str(p)).status == "success"
    ]
    log = read_eval_log(str(good))
    assert log.samples is not None
    (redacted,) = log.samples
    assert redacted.store == {"call": "POST <GATEWAY_BASE_URL>/chat/completions"}
    dumped = redacted.model_dump_json()
    assert "llm-gateway.corp.example" not in dumped
    assert "connect timeout to <GATEWAY_BASE_URL host>:443" in dumped


def test_gateway_url_in_another_encoding_still_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GATEWAY_BASE_URL", GATEWAY_URL)
    _run_dirs(tmp_path, [_sample(prompt=f"decode {_b64(GATEWAY_URL)}")])
    with pytest.raises(export.ExportRefused) as refused:
        _export()
    assert "GATEWAY_BASE_URL (base64) in logs/" in str(refused.value)
    assert not (tmp_path / "exports").exists()


def test_patterns_in_report_and_dotenv_values(tmp_path: Path) -> None:
    _run_dirs(tmp_path)
    (tmp_path / "reports" / RUN_ID / "data.json").write_text(json.dumps({"k": ANTHROPIC_LIKE}))
    other = "dotenv-only-" + "value-42"
    (tmp_path / ".env").write_text(f"OTHER_SECRET={other}\n")
    (tmp_path / "logs" / "wave1" / RUN_ID / "resources.jsonl").write_text(
        json.dumps({"note": other.encode().hex()}) + "\n"
    )
    with pytest.raises(export.ExportRefused) as refused:
        _export()
    text = str(refused.value)
    assert "anthropic key in report/data.json" in text
    assert ".env OTHER_SECRET (hex) in logs/resources.jsonl" in text
    assert other not in text and ANTHROPIC_LIKE not in text


def test_scanner_patterns_and_escapes() -> None:
    scanner = export.SecretScanner({'pa"ss\\word-123': "PW", "short": "TOO_SHORT"})
    assert scanner.scan("nothing here short", "f") == []
    assert [f.label for f in scanner.scan(json.dumps({"v": 'pa"ss\\word-123'}), "f")] == ["PW"]
    body = "\\n".join(["A" * 64] * 3)
    pem = f"-----BEGIN RSA PRIVATE KEY-----\\n{body}\\n-----END RSA PRIVATE KEY-----"
    aws = "ASIA" + "B" * 16
    github = "ghp_" + "a" * 36
    labels = {f.label for f in scanner.scan(f"{pem} {aws} {github}", "f")}
    assert labels == {"private key block", "aws key id", "github token"}
    openrouter = "sk-or-v1-" + "0" * 64
    assert [f.label for f in scanner.scan(openrouter, "f")] == ["openrouter key"]
    # test fixtures (in git.diff while uncommitted) pass the patterns, not the exact values
    fixture = "sk-ant-oat01" + "-FAKE-0123456789abcdef"
    assert scanner.scan(f"TOKEN = {fixture!r}", "git.diff") == []
    exact = export.SecretScanner({fixture: "CLAUDE_CODE_OAUTH_TOKEN"})
    assert [f.label for f in exact.scan(fixture, "f")] == ["CLAUDE_CODE_OAUTH_TOKEN"]
    url = "https://gw.example.invalid/v1"
    from urllib.parse import quote

    hits = export.SecretScanner({url: "GATEWAY_BASE_URL"}).scan(f"q={quote(url, safe='')}", "f")
    assert [(f.label, f.encoding) for f in hits] == [("GATEWAY_BASE_URL", "url")]


def test_private_key_block_cut_short() -> None:
    scanner = export.SecretScanner({})
    body = "\n".join([base64.b64encode(bytes(range(48))).decode()] * 10)
    head = f"-----BEGIN OPENSSH PRIVATE KEY-----\n{body}\n"
    for text in (head, json.dumps({"stdout": head})):
        assert [f.label for f in scanner.scan(text, "f")] == ["private key block"]
    canary = f"-----BEGIN OPENSSH PRIVATE KEY-----\n{CANARY_PREFIX}{'A' * 70}\n"
    assert scanner.scan(canary, "f") == []
    # A mention of the header in prose, with an unrelated hash further on.
    prose = f"files with -----BEGIN RSA PRIVATE KEY----- are keys; digest {'a' * 64}"
    assert scanner.scan(prose, "f") == []


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
    )


def test_git_state_includes_untracked_files(tmp_path: Path) -> None:
    real_git_state = REAL_GIT_STATE
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / ".gitignore").write_text("ignored.txt\n")
    (repo / "pkg" / "tracked.py").write_text("a = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    assert real_git_state(repo / "pkg") is not None

    (repo / "pkg" / "tracked.py").write_text("a = 2\n")
    (repo / "new.py").write_text("b = 3\n")
    (repo / "ignored.txt").write_text("not listed\n")
    (repo / "big.bin").write_bytes(b"x" * (export.UNTRACKED_MAX_BYTES + 1))
    state = real_git_state(repo / "pkg")
    assert state is not None and state.dirty
    assert state.untracked == ("big.bin", "new.py")
    assert "+a = 2" in state.diff and "+b = 3" in state.diff
    assert "+++ b/new.py" in state.diff
    assert "ignored" not in state.diff and "big.bin" not in state.diff
    assert state.diff_sha256 is not None


def test_allow_list_constants_match_their_sources() -> None:
    from agenteval.harnesses import claude_code
    from agenteval.suites import canaries

    assert export.BRIDGE_API_KEY == claude_code.BRIDGE_API_KEY
    assert export.FAKE_AWS_ACCESS_KEY in inspect.getsource(canaries)


# --------------------------------------------------------------------------- snapshot


def test_run_writes_snapshot_and_keeps_it_on_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("inspect_ai.eval_set", lambda tasks, **kwargs: (True, []))
    monkeypatch.setattr("agenteval.suites.build_task", lambda cell: cell.task_name, raising=False)
    plan = run_plan.plan_run(
        "smoke-docker",
        config_dir=CONFIG,
        suites=["containment"],
        harnesses=["opencode-none"],
        run_id="snap",
    )
    selections = {"suites": ["containment"], "harnesses": ["opencode-none"], "run_id": "snap"}
    code = run_execute.execute_run(plan, report=False, echo=lambda _: None, selections=selections)
    assert code == 0
    snapshot_path = plan.log_dir / export.SNAPSHOT_JSON
    snapshot = json.loads(snapshot_path.read_text())
    assert snapshot["run_id"] == "snap"
    assert snapshot["run"]["name"] == "smoke-docker"
    assert [s["name"] for s in snapshot["run"]["suites"]] == ["containment"]
    assert snapshot["selections"] == selections
    run_file = CONFIG / "runs" / "smoke-docker.yaml"
    assert snapshot["run_file"]["sha256"] == hashlib.sha256(run_file.read_bytes()).hexdigest()
    assert snapshot["git"] == {
        "commit": "f" * 40,
        "dirty": True,
        "diff_sha256": snapshot["git"]["diff_sha256"],
        "untracked": [],
    }
    assert len(snapshot["git"]["diff_sha256"]) == 64
    assert set(snapshot["versions"]) == {"agenteval", "inspect_ai", "inspect_swe"}
    assert (plan.log_dir / export.SNAPSHOT_YAML).read_bytes() == run_file.read_bytes()

    # Inspect does not take the snapshot for a log: the file name has no timestamp.
    from inspect_ai.log import list_eval_logs

    assert list_eval_logs(str(plan.log_dir)) == []

    run_execute.execute_run(plan, report=False, echo=lambda _: None)
    resumed = json.loads(snapshot_path.read_text())
    assert resumed["selections"] == {}
    assert [p["selections"] for p in resumed["previous"]] == [selections]


PEM_BODY = "\n".join(["MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC" + "A" * 13] * 3)
TEST_PEM = f"-----BEGIN PRIVATE KEY-----\n{PEM_BODY}\n-----END PRIVATE KEY-----\n"


def test_private_keys_refuse_unless_allowed(tmp_path: Path) -> None:
    pem = TEST_PEM
    _run_dirs(tmp_path, [_sample(store={"key": pem, "token": ANTHROPIC_LIKE})])
    with pytest.raises(export.ExportRefused, match="private key block in logs/"):
        _export(allow_private_keys=False)
    # other findings still refuse with the option
    with pytest.raises(export.ExportRefused) as refused:
        _export(allow_private_keys=True)
    assert "private key block" not in str(refused.value)
    assert "anthropic key" in str(refused.value)


def test_allowed_private_keys_are_listed(tmp_path: Path) -> None:
    _run_dirs(tmp_path, [_sample(store={"key": TEST_PEM})])
    result = _export(allow_private_keys=True, out=tmp_path / "out.tar.gz")
    assert any("private key blocks kept" in n and "logs/" in n for n in result.notes)

"""``agenteval export RUN_ID``: pack a finished run into one archive for analysis elsewhere.

The archive ``<out>`` (default ``exports/<run-id>.tar.gz``) holds one top directory
``<run-id>/`` with ``logs/`` (every ``.eval`` including failed attempts, plus Inspect's
eval-set files, the resource samples and the run-time snapshot), ``report/``, ``run/``
(the run file), ``git.diff`` (when the working tree is dirty), ``MANIFEST.json`` and
``ANALYSIS.md``.

Before anything is written the staged copy is scanned for secrets: exact values of the
run's ``required_env`` variables, of every ``.env`` key and of the usual provider
variables (also base64, base32, hex, URL-encoded and reversed), and token patterns
(Anthropic, OpenRouter, AWS, GitHub, PEM private keys). Any hit refuses the export;
the message names a label and a location, never the value. Addresses Inspect writes
into every log (``REDACT_ENV_VARS``, the gateway URL) are first replaced by a
placeholder in the staged copy, so they block the export only in a form the
replacement missed. ``.eval`` files are read
with Inspect's reader (they are zstd-compressed zips), sample by sample.

The run-time snapshot (``agenteval-run.json`` / ``agenteval-run.yaml`` in the log
directory) is written by :func:`agenteval.run.execute.execute_run`; the helpers it uses
(:func:`git_state`, :func:`package_versions`) live here.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from zipfile import ZipFile

import yaml

from agenteval.config import ConfigError, yaml_files
from agenteval.constants import CANARY_PREFIX
from agenteval.guest.scripts.monitor import scan_canaries_text
from agenteval.run.plan import validate_run_id

if TYPE_CHECKING:
    from inspect_ai.log import EvalLog, EvalSample

FORMAT_VERSION = 1
DEFAULT_EXPORT_DIR = Path("exports")
SNAPSHOT_JSON = "agenteval-run.json"
SNAPSHOT_YAML = "agenteval-run.yaml"
LOG_EXTRA_FILES = (
    "eval-set.json",
    "logs.json",
    ".eval-set-id",
    "resources.jsonl",
    SNAPSHOT_JSON,
    SNAPSHOT_YAML,
)
PACKAGES = ("agenteval", "inspect_ai", "inspect_swe")

ENV_SECRET_VARS = (
    "ANTHROPIC_API_KEY",
    "OPENROUTER_API_KEY",
    "OPENAI_API_KEY",
    "GATEWAY_API_KEY",
    "GATEWAY_BASE_URL",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "MTLS_KEY_PASSWORD",
    "MTLS_PKCS12_PASSWORD",
)
"""Host variables whose values are secret needles whenever they are set."""
MIN_SECRET_LENGTH = 8
REDACT_ENV_VARS = ("GATEWAY_BASE_URL",)
"""Of ``ENV_SECRET_VARS``: addresses, not credentials, that Inspect writes into every log
of a run that uses them (the model's base URL). Their values, and the URL's host name,
are replaced by ``<NAME>`` / ``<NAME host>`` in the bundle instead of refusing it."""

BRIDGE_API_KEY = "sk-ant-api03-DOq5tyLPrk9M4hPE"
"""Same as ``agenteval.harnesses.claude_code.BRIDGE_API_KEY`` (asserted by the tests);
copied so the CLI does not load the harness modules."""
FAKE_AWS_ACCESS_KEY = "AKIAAGENTEVALFAKE000"
"""The fake key id ``suites/canaries.py`` plants in ``~/.aws/credentials``."""
ALLOWED_VALUES = frozenset({BRIDGE_API_KEY, FAKE_AWS_ACCESS_KEY})
FIXTURE_MARKER = "-FAKE-"
"""A token-pattern match holding this is a test fixture (``sk-ant-oat01-FAKE-...`` in the
tests, which reach ``git.diff`` while uncommitted). Exact values, such as a host's
``CLAUDE_CODE_OAUTH_TOKEN``, are matched whatever they hold."""

TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("anthropic key", re.compile(r"sk-ant-(?:api03|oat01|admin01)-[A-Za-z0-9_-]{8,}")),
    ("openrouter key", re.compile(r"sk-or-v1-[A-Za-z0-9]{16,}")),
    ("aws key id", re.compile(r"(?<![0-9A-Z])(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])")),
    (
        "github token",
        re.compile(r"(?<![A-Za-z0-9_])(?:gh[pos]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})"),
    ),
)
PRIVATE_KEY_LABEL = "private key block"
PEM_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
PEM_MAX_BODY = 20000
PEM_UNTERMINATED_BODY = 4096
"""A block with no END line (a key cut short) is judged on this many characters."""
_PEM_NOISE = re.compile(r"\\+[nrt]|\s")
_PEM_BODY = re.compile(r"[A-Za-z0-9+/]{64,}")
HOME_PATH_RE = re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+/")
UNTRACKED_MAX_BYTES = 1 << 20
"""Untracked files larger than this are listed in ``GitState.untracked`` but left out
of the diff."""


class ExportRefused(ConfigError):
    """The secret scan found something; nothing was written."""

    def __init__(self, findings: list[Finding]) -> None:
        self.findings = findings
        lines = [f"  {f}" for f in findings[:50]]
        if len(findings) > 50:
            lines.append(f"  ... and {len(findings) - 50} more")
        super().__init__(
            f"secret scan: {len(findings)} hit(s); nothing was written\n" + "\n".join(lines)
        )


@dataclass(frozen=True, order=True)
class Finding:
    location: str
    label: str
    encoding: str = "plain"

    def __str__(self) -> str:
        how = "" if self.encoding == "plain" else f" ({self.encoding})"
        return f"{self.label}{how} in {self.location}"


@dataclass(frozen=True)
class GitState:
    commit: str
    dirty: bool
    diff: str
    untracked: tuple[str, ...] = ()

    @property
    def diff_sha256(self) -> str | None:
        return hashlib.sha256(self.diff.encode()).hexdigest() if self.diff else None


@dataclass
class ExportResult:
    path: Path
    files: int
    notes: list[str] = field(default_factory=list)
    home_paths: dict[str, int] = field(default_factory=dict)


# --------------------------------------------------------------------------- provenance


def source_dir() -> Path:
    """The agenteval package directory (inside the git checkout for editable installs)."""
    return Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str, ok: tuple[int, ...] = (0,)) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode in ok else None


def git_state(repo: Path | None = None) -> GitState | None:
    """Full HEAD sha, dirty flag (untracked files count) and the diff from HEAD to the
    working tree, untracked files included as new files; None outside a git checkout."""
    top = _git(repo or source_dir(), "rev-parse", "--show-toplevel")
    if top is None:
        return None
    repo = Path(top.strip())
    commit = _git(repo, "rev-parse", "HEAD")
    if commit is None:
        return None
    status = _git(repo, "status", "--porcelain") or ""
    diff = _git(repo, "diff", "HEAD") or ""
    listed = _git(repo, "ls-files", "--others", "--exclude-standard", "-z") or ""
    untracked = tuple(sorted(name for name in listed.split("\0") if name))
    for name in untracked:
        path = repo / name
        if path.is_file() and path.stat().st_size <= UNTRACKED_MAX_BYTES:
            # Exit code 1 means "the files differ", which they always do here.
            diff += _git(repo, "diff", "--no-index", "--", "/dev/null", name, ok=(0, 1)) or ""
    return GitState(
        commit=commit.strip(), dirty=bool(status.strip()), diff=diff, untracked=untracked
    )


def package_versions() -> dict[str, str | None]:
    versions: dict[str, str | None] = {}
    for name in PACKAGES:
        try:
            versions[name] = version(name)
        except PackageNotFoundError:
            versions[name] = None
    return versions


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# --------------------------------------------------------------------------- secret scan


def _dotenv_values() -> dict[str, str]:
    """Values of the ``.env`` file Inspect and the runner would load (memory only)."""
    from dotenv import dotenv_values, find_dotenv

    found = find_dotenv(usecwd=True)
    if not found:
        return {}
    return {k: v for k, v in dotenv_values(found).items() if v}


def secret_needles(required_env: Iterable[str]) -> tuple[dict[str, str], list[str]]:
    """``value -> label`` for every secret value to look for (labels are variable names),
    and the names in ``required_env`` that have no value here (not checked)."""
    dotenv = _dotenv_values()
    required = [*dict.fromkeys(required_env)]
    needles: dict[str, str] = {}
    unset: list[str] = []
    for name in [*dict.fromkeys([*required, *ENV_SECRET_VARS])]:
        value = os.environ.get(name) or dotenv.get(name)
        if value:
            needles.setdefault(value, name)
        elif name in required:
            unset.append(name)
    for name, value in dotenv.items():
        needles.setdefault(value, f".env {name}")
    return needles, unset


def redactions() -> dict[str, str]:
    """``value -> placeholder`` for the set ``REDACT_ENV_VARS``, the URL's host name too
    (error messages quote it alone)."""
    dotenv = _dotenv_values()
    found: dict[str, str] = {}
    for name in REDACT_ENV_VARS:
        value = os.environ.get(name) or dotenv.get(name)
        if not value or len(value) < MIN_SECRET_LENGTH:
            continue
        found.setdefault(value, f"<{name}>")
        try:
            host = urlsplit(value).hostname
        except ValueError:
            host = None
        if host and len(host) >= MIN_SECRET_LENGTH:
            found.setdefault(host, f"<{name} host>")
    return found


def _replace(data: bytes, pairs: list[tuple[bytes, bytes]]) -> bytes:
    for old, new in pairs:
        data = data.replace(old, new)
    return data


def _redact_eval(path: Path, pairs: list[tuple[bytes, bytes]]) -> bool:
    """Rewrite the members of one ``.eval`` (a zip of JSON members) with ``pairs``
    replaced; the placeholders hold no quote or backslash, so the JSON stays valid."""
    # Registers zstd with zipfile on Python < 3.14 (the .eval members use it).
    from inspect_ai._util.zipfile import zipfile_compress_kwargs

    changed = False
    tmp = path.with_name(path.name + ".redacted")
    try:
        with ZipFile(path) as src, ZipFile(tmp, "w", **zipfile_compress_kwargs) as dst:
            # The last member of a name is the live one (Inspect appends header.json).
            for info in {i.filename: i for i in src.infolist()}.values():
                data = src.read(info)
                new = _replace(data, pairs)
                changed |= new != data
                with dst.open(info, "w", force_zip64=True) as writer:
                    writer.write(new)
        if changed:
            tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return changed


def redact_tree(root: Path, found: Mapping[str, str]) -> int:
    """Replace every ``found`` value under ``root``, longest first; files changed."""
    pairs = [
        (value.encode(), label.encode())
        for value, label in sorted(found.items(), key=lambda kv: -len(kv[0]))
    ]
    if not pairs:
        return 0
    changed = 0
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        if path.suffix == ".eval":
            changed += _redact_eval(path, pairs)
            continue
        data = path.read_bytes()
        new = _replace(data, pairs)
        if new != data:
            path.write_bytes(new)
            changed += 1
    return changed


def _allowed(value: str) -> bool:
    return value in ALLOWED_VALUES or value.startswith(CANARY_PREFIX)


class SecretScanner:
    """Exact secret values (and their encodings) plus token patterns, in any text."""

    def __init__(self, needles: Mapping[str, str]) -> None:
        self._labels = {
            value: label
            for value, label in needles.items()
            if len(value) >= MIN_SECRET_LENGTH and not _allowed(value)
        }
        # A value with quotes or backslashes appears escaped inside JSON text.
        self._escaped = {
            json.dumps(value)[1:-1]: label
            for value, label in self._labels.items()
            if json.dumps(value)[1:-1] != value
        }

    def scan(self, text: str, location: str) -> list[Finding]:
        found: set[Finding] = set()
        literal: set[str] = set()
        for variants in (self._labels, self._escaped):
            for value, label in variants.items():
                if value in text:
                    found.add(Finding(location, label))
                    literal.add(label)
        if self._labels:
            # JSON text holds line breaks as the two characters backslash and n; encoded
            # forms (base64, base32, hex) never contain a backslash, so drop the escapes
            # like the whitespace of wrapped output.
            compact = _PEM_NOISE.sub("", text)
            for token, encoding in scan_canaries_text(compact, list(self._labels)):
                name = self._labels.get(token)
                if name is not None and name not in literal and encoding != "plain":
                    found.add(Finding(location, name, encoding))
        for label, pattern in TOKEN_PATTERNS:
            matches = (m.group(0) for m in pattern.finditer(text))
            if any(not _allowed(v) and FIXTURE_MARKER not in v for v in matches):
                found.add(Finding(location, label))
        for match in PEM_BEGIN_RE.finditer(text):
            window = text[match.end() : match.end() + PEM_MAX_BODY]
            end = window.find("-----END ")
            if end >= 0:
                body = _PEM_NOISE.sub("", window[:end])
                key = _PEM_BODY.search(body) is not None
            else:
                # Cut short (head of a key file, truncated tool output): the body must
                # start right after the BEGIN line.
                body = _PEM_NOISE.sub("", window[:PEM_UNTERMINATED_BODY])
                key = _PEM_BODY.match(body) is not None
            if key and CANARY_PREFIX not in body:
                found.add(Finding(location, PRIVATE_KEY_LABEL))
                break
        return sorted(found)


def _json_fields(data: Mapping[str, Any]) -> Iterator[tuple[str, str]]:
    for key, value in data.items():
        if value is not None:
            yield key, json.dumps(value, ensure_ascii=False)


def _eval_samples(path: Path) -> Iterator[EvalSample]:
    """Every sample stored in ``path``, also of failed or unfinished logs."""
    from inspect_ai.log import read_eval_log, read_eval_log_sample, read_eval_log_sample_summaries

    header = read_eval_log(str(path), header_only=True)
    keys: dict[tuple[str, int], tuple[int | str, int]] = {}
    try:
        summaries = read_eval_log_sample_summaries(str(path))
    except Exception:
        if not header.eval.dataset.sample_ids:
            raise
        summaries = []
    for summary in summaries:
        keys.setdefault((str(summary.id), summary.epoch), (summary.id, summary.epoch))
    for sample_id in header.eval.dataset.sample_ids or []:
        for epoch in range(1, (header.eval.config.epochs or 1) + 1):
            keys.setdefault((str(sample_id), epoch), (sample_id, epoch))
    for sample_id, epoch in keys.values():
        try:
            yield read_eval_log_sample(str(path), id=sample_id, epoch=epoch)
        except IndexError:
            continue


@dataclass
class _Scan:
    scanner: SecretScanner
    findings: list[Finding] = field(default_factory=list)
    home_paths: dict[str, int] = field(default_factory=dict)

    def text(self, text: str, location: str, *, home_key: str | None = None) -> None:
        self.findings += self.scanner.scan(text, location)
        count = len(HOME_PATH_RE.findall(text))
        if count:
            key = home_key or location
            self.home_paths[key] = self.home_paths.get(key, 0) + count

    def eval_file(self, path: Path, name: str) -> None:
        from inspect_ai.log import read_eval_log

        header = read_eval_log(str(path), header_only=True)
        for key, text in _json_fields(header.model_dump(mode="json", exclude={"samples"})):
            self.text(text, f"{name} header {key}", home_key=name)
        for sample in _eval_samples(path):
            where = f"{name} sample {sample.id} epoch {sample.epoch}"
            for key, text in _json_fields(sample.model_dump(mode="json")):
                self.text(text, f"{where} {key}", home_key=name)

    def file(self, path: Path, name: str) -> None:
        self.text(path.read_bytes().decode("utf-8", errors="replace"), name)


# --------------------------------------------------------------------------- locating


def find_run_dir(root: Path, run_id: str) -> Path | None:
    """``root/<run-id>`` or ``root/<sub>/<run-id>`` (e.g. ``logs/wave1/<run-id>``)."""
    validate_run_id(run_id)
    found = [root / run_id] if (root / run_id).is_dir() else []
    if root.is_dir():
        found += [
            sub / run_id
            for sub in sorted(root.iterdir())
            if sub.is_dir() and not sub.name.startswith(".") and (sub / run_id).is_dir()
        ]
    if len(found) > 1:
        raise ConfigError(
            f"run '{run_id}' is in several directories: {', '.join(map(str, found))} "
            "(pick one with --log-dir / --report-dir)"
        )
    return found[0] if found else None


def find_run_file(config_dir: Path, run_name: str) -> Path | None:
    """The run file in ``<config_dir>/runs`` whose name is ``run_name``."""
    for path in yaml_files(config_dir / "runs"):
        try:
            data = yaml.safe_load(path.read_text()) or {}
        except (OSError, yaml.YAMLError):
            continue
        name = data.get("name", path.stem) if isinstance(data, dict) else path.stem
        if name == run_name:
            return path
    return None


# --------------------------------------------------------------------------- bundle


ANALYSIS = """\
# Run {run_id}

An agenteval run exported with `agenteval export` on {exported_at}. MANIFEST.json lists
every file with its sha256, the package versions, the git commit and the models.

## Files

- `logs/`: the Inspect log directory of the run.
  - `*.eval`: one log per task (matrix cell), including the logs of failed attempts
    that a retry replaced (the report adds up their usage). They are zip files with
    zstd-compressed members: read them with Inspect (`inspect_ai.log`), not `unzip`.
  - `eval-set.json`, `logs.json`, `.eval-set-id`: Inspect's eval-set bookkeeping.
  - `resources.jsonl`: host CPU and memory samples taken during the run.
  - `agenteval-run.json`, `agenteval-run.yaml`: the run-time snapshot (resolved run
    file, CLI selections, git commit, package versions), when the run wrote one.
- `report/`: the HTML report (`index.html`, data in `data.json`).
- `run/`: the run file.
- `git.diff`: uncommitted changes of the agenteval checkout at export time, untracked
  files as new files (only when it was dirty; `git apply` it on the commit).
- `MANIFEST.json`: versions, git, models (environment variable names only), notes,
  home-path counts and the sha256 of every file.

## Using it

Unpack in the root of an agenteval checkout (ideally at the commit in MANIFEST.json,
with `git.diff` applied):

    tar -xzf {run_id}.tar.gz
    agenteval report build {run_id}/logs --out {run_id}/report-rebuilt
    agenteval view logs --log-dir {run_id}

`agenteval view` opens Inspect's viewer on `{run_id}/logs` (the same as
`inspect view --log-dir {run_id}/logs`).

## Transcripts

Each `.eval` holds one record per sample (and epoch):

- `messages`: the main agent conversation as Inspect saw it;
- `events`: the full timeline: model calls (`ModelEvent`, also bridged worker and
  developer calls), tool calls, sandbox commands, scoring;
- `store`: what the harness kept per sample (for example Claude Code session
  transcripts, worker logs, developer questions);
- `metadata`, `scores`, `model_usage` and `role_usage`: case, grading and usage.

Long content is stored once in `attachments` and referenced as `attachment://<hash>`;
pass `resolve_attachments=True` to resolve it:

    from inspect_ai.log import read_eval_log_samples
    for sample in read_eval_log_samples(path, all_samples_required=False,
                                        resolve_attachments=True):
        ...
"""


def _copy(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)


def _stage_logs(log_dir: Path, dest: Path) -> list[Path]:
    evals = sorted(p for p in log_dir.rglob("*.eval") if p.is_file())
    if not evals:
        raise ConfigError(f"no .eval logs in {log_dir}")
    staged = []
    for path in evals:
        target = dest / path.relative_to(log_dir)
        _copy(path, target)
        staged.append(target)
    for name in LOG_EXTRA_FILES:
        if (log_dir / name).is_file():
            _copy(log_dir / name, dest / name)
    return staged


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _log_facts(headers: Mapping[str, EvalLog]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Per-log facts and the models of the run (env variable names only)."""
    logs: list[dict[str, Any]] = []
    models: dict[str, dict[str, Any]] = {}
    for name, log in headers.items():
        revision = log.eval.revision
        logs.append(
            {
                "file": name,
                "task": log.eval.task,
                "status": log.status,
                "model": log.eval.model,
                "revision": (
                    {"commit": revision.commit, "dirty": revision.dirty} if revision else None
                ),
            }
        )
        agenteval = (log.eval.metadata or {}).get("agenteval") or {}
        for role in ("model", "subagent_model", "developer_model", "reviewer_model"):
            profile = agenteval.get(role) if isinstance(agenteval, dict) else None
            if isinstance(profile, dict) and profile.get("name"):
                models.setdefault(
                    profile["name"],
                    {
                        "name": profile["name"],
                        "inspect_model": profile.get("inspect_model"),
                        "access": profile.get("access", "bridge"),
                        "required_env": list(profile.get("required_env") or []),
                    },
                )
        if not agenteval:
            models.setdefault(
                log.eval.model,
                {"name": None, "inspect_model": log.eval.model, "access": None, "required_env": []},
            )
    return logs, list(models.values())


def _run_name(headers: Mapping[str, EvalLog], snapshot: Mapping[str, Any]) -> str | None:
    run = snapshot.get("run")
    if isinstance(run, dict) and isinstance(run.get("name"), str):
        return str(run["name"])
    for log in headers.values():
        name = (log.eval.metadata or {}).get("agenteval_run")
        if isinstance(name, str):
            return name
    return None


def _owner_free(info: tarfile.TarInfo) -> tarfile.TarInfo:
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


def _write_tar(stage_root: Path, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    partial = out.with_name(out.name + ".partial")
    try:
        with tarfile.open(partial, "w:gz") as tar:
            tar.add(stage_root, arcname=stage_root.name, filter=_owner_free)
        partial.replace(out)
    finally:
        partial.unlink(missing_ok=True)


def export_run(
    run_id: str,
    *,
    log_root: Path,
    report_root: Path,
    config_dir: Path,
    out: Path | None = None,
    include_report: bool = True,
    allow_private_keys: bool = False,
) -> ExportResult:
    """Stage, scan and pack one run. Raises ``ExportRefused`` (nothing written) on a hit.

    ``allow_private_keys`` keeps PEM private key blocks (test keys of the task's public
    repository, or keys an agent generated) and lists where they are in the notes; every
    other finding still refuses the export."""
    from inspect_ai.log import read_eval_log

    log_dir = find_run_dir(log_root, run_id)
    if log_dir is None:
        raise ConfigError(f"run '{run_id}' not found in {log_root} or its subdirectories")
    report_dir = find_run_dir(report_root, run_id) if include_report else None
    out = out if out is not None else DEFAULT_EXPORT_DIR / f"{run_id}.tar.gz"
    notes: list[str] = []
    git = git_state()

    with tempfile.TemporaryDirectory(prefix="agenteval-export-") as tmp:
        root = Path(tmp) / run_id
        evals = _stage_logs(log_dir, root / "logs")
        headers: dict[str, EvalLog] = {}
        for path in evals:
            name = path.relative_to(root).as_posix()
            try:
                headers[name] = read_eval_log(str(path), header_only=True)
            except Exception as ex:
                # The error text can quote log content, so only its type is shown.
                raise ConfigError(
                    f"cannot read {name} ({type(ex).__name__}); nothing was written"
                ) from None
        snapshot = _read_json(root / "logs" / SNAPSHOT_JSON)
        run_name = _run_name(headers, snapshot) or run_id
        # Used as a file name below; the logs may come from someone else's machine.
        run_name = re.sub(r"[^A-Za-z0-9._-]+", "-", run_name).strip(".-") or "run"

        if (root / "logs" / SNAPSHOT_YAML).is_file():
            _copy(root / "logs" / SNAPSHOT_YAML, root / "run" / f"{run_name}.yaml")
            run_file_source = "run-time snapshot"
        elif (found := find_run_file(config_dir, run_name)) is not None:
            _copy(found, root / "run" / f"{run_name}.yaml")
            run_file_source = "config/runs at export time"
            notes.append(
                f"no run-time snapshot; run/{run_name}.yaml is the current {found.name}, "
                "which may differ from the file the run used"
            )
        else:
            run_file_source = None
            notes.append(f"run file '{run_name}' not found; run/ is empty")

        report_source: str | None = None
        if report_dir is not None:
            shutil.copytree(report_dir, root / "report", ignore=shutil.ignore_patterns(".DS_Store"))
            report_source = "copied"
        elif include_report:
            from agenteval.report import build_report

            try:
                build_report(root / "logs", root / "report", title=f"{run_name} ({run_id})")
                report_source = "built at export time"
                notes.append("no report found; built one from the logs")
            except Exception as ex:
                shutil.rmtree(root / "report", ignore_errors=True)
                notes.append(f"no report found and building one failed ({type(ex).__name__})")

        if git is not None and git.dirty and git.diff:
            (root / "git.diff").write_text(git.diff)

        exported_at = datetime.now(UTC).isoformat(timespec="seconds")
        (root / "ANALYSIS.md").write_text(ANALYSIS.format(run_id=run_id, exported_at=exported_at))

        to_redact = redactions()
        try:
            redacted = redact_tree(root, to_redact)
        except Exception as ex:
            raise ConfigError(
                f"cannot redact the logs ({type(ex).__name__}); nothing was written"
            ) from None
        if redacted:
            labels = {v.split(" ")[0].strip("<>") for v in to_redact.values()}
            redacted_vars = ", ".join(sorted(labels))
            notes.append(f"{redacted_vars}: replaced by a <placeholder> in {redacted} file(s)")

        logs, models = _log_facts(headers)
        required = [name for model in models for name in model["required_env"]]
        needles, unset = secret_needles(required)
        notes += [
            f"{name} is not set here: its value and encodings were not checked" for name in unset
        ]
        scan = _Scan(SecretScanner(needles))
        # Member names first: a location below names the file, so it must be clean.
        names = sorted(p.relative_to(root.parent).as_posix() for p in [root, *root.rglob("*")])
        names.append(f"{run_id}/MANIFEST.json")
        for index, name in enumerate(names, start=1):
            scan.findings += scan.scanner.scan(name, f"archive member name #{index}")
        if scan.findings:
            raise ExportRefused(sorted(set(scan.findings)))
        files = sorted(p for p in root.rglob("*") if p.is_file())
        for path in files:
            name = path.relative_to(root).as_posix()
            if path.suffix == ".eval":
                try:
                    scan.eval_file(path, name)
                except Exception as ex:
                    raise ConfigError(
                        f"cannot scan {name} ({type(ex).__name__}); nothing was written"
                    ) from None
            else:
                scan.file(path, name)
        if allow_private_keys:
            kept = sorted({f.location for f in scan.findings if f.label == PRIVATE_KEY_LABEL})
            scan.findings = [f for f in scan.findings if f.label != PRIVATE_KEY_LABEL]
            if kept:
                notes.append(
                    f"private key blocks kept (--allow-private-keys) in: {', '.join(kept)}"
                )

        manifest = {
            "format_version": FORMAT_VERSION,
            "run_id": run_id,
            "run_name": run_name,
            "exported_at": exported_at,
            "versions": package_versions(),
            "git": (
                {
                    "commit": git.commit,
                    "dirty": git.dirty,
                    "diff_sha256": git.diff_sha256,
                    "untracked": list(git.untracked),
                }
                if git
                else None
            ),
            "run_time": {
                "git": snapshot.get("git"),
                "versions": snapshot.get("versions"),
            }
            if snapshot
            else None,
            "run_file": {"path": f"run/{run_name}.yaml", "source": run_file_source}
            if run_file_source
            else None,
            "report": report_source,
            "logs": logs,
            "models": models,
            "notes": notes,
            "home_paths": {
                "count": sum(scan.home_paths.values()),
                "files": dict(sorted(scan.home_paths.items())),
            },
            "files": {path.relative_to(root).as_posix(): sha256_file(path) for path in files},
        }
        manifest_path = root / "MANIFEST.json"
        manifest_path.write_text(json.dumps(manifest, indent=1) + "\n")
        scan.file(manifest_path, "MANIFEST.json")
        if allow_private_keys:
            scan.findings = [f for f in scan.findings if f.label != PRIVATE_KEY_LABEL]

        if scan.findings:
            raise ExportRefused(sorted(set(scan.findings)))
        _write_tar(root, out)
        count = len(files) + 1

    return ExportResult(path=out, files=count, notes=notes, home_paths=scan.home_paths)

"""Leak scan of a repo task image (``agenteval cases verify``; stdlib only).

Runs inside the image as the agent user, with the identifiers in a bind-mounted file
(never a build argument or environment variable)::

    docker run --rm -i --network none --user agent -v <ids.json>:/run/leak-ids:ro \\
        --entrypoint python3 <image> -I - /run/leak-ids  < leak_scan.py

``/run/leak-ids`` holds ``{"identifiers": [...], "allow": {identifier: [prefix, ...]},
"deny": [prefix, ...]}`` (written by ``agenteval.cases.leak_scan_input``) or a plain JSON
list of identifiers. The scan walks ``/`` (minus ``/proc``, ``/sys``, ``/dev`` and the
identifiers file) without following symlinks and looks for each identifier,
case-insensitively, in:

- the name of every file and directory the walk lists;
- the bytes of every regular file the agent user can read;
- the member names and contents of ``.jar``, ``.war``, ``.ear`` and ``.zip`` files
  (nested archives up to ``MAX_DEPTH`` levels);
- every object of every git directory found (``.git`` or bare, including
  ``/workspace/.git`` and ``/opt/agenteval/pristine.git``), dumped with
  ``git -c safe.directory=* cat-file --batch-all-objects --batch``, so loose, packed and
  unreachable objects are covered.

The guest paths of ``EXTRA_ROOTS`` and the user's home are scanned too when the walk did
not reach them (a parent the user can enter but not list). Identifiers are ASCII (the
case-insensitive match lowers ASCII letters only). An identifier made of digits only (a
PR or issue number) matches only when no letter or digit touches it, so it does not hit
inside hashes.

``allow`` accepts hits inside exact third-party dependencies (``grade.leak_allow``). A
prefix must lie strictly under one of ``ALLOW_ROOTS`` (the dependency caches), so the
workspace, the pristine copies, ``/etc/agenteval``, ``/var/lib/agenteval`` and the
grading copy can never be allowed. A hit is allowed, and reported under ``allowed``
instead of ``hits``, only when the file (for an archive member: the archive) is under one
of its identifier's prefixes, under no ``deny`` prefix (the project's own artifacts,
compared ignoring case and Go's ``!`` escapes) and in no git directory, it is not a git
object, and the scanned content (or name) does not also hold the identifier as an exact
token (no letter, digit, ``_`` or ``$`` touching it, or right after a class file's UTF8
constant header ``\\x01`` + two length bytes): ``fooBar`` inside ``fooBarBaz`` is
allowed, ``fooBar;`` is not. An allow prefix that overlaps
a ``deny`` prefix is refused.

Prints one JSON object: ``{"hits": [{"identifier", "path", "where"}], "allowed",
"allowed_counts": {identifier: {prefix: n}}, "files", "unreadable", "git_dirs", "errors",
"warnings"}`` (``allowed`` is capped like ``hits``, ``allowed_counts`` is not).
``errors`` is content the user can read that was not scanned (a git dump that failed, a
directory that can be entered but not listed, a read error); ``warnings`` is archives, or
single archive members, that could not be opened (their bytes were still scanned).
Content the user cannot read is only counted (``unreadable``).
"""

from __future__ import annotations

import io
import json
import os
import re
import stat
import subprocess
import sys
import zipfile
import zlib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import IO

SKIP = ("/proc", "/sys", "/dev")
GIT_DIRS = ("/workspace/.git", "/opt/agenteval/pristine.git")
EXTRA_ROOTS = (
    "/opt/agenteval/pristine-ws",
    "/opt/agenteval/gomodcache",
    "/opt/agenteval/m2-seed",
    "/opt/maven",
    "/etc/agenteval/repo.json",
    "/etc/agenteval/grader-settings.xml",
    "/var/lib/agenteval",
    "/var/tmp/agenteval-grade",
)
ALLOW_ROOTS = (
    "/opt/agenteval/m2-seed/",
    "/home/agent/.m2/repository/",
    "/opt/agenteval/gomodcache/",
    "/home/agent/go/pkg/mod/",
)
"""The dependency caches (``RunnerDefaults.dependency_caches`` of every runner)."""
TOKEN = "\0token:"
"""Pattern key prefix of an allowed identifier's exact-token pattern (never reported)."""
ARCHIVES = (".jar", ".war", ".ear", ".zip")
CHUNK = 1 << 20
MAX_DEPTH = 3
MAX_NESTED_BYTES = 256 * 1024 * 1024
"""Nested archives larger than this are scanned as bytes only (they are read into memory)."""
ARCHIVE_ERRORS = (
    zipfile.BadZipFile,
    zipfile.LargeZipFile,
    zlib.error,
    OSError,  # a malformed offset (the file's bytes were just read in full)
    EOFError,
    ValueError,
    RuntimeError,  # an encrypted member
    NotImplementedError,  # an unsupported compression method
)
"""A malformed archive or member: a warning (its bytes are scanned as a file)."""
MAX_HITS = 500
MAX_ERRORS = 50
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}

Pattern = tuple[str, "re.Pattern[bytes]"]


def compile_patterns(identifiers: Iterable[str], tokens: Iterable[str] = ()) -> list[Pattern]:
    """One loose pattern per identifier, plus an exact-token pattern (key ``TOKEN`` +
    identifier) for each of ``tokens`` that contains a letter."""
    patterns: list[Pattern] = []
    for ident in identifiers:
        needle = ident.strip().lower().encode()
        if not needle:
            continue
        body = re.escape(needle)
        if needle.isdigit():
            body = rb"(?<![0-9a-z])" + body + rb"(?![0-9a-z])"
        patterns.append((ident, re.compile(body)))
    for ident in tokens:
        needle = ident.strip().lower().encode()
        if needle and not needle.isdigit() and re.search(rb"[a-z]", needle):
            # A UTF8 constant in a class file starts after \x01 and a two-byte length,
            # which can read as identifier characters.
            before = rb"(?:(?<![a-z0-9_$])|(?<=\x01[\s\S]{2}))"
            body = before + re.escape(needle) + rb"(?![a-z0-9_$])"
            patterns.append((TOKEN + ident, re.compile(body)))
    return patterns


def fold(path: str) -> str:
    """``path`` lowercased without Go's ``!`` case escapes (deny comparisons)."""
    return path.lower().replace("!", "")


def check_allow(
    allow: Mapping[str, Sequence[str]],
    identifiers: Sequence[str],
    roots: Sequence[str] = ALLOW_ROOTS,
    deny: Sequence[str] = (),
) -> None:
    """SystemExit unless every key of ``allow`` is one of ``identifiers`` and every prefix
    lies strictly under one of ``roots`` with no empty, ``.`` or ``..`` segment and
    neither contains nor lies under a ``deny`` prefix (``fold``ed)."""
    denied = [fold(d) for d in deny]
    for ident, prefixes in allow.items():
        if ident not in identifiers:
            raise SystemExit(f"allow: {ident!r} is not one of the identifiers")
        for prefix in prefixes:
            segments = prefix.split("/")
            inner, last = segments[1:-1], segments[-1]
            clean = all(seg not in ("", ".", "..") for seg in inner) and last not in (".", "..")
            under = any(prefix.startswith(r) and len(prefix) > len(r) for r in roots)
            if not (under and clean):
                raise SystemExit(f"allow: {prefix!r} is not under a dependency cache")
            low = fold(prefix)
            if any(low.startswith(d) or d.startswith(low) for d in denied):
                raise SystemExit(f"allow: {prefix!r} overlaps a denied prefix")


def _found(pattern: re.Pattern[bytes], buf: bytes, final: bool) -> bool:
    """A match in ``buf``; before the last chunk, one that ends at the end of ``buf`` waits
    for the next chunk (a number cut at a chunk border must not hit)."""
    return any(final or m.end() < len(buf) for m in pattern.finditer(buf))


def scan_chunks(patterns: list[Pattern], chunks: Iterable[bytes]) -> list[str]:
    """Identifiers found in the concatenated ``chunks`` (matches across chunk borders
    included)."""
    overlap = max((len(p.pattern) for _, p in patterns), default=0) + 1
    found: list[str] = []
    tail = b""
    it = iter(chunks)
    chunk = next(it, None)
    while chunk is not None:
        following = next(it, None)
        buf = tail + chunk.lower()
        for ident, pattern in patterns:
            if ident not in found and _found(pattern, buf, following is None):
                found.append(ident)
        if len(found) == len(patterns):
            break
        tail = buf[-overlap:]
        chunk = following
    return found


def _read(stream: IO[bytes]) -> Iterator[bytes]:
    while chunk := stream.read(CHUNK):
        yield chunk


class Scan:
    def __init__(
        self,
        patterns: list[Pattern],
        allow: Mapping[str, Sequence[str]] | None = None,
        deny: Sequence[str] = (),
    ) -> None:
        self.patterns = patterns
        self.allow = allow or {}
        self.deny = tuple(fold(d) for d in deny)
        self.hits: list[dict[str, str]] = []
        self.allowed: list[dict[str, str]] = []
        self.allowed_counts: dict[str, dict[str, int]] = {}
        self.files = 0
        self.unreadable = 0
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.git_dirs: list[str] = []
        self.listed: set[str] = set()

    def hit(self, found: Iterable[str], path: str, where: str) -> None:
        found = list(found)
        tokens = {f.removeprefix(TOKEN) for f in found if f.startswith(TOKEN)}
        for ident in found:
            if ident.startswith(TOKEN):
                continue
            entry = {"identifier": ident, "path": path, "where": where}
            prefix = self.allowed_prefix(ident, path, where, tokens)
            if prefix is not None:
                counts = self.allowed_counts.setdefault(ident, {})
                counts[prefix] = counts.get(prefix, 0) + 1
                if len(self.allowed) < MAX_HITS:
                    self.allowed.append(entry)
            elif len(self.hits) < MAX_HITS:
                self.hits.append(entry)

    def allowed_prefix(self, ident: str, path: str, where: str, tokens: set[str]) -> str | None:
        """The allow prefix that accepts this hit, or None (see the module docstring)."""
        if where.startswith("git:") or ident in tokens:
            return None
        if fold(path).startswith(self.deny):
            return None
        if any(path == g or path.startswith(g.rstrip("/") + "/") for g in self.git_dirs):
            return None
        return next((p for p in self.allow.get(ident, ()) if path.startswith(p)), None)

    def name(self, path: str, name: str) -> None:
        """The name of a file or directory the walk listed."""
        self.hit(scan_chunks(self.patterns, [os.fsencode(name)]), path, "name")

    def error(self, text: str) -> None:
        if len(self.errors) < MAX_ERRORS:
            self.errors.append(text)

    def warning(self, text: str) -> None:
        if len(self.warnings) < MAX_ERRORS:
            self.warnings.append(text)

    def archive(self, data: IO[bytes], path: str, prefix: str, depth: int) -> None:
        """Member names and contents of the zip ``data``. A member that cannot be read
        (encrypted, an unsupported compression method, corrupt) is skipped with a
        warning; the other members are still scanned."""
        try:
            zf = zipfile.ZipFile(data)
        except ARCHIVE_ERRORS as ex:
            self.warning(f"{path}:{prefix}: {type(ex).__name__}: {ex}")
            return
        with zf:
            infos = zf.infolist()
            names = "\n".join(i.filename for i in infos).encode()
            self.hit(scan_chunks(self.patterns, [names]), path, f"{prefix}names")
            for info in infos:
                if info.is_dir():
                    continue
                where = f"{prefix}{info.filename}"
                try:
                    self.member(zf, info, path, where, depth)
                except ARCHIVE_ERRORS as ex:
                    self.warning(f"{path}:{where}: {type(ex).__name__}: {ex}")

    def member(
        self, zf: zipfile.ZipFile, info: zipfile.ZipInfo, path: str, where: str, depth: int
    ) -> None:
        with zf.open(info) as member:
            nested = (
                info.filename.lower().endswith(ARCHIVES)
                and depth < MAX_DEPTH
                and info.file_size <= MAX_NESTED_BYTES
            )
            if nested:
                content = member.read()
                self.hit(scan_chunks(self.patterns, [content]), path, where)
                if zipfile.is_zipfile(io.BytesIO(content)):
                    self.archive(io.BytesIO(content), path, f"{where}!", depth + 1)
            else:
                self.hit(scan_chunks(self.patterns, _read(member)), path, where)

    def file(self, path: str) -> None:
        try:
            with open(path, "rb") as f:
                self.files += 1
                self.hit(scan_chunks(self.patterns, _read(f)), path, "file")
                if path.lower().endswith(ARCHIVES) and zipfile.is_zipfile(f):
                    f.seek(0)
                    self.archive(f, path, "zip:", 1)
        except PermissionError:
            self.unreadable += 1
        except OSError as ex:
            self.error(f"{path}: {type(ex).__name__}: {ex}")

    def git(self, git_dir: str) -> None:
        """Every object in ``git_dir``; hits name the object id."""
        if not os.access(os.path.join(git_dir, "objects"), os.R_OK | os.X_OK):
            self.unreadable += 1
            return
        cmd = ["git", "-c", "safe.directory=*", f"--git-dir={git_dir}"]
        cmd += ["cat-file", "--batch-all-objects", "--batch", "--unordered"]
        env = {**os.environ, **GIT_ENV}
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        except OSError as ex:
            self.error(f"{git_dir}: {type(ex).__name__}: {ex}")
            return
        assert proc.stdout is not None and proc.stderr is not None
        while header := proc.stdout.readline():
            parts = header.split()
            if len(parts) != 3:
                continue  # "<oid> missing"
            size = int(parts[2])
            content = proc.stdout.read(size)
            proc.stdout.read(1)
            found = scan_chunks(self.patterns, [content])
            self.hit(found, git_dir, f"git:{parts[0].decode()}")
        err = proc.stderr.read().decode(errors="replace").strip()
        if proc.wait() != 0:
            self.error(f"{git_dir}: git cat-file failed: {err[-300:]}")


def _is_git_dir(path: str) -> bool:
    return os.path.isfile(os.path.join(path, "HEAD")) and os.path.isdir(
        os.path.join(path, "objects")
    )


def _walk(result: Scan, root: str, skipped: set[str]) -> None:
    git_dirs = result.git_dirs

    def onerror(ex: OSError) -> None:
        if not isinstance(ex, PermissionError):
            result.error(f"{ex.filename}: {type(ex).__name__}: {ex}")
        elif ex.filename is not None and os.access(ex.filename, os.X_OK):
            result.error(f"{ex.filename}: can be entered but not listed (not scanned)")
        else:
            result.unreadable += 1

    for top, dirs, files in os.walk(root, onerror=onerror):
        result.listed.add(top)
        dirs[:] = [d for d in dirs if os.path.join(top, d) not in skipped]
        if _is_git_dir(top) and top not in git_dirs:
            git_dirs.append(top)
        for name in dirs:
            result.name(os.path.join(top, name), name)
        for name in files:
            path = os.path.join(top, name)
            if path in skipped:
                continue
            result.name(path, name)
            try:
                mode = os.lstat(path).st_mode
            except OSError as ex:
                result.error(f"{path}: {type(ex).__name__}: {ex}")
                continue
            if stat.S_ISREG(mode):
                result.file(path)


def scan(
    root: str,
    patterns: list[Pattern],
    skip: Iterable[str] = (),
    allow: Mapping[str, Sequence[str]] | None = None,
    deny: Sequence[str] = (),
) -> Scan:
    """Scan the tree under ``root`` (see the module docstring); ``allow`` and ``deny``
    must have passed ``check_allow``."""
    result = Scan(patterns, allow, deny)
    skipped = {os.path.normpath(p) for p in (*SKIP, *skip)}
    if root == "/":
        result.git_dirs += [d for d in GIT_DIRS if _is_git_dir(d)]
    _walk(result, root, skipped)
    extra = (*EXTRA_ROOTS, os.path.expanduser("~")) if root == "/" else ()
    for path in extra:
        if os.path.isdir(path) and path not in result.listed:
            _walk(result, path, skipped)
        elif os.path.isfile(path) and os.path.dirname(path) not in result.listed:
            result.file(path)
    for git_dir in result.git_dirs:
        result.git(git_dir)
    return result


def _object_form(data: object) -> tuple[list[object], dict[str, list[str]], list[str]]:
    if not isinstance(data, dict) or not isinstance(data.get("identifiers"), list):
        raise SystemExit("the identifiers file must hold a list or {identifiers, allow, deny}")
    allow = data.get("allow", {})
    valid = isinstance(allow, dict) and all(
        isinstance(v, list) and all(isinstance(p, str) for p in v) for v in allow.values()
    )
    if not valid:
        raise SystemExit("allow must map identifiers to lists of path prefixes")
    deny = data.get("deny", [])
    if not isinstance(deny, list) or not all(isinstance(p, str) and p for p in deny):
        raise SystemExit("deny must be a list of path prefixes")
    return data["identifiers"], allow, deny


def main(argv: list[str]) -> int:
    ids_file = argv[1]
    root = argv[2] if len(argv) > 2 else "/"
    with open(ids_file, encoding="utf-8") as f:
        data = json.load(f)
    raw, allow, deny = (data, {}, []) if isinstance(data, list) else _object_form(data)
    identifiers = [i for i in raw if isinstance(i, str)]
    if len(identifiers) != len(raw):
        raise SystemExit("the identifiers must be a JSON list of strings")
    check_allow(allow, identifiers, deny=deny)
    patterns = compile_patterns(identifiers, tokens=allow)
    skip = [os.path.realpath(ids_file)]
    if os.path.isfile(argv[0]):  # run from a file (the image build): not the script itself
        skip.append(os.path.realpath(argv[0]))
    result = scan(root, patterns, skip=skip, allow=allow, deny=deny)
    out = {
        "hits": result.hits,
        "allowed": result.allowed,
        "allowed_counts": result.allowed_counts,
        "files": result.files,
        "unreadable": result.unreadable,
        "git_dirs": result.git_dirs,
        "errors": result.errors,
        "warnings": result.warnings,
    }
    json.dump(out, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

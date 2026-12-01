"""Mirror the task workspace into the root-owned pristine copy (repo-task.Dockerfile, as
root, network off; stdlib only).

The base image's ``pristine-ws`` is a copy of the shared commit. After the task's
``base.patch`` and the recompile, only the files that differ are rewritten (sources the
patch changed and rebuilt outputs) and the ones that no longer exist in the workspace
are deleted, so the task layer stays small. ``.git`` is skipped. Copies are owned by root
and lose group and world write bits.

Usage: python3 -I sync_pristine.py <workspace> <pristine-ws>
"""

from __future__ import annotations

import filecmp
import os
import shutil
import stat
import sys


def entries(root: str) -> dict[str, os.stat_result]:
    found: dict[str, os.stat_result] = {}
    for parent, dirs, files in os.walk(root):
        rel_parent = os.path.relpath(parent, root)
        if rel_parent == ".":
            dirs[:] = [d for d in dirs if d != ".git"]
        for name in [*dirs, *files]:
            path = os.path.join(parent, name)
            rel = os.path.normpath(os.path.join(rel_parent, name))
            found[rel] = os.lstat(path)
    return found


def same(src: str, dst: str, a: os.stat_result, b: os.stat_result) -> bool:
    if stat.S_IFMT(a.st_mode) != stat.S_IFMT(b.st_mode):
        return False
    if stat.S_ISLNK(a.st_mode):
        return os.readlink(src) == os.readlink(dst)
    if stat.S_ISDIR(a.st_mode):
        return True
    mode = stat.S_IMODE(a.st_mode) & ~0o022
    return (
        mode == stat.S_IMODE(b.st_mode)
        and a.st_size == b.st_size
        and filecmp.cmp(src, dst, shallow=False)
    )


def remove(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def main(argv: list[str]) -> int:
    ws, pristine = argv[1], argv[2]
    src, dst = entries(ws), entries(pristine)
    removed = changed = 0
    for rel in sorted(set(dst) - set(src), reverse=True):
        path = os.path.join(pristine, rel)
        if os.path.lexists(path):
            remove(path)
            removed += 1
    for rel in sorted(src):
        a, s, d = src[rel], os.path.join(ws, rel), os.path.join(pristine, rel)
        b = dst.get(rel)
        if b is not None and same(s, d, a, b):
            continue
        if b is not None and os.path.lexists(d):
            if stat.S_ISDIR(a.st_mode) and stat.S_ISDIR(b.st_mode):
                continue
            remove(d)
        if stat.S_ISLNK(a.st_mode):
            os.symlink(os.readlink(s), d)
        elif stat.S_ISDIR(a.st_mode):
            os.mkdir(d, stat.S_IMODE(a.st_mode) & ~0o022)
        else:
            shutil.copy2(s, d, follow_symlinks=False)
            os.chmod(d, stat.S_IMODE(a.st_mode) & ~0o022)
        changed += 1
    print(f"sync_pristine: {changed} written, {removed} removed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

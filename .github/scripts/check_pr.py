#!/usr/bin/env python3
"""CI gate: a submission PR must add/change exactly one folder under submissions/.

Usage: check_pr.py <base-sha> <head-sha>
Prints `folder=<path>`, `mode=<nginx|direct>` and `harness_only=<true|false>`
(for $GITHUB_OUTPUT) on stdout; diagnostics on stderr.
The serving mode comes from an optional one-word `serving` file in the
submission folder (`nginx` or `direct`); it defaults to `nginx`.
Changes that don't touch submissions/ at all (harness work by maintainers)
are tested against the reference implementation instead.
"""
import os
import re
import subprocess
import sys

EXAMPLE = "submissions/python-stdlib-example"
REQUIRED = ["install.sh", "build.sh", "start.sh", "README.md", ".gitignore"]
NAME_RE = re.compile(r"^[a-z0-9]+(?:[-.][a-z0-9]+)*$")
MAX_FILE_BYTES = 1_000_000

errors = []


def error(msg, file=None):
    errors.append(msg)
    loc = f" file={file}" if file else ""
    print(f"::error{loc}::{msg}", file=sys.stderr)


def main():
    base, head = sys.argv[1], sys.argv[2]
    if set(base) == {"0"} or not base:  # first push
        emit(EXAMPLE, harness_only=True)
        return 0
    diff = subprocess.run(["git", "diff", "--name-status", "--no-renames", f"{base}...{head}"],
                          check=True, capture_output=True, text=True).stdout.splitlines()
    changes = [line.split("\t", 1) for line in diff if line.strip()]

    folders, outside, deleted_folders = set(), [], set()
    for status, path in changes:
        parts = path.split("/")
        if parts[0] == "submissions" and len(parts) >= 3:
            folders.add(parts[1])
            if status == "D" and not os.path.isdir(os.path.join("submissions", parts[1])):
                deleted_folders.add(parts[1])
        else:
            outside.append(path)

    if not folders:
        print(f"no submission folder touched; testing the reference ({EXAMPLE})", file=sys.stderr)
        emit(EXAMPLE, harness_only=True)
        return 0

    if outside:
        for p in outside:
            error("Submission PRs may only change files inside submissions/<your-folder>/", p)
    live = folders - deleted_folders
    if len(live) != 1:
        error(f"A PR must touch exactly one submission folder; this one touches: {sorted(folders)}")
    if errors:
        return 1

    name = live.pop()
    folder = f"submissions/{name}"
    if not NAME_RE.match(name) or len(name) > 64:
        error(f"Folder name '{name}' must be lowercase <language>-<framework>-<github-username> "
              "(letters, digits, '-' and '.')", folder)
    for req in REQUIRED:
        if not os.path.isfile(os.path.join(folder, req)):
            error(f"Missing required file {folder}/{req}", f"{folder}/{req}")
    for dirpath, _, files in os.walk(folder):
        for f in files:
            p = os.path.join(dirpath, f)
            if os.path.islink(p):
                error("Symlinks are not allowed in submissions", p)
            elif os.path.getsize(p) > MAX_FILE_BYTES:
                error(f"File over {MAX_FILE_BYTES // 1000} KB - commit source only, no binaries/build output", p)
    mode = serving_mode(folder)
    if errors:
        return 1
    print(f"testing {folder} ({mode})", file=sys.stderr)
    emit(folder, mode)
    return 0


def serving_mode(folder):
    p = os.path.join(folder, "serving")
    if not os.path.isfile(p):
        return "nginx"
    with open(p, encoding="utf-8", errors="replace") as f:
        mode = f.read().strip()
    if mode not in ("nginx", "direct"):
        error(f"{folder}/serving must contain exactly 'nginx' or 'direct'", p)
    return mode


def emit(folder, mode="nginx", harness_only=False):
    print(f"folder={folder}")
    print(f"mode={mode}")
    print(f"harness_only={'true' if harness_only else 'false'}")


if __name__ == "__main__":
    sys.exit(main())

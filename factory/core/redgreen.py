"""Red→green proof: the tests in the change must fail without the fix and pass with it.

Runs in the item's clone so installed dependencies are reused. Non-test files changed by the
branch are temporarily reverted to the merge base (added files removed), the test command runs
and must fail; then everything is restored and the command must pass. A test that passes on
the base proves nothing about the fix, which is the most common hollow test in AI-written PRs.
A branch whose every changed non-test file is documentation records a docs-only exemption instead.
When the defect is in the tests themselves, the edits to existing test files are what is reverted.
"""
import base64
import os
import pathlib
import re
import stat
import subprocess
import tempfile

from factory.core import verdicts
from factory.core.slop import TEST_PATH, DOC_PATH
from factory.util import CommandError, git, iso, read_json, write_json

# DOC_PATH keeps these out of the reverted source, but only prose and images make a change docs-only. A .txt file
# outside a docs directory may be a build input (requirements.txt, CMakeLists.txt), and code under a docs directory
# (a docs site, a Go package named doc) still runs.
DOC_DIR = re.compile(r"(^|/)(docs?|\.changeset)/")
DOC_FILE = re.compile(r"\.(md|mdx|rst)$")
DOC_ASSET = re.compile(r"\.(md|mdx|rst|txt|adoc|png|jpe?g|gif|svg|webp)$", re.I)
SHA = re.compile(r"[0-9a-fA-F]{7,40}")


def _run(cmd, cwd, log_path, timeout):
    with tempfile.TemporaryDirectory(prefix="factory-test-cache-") as cache, open(log_path, "w") as log:
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPYCACHEPREFIX": cache}
        try:
            proc = subprocess.run(cmd, cwd=cwd, shell=True, stdout=log, stderr=subprocess.STDOUT, timeout=timeout, env=env)
            return proc.returncode
        except subprocess.TimeoutExpired:
            log.write(f"\n[factory] timed out after {timeout}s\n")
            return 124


def path_state(path):
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return {"kind": "absent"}
    content = b""
    if stat.S_ISLNK(mode):
        kind, content = "symlink", os.fsencode(os.readlink(path))
    elif stat.S_ISREG(mode):
        kind, content = "file", path.read_bytes()
    else:
        kind = "directory" if stat.S_ISDIR(mode) else "special"
    return {"kind": kind, "mode": mode, "content": base64.b64encode(content).decode("ascii")}


def restore_path(clone, ref, path):
    target = clone / path
    for parent in target.parents:
        if parent == clone:
            break
        if parent.is_symlink():
            raise RuntimeError(f"refusing restoration through symlinked parent: {path}")
    if git(clone, "ls-tree", ref, "--", path):
        git(clone, "restore", f"--source={ref}", "--worktree", "--", path)
    elif target.is_file() or target.is_symlink():
        target.unlink()
    elif target.exists():
        raise RuntimeError(f"expected file, found directory while restoring {path}")


def publish_result(path, result):
    with tempfile.NamedTemporaryFile(prefix=".redgreen-", suffix=".json", dir=path.parent, delete=False) as stream:
        pending = pathlib.Path(stream.name)
    try:
        write_json(pending, result)
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def changed(item, base, head, declared=True):
    """The non-test paths the branch changes: revertable source as (status, path) pairs, and documentation paths.

    declared=False ignores item.json test_files, so only TEST_PATH decides what is a test. Code or config under a
    docs directory is not documentation: it stays revertable source so its test proves red→green."""
    tests = set(item.meta.get("test_files", [])) if declared else set()
    changes, docs = [], []
    for line in git(item.clone, "diff", "--name-status", "--no-renames", f"{base}..{head}").splitlines():
        status, path = line.split("\t", 1)
        if path in tests or TEST_PATH.search(path):
            continue
        if DOC_PATH.search(path) and not (DOC_DIR.search(path) and not documentation(path)):
            docs.append(path)
        else:
            changes.append((status, path))
    return changes, docs


def documentation(path):
    return bool(DOC_FILE.search(path) or (DOC_DIR.search(path) and DOC_ASSET.search(path)))


def not_docs(changes, docs):
    """The changed non-test paths that keep a diff from being docs-only."""
    return [path for _, path in changes] + [path for path in docs if not documentation(path)]


def docs_only(item, base, head):
    """The docs-only exemption for base..head, or None unless every changed non-test file is documentation.

    Nothing at runtime is left to revert, so there is no red phase to run; the record says so explicitly instead.
    A file the implementer declared a test still counts as source here unless TEST_PATH agrees."""
    changes, docs = changed(item, base, head, declared=False)
    if not docs or not_docs(changes, docs):
        return None
    return {"at": iso(), "state": "complete", "kind": "docs-only", "base_sha": base, "head_sha": head,
            "docs": docs, "ok": True}


def test_edits(item, base, head):
    """The edited test files of a branch that repairs the tests themselves, else an empty list.

    item.json no_test_reason must say so. An added or removed test file gives none: without it the command fails
    because the file is missing, which proves nothing. A source file declared in test_files stays source, and so does
    a build input such as requirements.txt."""
    if not item.meta.get("no_test_reason") or not_docs(*changed(item, base, head, declared=False)):
        return []
    rows = [line.split("\t", 1) for line in
            git(item.clone, "diff", "--name-status", "--no-renames", f"{base}..{head}").splitlines()]
    tests = [(status, path) for status, path in rows if TEST_PATH.search(path)]
    return tests if all(status == "M" for status, _ in tests) else []


def exemption(item):
    """redgreen.json when it records a docs-only exemption, else None."""
    try:
        data = read_json(item.file("redgreen.json"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("kind") == "docs-only" else None


def exemption_problems(item, data, head):
    """Why a docs-only exemption does not cover the item at head; the diff is recomputed, never trusted."""
    if not head:
        return ["cannot recompute the item's diff: its head commit is unavailable"]
    try:
        changes, docs = changed(item, item.merge_base(), head, declared=False)
    except (OSError, CommandError) as error:
        return [f"cannot recompute the item's diff: {error}"]
    named = not_docs(changes, docs)
    if named:
        return [f"a docs-only exemption needs every changed non-test file to be documentation; the diff also changes {', '.join(named[:5])}"]
    if not docs:
        return ["a docs-only exemption needs a documentation change; the diff changes none"]
    sha = data.get("head_sha")
    if data.get("ok") is not True or data.get("state") != "complete" or not isinstance(sha, str) or not SHA.fullmatch(sha):
        return ["the docs-only exemption is incomplete"]
    if not verdicts.bound(item, head, sha):
        return [f"the docs-only exemption was recorded at {sha[:12]}, not the current head {head[:12]}"]
    return []


def run(item, timeout=1800):
    item.file("redgreen.json").unlink(missing_ok=True)
    recovery = item.file("restoration.json")
    if recovery.exists():
        raise SystemExit("an earlier restoration.json remains; inspect it before retrying red→green")
    meta, clone = item.meta, item.clone
    cmd = meta.get("test_cmd")
    if not cmd:
        try:
            exempt = docs_only(item, item.merge_base(), item.head_sha())
        except CommandError:
            exempt = None
        if exempt is None:
            raise SystemExit("item.json needs test_cmd (the focused test command, run from test_cwd)")
        publish_result(item.file("redgreen.json"), exempt)
        return exempt
    cwd = clone / meta.get("test_cwd", ".")
    branch = meta["branch"]

    if git(clone, "rev-parse", "--abbrev-ref", "HEAD") != branch:
        git(clone, "checkout", branch)
    if git(clone, "status", "--porcelain", "--untracked-files=no"):
        raise SystemExit(f"{clone} has uncommitted changes; commit or stash before red→green")

    base = item.merge_base()
    head = item.head_sha()
    changes, _ = changed(item, base, head)
    tests_only = False
    if not changes:
        exempt = docs_only(item, base, head)
        if exempt is not None:
            publish_result(item.file("redgreen.json"), exempt)
            return exempt
        changes = test_edits(item, base, head)
        tests_only = bool(changes)
        if not changes:
            raise SystemExit("no non-test source changes to revert; red→green needs a fix to remove. When the defect is "
                             "in existing test files, say so in item.json no_test_reason and rerun")
    for status, path in changes:
        if status == "D" and os.path.lexists(clone / path):
            raise SystemExit(f"restoration would overwrite an existing local path: {path}; move it aside before retrying")

    original = {path: path_state(clone / path) for _, path in changes}
    red_log, green_log = item.file("redgreen-red.log"), item.file("redgreen-green.log")
    write_json(recovery, {"head_sha": head, "reverted": list(original)})
    mutated = False
    try:
        for _, path in changes:
            restore_path(clone, base, path)
        expected = git(clone, "diff", "--binary", "--no-ext-diff", head)
        before = {path: path_state(clone / path) for _, path in changes}
        try:
            red = _run(cmd, cwd, red_log, timeout)
        finally:
            after = {path: path_state(clone / path) for _, path in changes}
            actual = git(clone, "diff", "--binary", "--no-ext-diff", head)
            mutations = [{"path": path, "before": before[path], "after": after[path]} for path in before if before[path] != after[path]]
            mutated = bool(mutations) or expected != actual
            if mutated:
                item.file("redgreen-mutations.patch").write_text(actual)
                write_json(item.file("redgreen-mutations.json"), {"paths": mutations})
    finally:
        problems = []
        for _, path in changes:
            try:
                restore_path(clone, head, path)
                if original[path]["kind"] == "file":
                    (clone / path).chmod(stat.S_IMODE(original[path]["mode"]))
                if path_state(clone / path) != original[path]:
                    problems.append(f"{path}: restoration verification failed")
            except (OSError, RuntimeError) as error:
                problems.append(f"{path}: {error}")
        if problems or git(clone, "status", "--porcelain", "--untracked-files=no"):
            raise SystemExit(f"{clone} not restored cleanly after red phase; inspect restoration.json: {'; '.join(problems)}")
        recovery.unlink()
    green = None if mutated else _run(cmd, cwd, green_log, timeout)

    result = {
        "at": iso(),
        "state": "complete",
        "base_sha": base,
        "head_sha": head,
        "cmd": cmd,
        "cwd": str(pathlib.Path(meta.get("test_cwd", "."))),
        "reverted": [p for _, p in changes],
        "red_exit": red,
        "green_exit": green,
        "ok": not mutated and 0 < red < 124 and green == 0,
    }
    if tests_only:
        result["kind"] = "tests-only"
    publish_result(item.file("redgreen.json"), result)
    return result

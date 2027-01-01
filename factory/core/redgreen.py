"""Red→green proof: the tests in the change must fail without the fix and pass with it.

Runs in the item's clone so installed dependencies are reused. Non-test files changed by the
branch are temporarily reverted to the merge base (added files removed), the test command runs
and must fail; then everything is restored and the command must pass. A test that passes on
the base proves nothing about the fix, which is the most common hollow test in AI-written PRs.
A branch whose every changed non-test file is documentation records a docs-only exemption instead.
When the defect is in the tests themselves, the edits to existing test files are what is reverted.

Red has to come from a wrong value: a test that only names what the fix adds fails on any base (FreshRSS #9994, 2026-12-26), so
then a small mutation of the fix must fail it too. And green has to hold: the command is repeated, because a test that fails once
in thirty runs is the maintainers' trouble after the merge (openchamber #9667, 2026-12-26).
"""
import base64
import concurrent.futures
import itertools
import os
import pathlib
import re
import stat
import subprocess
import tempfile
import threading
import time

from factory.core import verdicts
from factory.core.slop import TEST_PATH, DOC_PATH, parse_diff
from factory.util import CONFIG, CommandError, git, iso, read_json, write_json

# DOC_PATH keeps these out of the reverted source, but only prose and images make a change docs-only. A .txt file
# outside a docs directory may be a build input (requirements.txt, CMakeLists.txt), and code under a docs directory
# (a docs site, a Go package named doc) still runs.
DOC_DIR = re.compile(r"(^|/)(docs?|\.changeset)/")
DOC_FILE = re.compile(r"\.(md|mdx|rst)$")
DOC_ASSET = re.compile(r"\.(md|mdx|rst|txt|adoc|png|jpe?g|gif|svg|webp)$", re.I)
SHA = re.compile(r"[0-9a-fA-F]{7,40}")
COLOUR = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# What a runner or compiler prints when the test names something that is not there.
MISSING = re.compile(
    r"undeclared (?:static property|identifier|variable|function|\(first use)|[Cc]all to undefined (?:method|function)|[Uu]ndefined (?:constant|class constant|reference to|symbol|"
    r"method|local variable)|\bundefined: \w|Class \"[^\"]+\" (?:does not exist|not found)|\bis not a (?:function|constructor)\b|\bis not defined\b|Cannot find (?:module|package|name|symbol)|"
    r"cannot find symbol|does not provide an export named|has no exported member|Failed to (?:resolve|load) (?:import|url|entry)|Could not resolve \"|\bTS(?:1\d{3}|2304|2305|2307|2339|2353|2551|2552|2554|2724)\b|"
    r"AttributeError: .*has no attribute|\b(?:ImportError|ModuleNotFoundError|NameError|NoMethodError|LoadError|SyntaxError|IndentationError|ParseError|UnboundLocalError)\b|"
    r"[Pp]arse error|[Ss]yntax error|unexpected keyword argument|takes \d+ positional arguments?|missing \d+ required positional|\[(?:build|setup) failed\]|unknown field|"
    r"(?:too many|not enough) arguments in call|has no field or method|\berror\[E\d{4}\]|\berror CS\d{4}\b|implicit declaration of function|unknown type name|no member named|"
    r"has no member|fatal error: .*No such file")
# What it prints when a value was compared and found wrong.
COMPARED = re.compile(
    r"AssertionError|AssertionFailed|ComparisonFailure|ERR_ASSERTION|Failed asserting|[Aa]ssertion.*failed|expect\((?:received|.*)\)\.(?:not\.)?to\w+\(expected|"
    r"Assert\.\w+\(\) Failure|^\s*(?:Error:\s*)?(?:Not equal|Should )|^E\s+assert\b|^\s*(?:[-+*] )?(?:Expected|Received|Actual|expected|actual|got|want)\b[^()]*:|\bgot\b.*\bwant\b|"
    r"\bwant\b.*\bgot\b|\bexpected\b.*\b(?:got|but|to (?:be|equal|have|contain|match))\b|^\s*(?:left|right): ")
QUICK_SECONDS, COPIES, QUICK_BUDGET = 10, 4, 120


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


def missing_name(log):
    """The line of a red log that names something unknown when nothing in it compares a value; None otherwise."""
    lines = COLOUR.sub("", log).splitlines()
    absent = [line.strip() for line in lines if MISSING.search(line) and not line.lstrip().startswith("ok ")]
    return absent[0][:200] if absent and not any(COMPARED.search(line) and not MISSING.search(line) for line in lines) else None


def log_text(path):
    return path.read_text(errors="replace") if path.exists() else ""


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

    red_log, green_log = item.file("redgreen-red.log"), item.file("redgreen-green.log")
    paths = [path for _, path in changes]
    repeat = meta.get("repeat_cmd") or cmd
    commands = [(cmd, red_log)] + ([(repeat, item.file("redgreen-repeat.log"))] if repeat != cmd else [])

    def revert():
        for path in paths:
            restore_path(clone, base, path)

    exits, mutated = altered(item, head, paths, revert, commands, cwd, timeout)
    red, why, wrong = exits[0], [], None
    if len(exits) > 1 and exits[1] == 0:
        why.append("repeat_cmd passes without the fix; it has to run the changed tests")
    unknown = missing_name(log_text(red_log)) if 0 < red < 124 and not mutated and not tests_only else None
    if unknown or (meta.get("wrong_value") and not mutated):
        problem, wrong = wrong_value(item, base, head, paths, unknown, (cmd, cwd, timeout))
        if problem:
            why.append(problem)
    green, repeats, unsettled = None, None, False
    if not mutated:
        started = time.monotonic()
        green = _run(cmd, cwd, green_log, timeout)
        if green == 0 and 0 < red < 124 and not why:
            repeats = repeated(item, repeat, cwd, time.monotonic() - started, timeout)
            if repeats["failed"]:
                why.append(f"at the head the tests failed {repeats['failed']} of {repeats['runs']} runs; read redgreen-repeat.log and make them stable")
            elif unsettled := bool(repeats.get("after_failure")) and repeats["runs"] < repeats["wanted"]:
                why.append(f"runs beside each other failed, and the time left room for only {repeats['runs']} of {repeats['wanted']} runs alone; run bin/factory redgreen again")
            elif repeats["runs"] < repeats["wanted"] and not meta.get("repeat_cmd"):
                why.append(f"only {repeats['runs']} of {repeats['wanted']} repeats fit into the time; name just the changed test cases in item.json repeat_cmd")

    result = {
        "at": iso(),
        "state": "incomplete" if unsettled else "complete",
        "base_sha": base,
        "head_sha": head,
        "cmd": cmd,
        "cwd": str(pathlib.Path(meta.get("test_cwd", "."))),
        "reverted": paths,
        "red_exit": red,
        "green_exit": green,
        "ok": not mutated and 0 < red < 124 and green == 0 and not why,
    }
    result.update({key: value for key, value in (("why", "; ".join(why)), ("wrong_value", wrong), ("repeats", repeats)) if value})
    if tests_only:
        result["kind"] = "tests-only"
    publish_result(item.file("redgreen.json"), result)
    return result


def altered(item, head, paths, change, commands, cwd, timeout):
    """(exit codes of the commands while `change` holds in the checkout, whether a command itself edited tracked files). The paths are
    put back afterwards, and restoration.json stays behind when that fails."""
    clone, recovery = item.clone, item.file("restoration.json")
    original = {path: path_state(clone / path) for path in paths}
    write_json(recovery, {"head_sha": head, "reverted": paths})
    mutated, exits = False, []
    try:
        change()
        expected = git(clone, "diff", "--binary", "--no-ext-diff", head)
        before = {path: path_state(clone / path) for path in paths}
        try:
            for command, log in commands:
                exits.append(_run(command, cwd, log, timeout))
        finally:
            after = {path: path_state(clone / path) for path in paths}
            actual = git(clone, "diff", "--binary", "--no-ext-diff", head)
            mutations = [{"path": path, "before": before[path], "after": after[path]} for path in before if before[path] != after[path]]
            mutated = bool(mutations) or expected != actual
            if mutated:
                item.file("redgreen-mutations.patch").write_text(actual)
                write_json(item.file("redgreen-mutations.json"), {"paths": mutations})
    finally:
        problems = []
        for path in paths:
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
    return exits, mutated


def wrong_value(item, base, head, paths, unknown, how):
    """(why the proof with a wrong value fails or None, its record). item.json wrong_value names one text in the lines the fix adds
    and what to put there instead; the test has to notice, and by more than an unknown name."""
    because = f"the test fails without the fix only because a name is unknown ({unknown}); " if unknown else ""
    ask = because + "set item.json wrong_value {\"file\", \"from\", \"to\"}: a text that stands once in the file, in lines the fix adds, and one that makes its result wrong"
    value = item.meta.get("wrong_value")
    if not isinstance(value, dict) or any(not isinstance(value.get(key), str) for key in ("file", "from", "to")) or not value["from"] or value["from"] == value["to"]:
        return ask, None
    path, clone = value["file"], item.clone
    text = (clone / path).read_bytes().decode("utf-8", "surrogateescape") if path in paths and (clone / path).is_file() else ""
    if text.count(value["from"]) != 1:
        return ask, None
    first = text[:text.index(value["from"])].count("\n") + 1
    added = parse_diff(git(clone, "diff", "--unified=0", "--no-color", "--no-ext-diff", f"{base}..{head}", "--", path)).get(path, {}).get("added_at", [])
    if not set(range(first, first + value["from"].rstrip("\n").count("\n") + 1)) <= set(added):
        return ask, None

    def change():
        (clone / path).write_bytes(text.replace(value["from"], value["to"]).encode("utf-8", "surrogateescape"))

    cmd, cwd, timeout = how
    log = item.file("redgreen-wrong-value.log")
    (code,), mutated = altered(item, head, [path], change, [(cmd, log)], cwd, timeout)
    record = {**{key: value[key] for key in ("file", "from", "to")}, "exit": code}
    if mutated or code >= 124:
        return "the run with the wrong value did not finish cleanly; read redgreen-wrong-value.log", record
    if code == 0:
        return f"the test passes with {value['to']!r} in place of {value['from']!r}; make it check the value", record
    if again := missing_name(log_text(log)):
        return f"the wrong value also fails only because a name is unknown ({again}); choose one that still runs", record
    return None, record


def repeated(item, cmd, cwd, seconds, timeout):
    """How often the command passed at the head: at least test_repeats times where they fit into test_repeat_minutes, and more often
    when it is quick, since twenty runs catch a test that fails once in thirty only half of the time. The first failure ends it.
    Quick runs go beside each other in the one checkout, where a port or a build directory can fail them: after a failure they
    run again one at a time, and only a failure of those counts; without the time for them (`after_failure` with fewer runs than wanted)
    nobody knows which it was. The time that is left is the limit of each run."""
    limits, began = CONFIG["limits"], time.monotonic()
    wanted = limits.get("test_repeats", 20)
    most = max(wanted, limits.get("test_repeats_quick", 100))

    def together(copies):
        numbers, failed, done, lock = itertools.count(1), [], [], threading.Lock()

        def more():
            """The seconds the next run may take, or 0 when there is none."""
            with lock:
                number, spent = next(numbers), time.monotonic() - began
                left = limits.get("test_repeat_minutes", 10) * 60 - spent
                again = not failed and number <= most and max(done, default=seconds) < left and (number <= wanted or spent < QUICK_BUDGET)
                return min(left, timeout) if again else 0

        def work(copy):
            log = item.file(f"redgreen-repeat-{copy}.log")
            while allowed := more():
                started = time.monotonic()
                code = _run(cmd, cwd, log, allowed)
                if code == 124 and allowed < timeout:
                    break  # our time is over; the test has not failed
                with lock:
                    done.append(time.monotonic() - started)
                    if code:
                        failed.append(code)
                        log.replace(item.file("redgreen-repeat.log"))
                        return
            log.unlink(missing_ok=True)

        with concurrent.futures.ThreadPoolExecutor(copies) as pool:
            list(pool.map(work, range(copies)))
        return {"cmd": cmd, "runs": len(done), "failed": len(failed), "wanted": wanted, "copies": copies, "seconds": round(time.monotonic() - began)}

    copies = 1 if seconds > QUICK_SECONDS else COPIES
    result = together(copies)
    return {**together(1), "after_failure": True} if result["failed"] and copies > 1 else result

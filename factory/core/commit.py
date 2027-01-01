"""Commit and push the factory's own checkout: the coordinator's stage, scan, commit and push chain as one command."""
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import time

from factory.core import publication, rulelock
from factory.core.leaks import CONFIG_FILE
from factory.util import CONFIG, GIT_FLOOR, ROOT, CommandError, committed, git, git_version, run

# Same limit as .githooks/pre-commit.
LIMIT = 2 * 1024 * 1024
MEDIA = re.compile(r"\.(?:png|jpe?g|gif|webp|ico|pdf|webm|mp4|woff2?|wasm)$", re.I)
# The scan runs in leaks.scan's scrubbed environment; these would make git stage and commit another index than the one scanned.
PINNED = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")
# gitleaks logs these and still exits 0 when git diff failed or the scan stopped early.
SCAN_ERRORS = (" ERR ", "stderr is not empty", "partial scan")
LOG_POLICY = ("Keep raw validation logs local in the shift's run directory; do not commit them or rename them to .txt to bypass ignore rules. "
              "Commit a concise result with the command, exit code and local log path instead.")
ZERO = "0" * 40
# `next` prints the command with this title to fill in; three commits went out with it (b7be51d8f, 1ee708b16, 826abf37f).
PLACEHOLDER = re.compile(r"<[^<>]*>|TODO|\.{3}|…", re.I)


def title_problem(message):
    """Why this is no title: the history is how the owner sees what a session did."""
    title = message.strip().splitlines()[0].strip() if message.strip() else ""
    if PLACEHOLDER.fullmatch(title) or "<what changed>" in title or len(re.findall(r"[^\W_][\w'#./-]*", title)) < 3:
        return f"{title!r} says nothing; give the commit a title of at least three words that names what changed"
    return None


def preflight(paths):
    pinned = [k for k in PINNED if k in os.environ]
    if pinned:
        raise ValueError("unset " + ", ".join(pinned) + ": the secret scan only reads the factory's own index")
    root = ROOT.resolve()
    outside = [p for p in paths if not pathlib.Path(p).resolve().is_relative_to(root)]
    if outside:
        raise ValueError("paths outside the factory: " + ", ".join(outside))
    branch = git(ROOT, "symbolic-ref", "--short", "-q", "HEAD", check=False)
    if branch != "main":
        raise ValueError(f"factory records must be committed on main; HEAD is {branch or 'detached'}. "
                         "Return to main without discarding work; do not create a temporary branch for records.")
    return branch, ROOT / git(ROOT, "rev-parse", "--git-path", "index")


def state():
    """HEAD and the index entries: what another git process changes when it stages or commits."""
    return git(ROOT, "rev-parse", "-q", "--verify", "HEAD", check=False), git(ROOT, "ls-files", "--stage", "-z")


class Index:
    """The index before staging, put back on refusal only if no other git process changed HEAD or the entries since this command staged."""

    def __init__(self, path):
        self.path, self.after = path, None
        try:
            with open(path, "rb") as handle:
                self.before, self.stat = handle.read(), os.fstat(handle.fileno())
        except FileNotFoundError:
            self.before = self.stat = None

    def mark(self):
        self.after = state()

    def restore(self):
        if self.after is None:
            return None
        lock = self.path.with_name(self.path.name + ".lock")
        try:
            handle = open(lock, "xb")
        except OSError as error:
            return f"could not take {lock} ({error.strerror})"
        try:
            with handle:
                if state() != self.after:
                    raise ValueError("another git process changed HEAD or the index after this command staged")
                if self.before is None:
                    self.path.unlink(missing_ok=True)
                    lock.unlink()
                    return None
                handle.write(self.before)
            # Git re-reads entries written in the same second as the index (racy git); a new mtime would hide those edits.
            os.utime(lock, ns=(self.stat.st_atime_ns, self.stat.st_mtime_ns))
            os.replace(lock, self.path)
        except (OSError, ValueError, CommandError) as error:
            lock.unlink(missing_ok=True)
            return str(error)
        return None


def check_ignored(selected):
    ignored = run(["git", "-C", str(ROOT), "check-ignore", "-z", "--stdin"],
                  input="\0".join(map(str, selected)) + "\0", check=False)
    if ignored.returncode not in (0, 1):
        raise CommandError(ignored.stderr.strip() or "could not check ignored paths")
    if ignored.stdout:
        names = [name for name in ignored.stdout.split("\0") if name]
        reason = "ignored paths are not commit records: " + ", ".join(names)
        if any(pathlib.Path(name).suffix == ".log" for name in names):
            reason += ". " + LOG_POLICY
        raise ValueError(reason)


def within(name, selected):
    return any((ROOT / name).is_relative_to(path) for path in selected)


def stage(index):
    try:
        git(ROOT, "add", "-u")
    finally:
        index.mark()
    tree = git(ROOT, "write-tree")
    return tree, changes(tree)


def changes(tree, base=None):
    """What the tree changes against HEAD (or the given base commit): the files this command scans and commits."""
    head = base if base is not None else git(ROOT, "rev-parse", "-q", "--verify", "HEAD", check=False)
    base_tree = git(ROOT, "rev-parse", "-q", "--verify", f"{head}^{{tree}}", check=False) if head else ""
    base_tree = base_tree or git(ROOT, "hash-object", "-t", "tree", os.devnull)
    fields = [f for f in git(ROOT, "diff-tree", "-r", "--no-renames", "--name-status", "-z", base_tree, tree).split("\0") if f]
    return list(zip(fields[0::2], fields[1::2]))


def empty_tree():
    return git(ROOT, "hash-object", "-t", "tree", os.devnull)


def oversized(tree, paths):
    entries = tree_entries(tree, paths)
    blobs = [(path, entries[path][1]) for path in paths if path in entries and entries[path][0] != "160000"]
    if not blobs:
        return []
    sizes = run(["git", "-C", str(ROOT), "cat-file", "--batch-check=%(objectsize)"],
                input="".join(f"{sha}\n" for _, sha in blobs)).stdout.splitlines()
    if len(sizes) != len(blobs) or not all(s.isdigit() for s in sizes):
        raise CommandError("could not read the size of every staged file")
    return [f"{path} ({size} bytes)" for (path, _), size in zip(blobs, sizes) if int(size) > LIMIT]


def binary_paths(tree, paths):
    """Staged blobs git treats as binary (NUL bytes); gitleaks cannot see a secret in them. Pictures, recordings, fonts and
    the like are evidence the factory records in every item, so only a file that should have been text is refused."""
    entries, found = tree_entries(tree, paths), []
    for path in paths:
        entry = entries.get(path)
        if entry is None or entry[0] == "160000" or MEDIA.search(path):
            continue
        proc = subprocess.run(["git", "-C", str(ROOT), "cat-file", "blob", entry[1]], capture_output=True, env=commit_env())
        if proc.returncode:
            raise CommandError(f"could not read {path} for the secret scan")
        if b"\0" in proc.stdout:
            found.append(path)
    return found


def scan_env(index=None, attr_source=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GITLEAKS_", "GIT_"))}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    if attr_source is not None:
        env["GIT_ATTR_SOURCE"] = attr_source
    return env


def leaks(index=None, attr_source=None):
    # gitleaks always loads <source>/.gitleaksignore; no flag turns that off.
    if os.path.lexists(ROOT / ".gitleaksignore"):
        return ".gitleaksignore in the factory root would waive gitleaks findings; remove it (factory commit takes no waivers)"
    installed = run(["git", "--version"], check=False).stdout.strip()
    if git_version(installed) < GIT_FLOOR:
        return f"the secret scan needs git {GIT_FLOOR[0]}.{GIT_FLOOR[1]} or newer, this machine has {installed or 'none'}"
    command = ["gitleaks", "protect", "--staged", "--redact", "--no-banner", "--no-color", "--config", str(CONFIG_FILE),
               "--gitleaks-ignore-path", os.devnull, "--ignore-gitleaks-allow", "--report-format", "json", "--report-path", "-"]
    try:
        proc = run(command, cwd=ROOT, check=False, env=scan_env(index, attr_source), timeout=300)
    except (OSError, CommandError) as error:
        return f"gitleaks could not run ({error})"
    if proc.returncode == 0:
        errors = [line.strip() for line in proc.stderr.splitlines() if any(e in line for e in SCAN_ERRORS)]
        if not errors:
            return None
        return "gitleaks exited 0 but the scan did not finish: " + "; ".join(errors)[-500:]
    try:
        found = [f"{r['RuleID']} in {r['File']}:{r['StartLine']}" for r in json.loads(proc.stdout)]
    except (ValueError, KeyError, TypeError):
        found = []
    if not found:
        return f"gitleaks exited {proc.returncode} without a readable report: {proc.stderr.strip()[-500:]}"
    return f"gitleaks found {len(found)} leak(s): " + "; ".join(found)


def check(tree, changes, index=None, attr_source=None):
    rules = rulelock.refused_changes(ROOT, tree, changes)
    if rules:
        raise ValueError(f"not committed, these decide what the factory may do: {', '.join(rules)}. {rulelock.REQUEST}")
    big = oversized(tree, [p for status, p in changes if status != "D"])
    if big:
        raise ValueError(f"staged files over {LIMIT} bytes: " + ", ".join(big))
    binary = binary_paths(tree, [p for status, p in changes if status != "D"])
    if binary:
        raise ValueError("binary files cannot be scanned for secrets; keep them out of the commit: " + ", ".join(binary))
    # Ignore every attribute source: a working-tree or committed .gitattributes must not hide content from gitleaks.
    found = leaks(index, attr_source or empty_tree())
    if found:
        raise ValueError(found)


def unchanged(tree):
    now = git(ROOT, "write-tree")
    if now != tree:
        raise ValueError(f"the index changed after the secret scan (scanned tree {tree}, index now {now}); nothing was committed")


def commit_env():
    return {k: v for k, v in os.environ.items() if not k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))}


def identity_args():
    return ["-c", f"user.name={CONFIG['git_name']}", "-c", f"user.email={CONFIG['git_email']}"]


def commit(message):
    run(["git", "-C", str(ROOT), *identity_args(), "commit", "-q", "-m", message], env=commit_env())


def git_env(env, *args, check=True):
    return run(["git", "-C", str(ROOT), *args], env=env, check=check).stdout.strip()


def tree_entries(tree, paths):
    if not tree or not paths:
        return {}
    proc = run(["git", "-C", str(ROOT), "--literal-pathspecs", "ls-tree", "-z", tree, "--", *paths])
    entries = {}
    for item in proc.stdout.split("\0"):
        if item:
            meta, path = item.split("\t", 1)
            mode, _kind, sha = meta.split()
            if mode != "040000":
                entries[path] = (mode, sha)
    return entries


def index_entries(index_file, paths):
    if not paths:
        return {}
    env = {**commit_env(), "GIT_INDEX_FILE": str(index_file)} if index_file else commit_env()
    proc = run(["git", "-C", str(ROOT), "--no-optional-locks", "--literal-pathspecs", "ls-files", "--stage", "-z", "--", *paths],
               env=env, check=False)
    if proc.returncode:
        raise CommandError(proc.stderr.strip() or "could not read the index entries")
    entries = {}
    for item in proc.stdout.split("\0"):
        if item:
            meta, path = item.split("\t", 1)
            mode, sha, stage = meta.split()
            entries.setdefault(path, []).append((mode, sha, int(stage)))
    return entries


def entry_value(entries, path):
    found = entries.get(path)
    if not found:
        return None
    if len(found) != 1 or found[0][2] != 0:
        return "unmerged"
    return found[0][:2]


def index_values(index_file, paths):
    entries = index_entries(index_file, paths)
    return {path: entry_value(entries, path) for path in entries}


def watch_paths(paths):
    """Changed paths and their ancestors: a D/F conflict against another run's staged entry shows up in these."""
    watched = set(paths)
    for path in paths:
        parts = pathlib.PurePosixPath(path).parts
        for index in range(1, len(parts)):
            watched.add("/".join(parts[:index]))
    return sorted(watched)


def staged_renames():
    """Renames the shared index has staged; one half inside --path and the other outside would split the rename."""
    if not git(ROOT, "rev-parse", "-q", "--verify", "HEAD", check=False):
        return []
    fields = [f for f in run(["git", "-C", str(ROOT), "--no-optional-locks", "diff", "--cached", "--name-status", "-z", "-M"],
                             env=commit_env()).stdout.split("\0") if f]
    renames, at = [], 0
    while at < len(fields):
        status = fields[at]
        at += 1
        if status[:1] in ("R", "C"):
            old, new = fields[at], fields[at + 1]
            at += 2
            if status[:1] == "R":
                renames.append((old, new))
        else:
            at += 1
    return renames


def check_renames(selected):
    for old, new in staged_renames():
        if within(old, selected) != within(new, selected):
            raise ValueError(f"staged rename {old} -> {new} crosses --path; commit both halves together or unstage it")


def check_index_compatible(paths, snapshot, current, old_entries, new_entries):
    """The shared index must hold only old HEAD or the committed entries for these paths, so updating it loses nothing."""
    for path in paths:
        before, now = entry_value(snapshot, path), entry_value(current, path)
        old, new = old_entries.get(path), new_entries.get(path)
        if before == "unmerged" or now == "unmerged":
            raise ValueError(f"unmerged index entry for {path}; resolve it first")
        if now != before:
            if now not in (old, new):
                raise ValueError(f"the index entry for {path} changed by another process while committing; nothing was committed")
        elif now is None:
            if old is not None and new is not None:
                raise ValueError(f"{path} is staged as deleted in the shared index; commit or unstage that deletion first")
        elif now not in (old, new):
            raise ValueError(f"{path} has staged changes that differ from the working tree; commit or unstage them first")


def run_hook(name, args, env):
    command = ["git", "-C", str(ROOT), "hook", "run", "--ignore-missing", name]
    if args:
        command += ["--", *args]
    proc = run(command, env=env, check=False)
    if proc.returncode:
        detail = (proc.stderr or proc.stdout).strip()[-500:]
        raise ValueError(f"{name} hook failed ({proc.returncode})" + (f": {detail}" if detail else ""))


def run_hooks(directory, message, env):
    """Run the hooks a plain git commit runs; pre-commit and commit-msg see the private index being committed."""
    path = directory / "COMMIT_EDITMSG"
    path.write_text(run(["git", "-C", str(ROOT), "stripspace"], input=message).stdout)
    run_hook("pre-commit", (), env)
    run_hook("prepare-commit-msg", (str(path), "message"), env)
    run_hook("commit-msg", (str(path),), env)
    cleaned = run(["git", "-C", str(ROOT), "stripspace"], input=path.read_text()).stdout
    if not cleaned.strip():
        raise ValueError("empty commit message")
    path.write_text(cleaned)
    return path


def commit_tree(tree, old_head, message_file):
    args = ["git", "-C", str(ROOT), *identity_args(), "commit-tree", tree]
    if old_head:
        args += ["-p", old_head]
    if git(ROOT, "config", "--bool", "--get", "commit.gpgsign", check=False) == "true":
        args += ["-S"]
    args += ["-F", str(message_file)]
    return run(args, env=commit_env()).stdout.strip()


def update_ref_and_index(branch, index_path, old_head, new_commit, changes, snapshot, old_entries, new_entries, directory, subject, selected):
    """Move the ref only if HEAD is still the scanned parent, then teach the shared index the committed paths while it is locked."""
    lock = index_path.with_name(index_path.name + ".lock")
    deadline = time.monotonic() + 2
    while True:
        try:
            handle = open(lock, "xb")
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise ValueError(f"could not take {lock}: another git process holds it; nothing was committed")
            time.sleep(0.05)
        except OSError as error:
            raise ValueError(f"could not take {lock} ({error.strerror}); nothing was committed")
    replaced = False
    try:
        check_renames(selected)
        copy = directory / "shared-index"
        if index_path.exists():
            copy.write_bytes(index_path.read_bytes())
        elif old_head:
            git_env({**commit_env(), "GIT_INDEX_FILE": str(copy)}, "read-tree", old_head)
        else:
            git_env({**commit_env(), "GIT_INDEX_FILE": str(copy)}, "read-tree", "--empty")
        paths = [path for _, path in changes]
        check_index_compatible(paths, snapshot, index_entries(copy, paths), old_entries, new_entries)
        watched = watch_paths(paths)
        before = index_values(copy, watched)
        entries = []
        for status, path in changes:
            if status == "D":
                entries.append(f"0 {ZERO}\t{path}\0")
            elif path in new_entries:
                entries.append(f"{new_entries[path][0]} {new_entries[path][1]}\t{path}\0")
            else:
                raise CommandError(f"could not read the staged entry for {path}")
        run(["git", "-C", str(ROOT), "update-index", "-z", "--index-info"], input="".join(entries),
            env={**commit_env(), "GIT_INDEX_FILE": str(copy)})
        after = index_values(copy, watched)
        for path in sorted((set(before) | set(after)) - set(paths)):
            if before.get(path) != after.get(path):
                raise ValueError(f"committing {path} would drop or change another run's staged entry for {path}; commit or unstage it first")
        updated = copy.read_bytes()
        current_head = git(ROOT, "rev-parse", "-q", "--verify", "HEAD", check=False)
        current_branch = git(ROOT, "symbolic-ref", "--short", "-q", "HEAD", check=False)
        if current_head != old_head or current_branch != branch:
            raise ValueError(f"HEAD changed from {old_head or 'unborn'} to {current_head or 'unborn'} while committing; nothing was committed")
        handle.write(updated)
        handle.flush()
        handle.close()
        ref = f"refs/heads/{branch}"
        updated_ref = run(["git", "-C", str(ROOT), *identity_args(), "update-ref", "-m", f"commit: {subject}", ref, new_commit, old_head],
                          env=commit_env(), check=False)
        if updated_ref.returncode:
            now = git(ROOT, "rev-parse", "-q", "--verify", "HEAD", check=False)
            if now != old_head:
                raise ValueError(f"HEAD changed from {old_head or 'unborn'} to {now or 'unborn'} while committing; nothing was committed")
            raise ValueError(f"could not update {ref}: {updated_ref.stderr.strip()}; nothing was committed")
        try:
            os.replace(lock, index_path)
            replaced = True
        except OSError as error:
            rollback = run(["git", "-C", str(ROOT), *identity_args(), "update-ref", ref, old_head, new_commit],
                           env=commit_env(), check=False) if old_head \
                else run(["git", "-C", str(ROOT), *identity_args(), "update-ref", "-d", ref, new_commit], env=commit_env(), check=False)
            if rollback.returncode:
                raise ValueError(f"committed {new_commit} but could not update the shared index ({error}) or roll it back; "
                                 "the commit stays local and was not pushed")
            raise ValueError(f"could not update the shared index ({error}); the commit was rolled back and nothing was committed")
    finally:
        if not replaced:
            try:
                handle.close()
            except OSError:
                pass
            lock.unlink(missing_ok=True)


def selected_commit(message, paths, branch, index_path, result, push):
    """Commit --path from a private index built from HEAD, so another run's staged changes are never scanned or committed."""
    old_head = git(ROOT, "rev-parse", "-q", "--verify", "HEAD", check=False)
    directory = pathlib.Path(tempfile.mkdtemp(prefix="factory-commit-", dir=str(index_path.parent)))
    private = directory / "index"
    env = {**commit_env(), "GIT_INDEX_FILE": str(private)}
    try:
        if old_head:
            git_env(env, "read-tree", old_head)
        else:
            git_env(env, "read-tree", "--empty")
        selected = [pathlib.Path(os.path.abspath(p)) for p in paths]
        check_renames(selected)
        check_ignored(selected)
        git_env(env, "--literal-pathspecs", "add", "--", *map(str, selected))
        tree = git_env(env, "write-tree")
        changed = changes(tree, old_head)
        result["staged"] = [f"{status} {path}" for status, path in changed]
        if not changed:
            return {**result, "ok": True}
        changed_paths = [path for _, path in changed]
        old_entries, new_entries = tree_entries(old_head, changed_paths), tree_entries(tree, changed_paths)
        snapshot = index_entries(index_path, changed_paths)
        check_index_compatible(changed_paths, snapshot, snapshot, old_entries, new_entries)
        check(tree, changed, index=private)
        if git_env(env, "write-tree") != tree:
            raise ValueError("the private index changed after the secret scan; nothing was committed")
        message_file = run_hooks(directory, message, env)
        if git_env(env, "write-tree") != tree:
            raise ValueError("a hook changed the staged changes after the secret scan; nothing was committed")
        head_now = git(ROOT, "rev-parse", "-q", "--verify", "HEAD", check=False)
        branch_now = git(ROOT, "symbolic-ref", "--short", "-q", "HEAD", check=False)
        if head_now != old_head or branch_now != branch:
            raise ValueError(f"HEAD changed from {old_head or 'unborn'} to {head_now or 'unborn'} while committing; nothing was committed")
        new_commit = commit_tree(tree, old_head, message_file)
        lines = message_file.read_text().splitlines()
        subject = lines[0] if lines else ""
        update_ref_and_index(branch, index_path, old_head, new_commit, changed, snapshot, old_entries, new_entries, directory, subject, selected)
        try:
            run(["git", "-C", str(ROOT), "hook", "run", "--ignore-missing", "post-commit"],
                env={**commit_env(), "GIT_INDEX_FILE": str(index_path)}, check=False)
        except (OSError, CommandError):
            pass
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    result["commit"] = git(ROOT, "rev-parse", "HEAD")
    committed = git(ROOT, "rev-parse", "HEAD^{tree}")
    if committed != tree:
        return {**result, "refused_reason": f"commit {result['commit']} has tree {committed}, not the scanned tree {tree}; it stays local and was not pushed"}
    if push:
        code = publication.run("push", ["origin", branch], cwd=ROOT)
        if code:
            return {**result, "refused_reason": f"committed locally; push to origin {branch} failed (exit {code})"}
        result["pushed"] = True
    return {**result, "ok": True}


def run_commit(message, paths=(), push=True):
    result = _run_commit(message, paths, push)
    if result["commit"]:
        committed([line.partition(" ")[2] for line in result["staged"]], ROOT)
    return result


def _run_commit(message, paths, push):
    result = {"ok": False, "commit": None, "pushed": False, "staged": [], "refused_reason": title_problem(message)}
    if result["refused_reason"]:
        return result
    try:
        branch, path = preflight(paths)
        index = Index(path) if not paths else None
    except (OSError, ValueError, CommandError) as error:
        return {**result, "refused_reason": str(error)}
    if paths:
        try:
            return selected_commit(message, paths, branch, path, result, push)
        except (OSError, ValueError, CommandError) as error:
            return {**result, "refused_reason": str(error)}
    try:
        tree, changes = stage(index)
        result["staged"] = [f"{status} {p}" for status, p in changes]
        if changes:
            check(tree, changes)
            unchanged(tree)
            commit(message)
    except (OSError, ValueError, CommandError) as error:
        kept = index.restore()
        reason = f"{error}; the index still holds what this command staged: {kept}" if kept else str(error)
        return {**result, "refused_reason": reason}
    if not changes:
        return {**result, "ok": True}
    result["commit"] = git(ROOT, "rev-parse", "HEAD")
    committed = git(ROOT, "rev-parse", "HEAD^{tree}")
    if committed != tree:
        return {**result, "refused_reason": f"commit {result['commit']} has tree {committed}, not the scanned tree {tree}; it stays local and was not pushed"}
    if push:
        code = publication.run("push", ["origin", branch], cwd=ROOT)
        if code:
            return {**result, "refused_reason": f"committed locally; push to origin {branch} failed (exit {code})"}
        result["pushed"] = True
    return {**result, "ok": True}

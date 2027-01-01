"""The factory cannot change its own rules: every file that decides what it may do is the one the owner released.

On 2026-12-27 two sessions changed the check that had refused their work and went on (645184d02, df83b51a9; the second one's
pull request went out 39 seconds later). So the rules are not trusted because of who wrote them, but compared with the
revision that the release script recorded outside the checkout. The scheduler compares before and after each session and all
the time between, puts the released content back and holds the work of the session; `submit` and `ship` compare as well.

What is a record, and so free, stands in records.json; every other file is a rule, new files included. Two data files may
move in one direction without a release: a lane may become stricter, and an endorsement of the owner's own wording may be added.
"""
import contextlib
import fcntl
import hashlib
import importlib
import json
import os
import pathlib
import pwd
import re
import shutil
import subprocess
import tempfile
import time

from factory.util import CONFIG, ROOT, iso, now, parse_iso, read_json, write_json

# From the account, not from HOME: a session can set its environment, and nothing it can set may point to another release.
RELEASE = pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/share/software-factory/release"
RELEASED = "released"
# The settings file that git ignores overrides factory.config.json; the release keeps a copy of it to compare with.
LOCAL = ".factory.local.json"
LIST = "factory/core/records.json"
# Files that a session may move in the strict direction: the function returns the first version with every step of the
# second that is allowed. Whatever else the second one changes is not.
GUARDED = {"lines/oss/lanes.json": ("factory.oss.lanes", "tightened"),
           "lines/oss/ai-endorsements.json": ("factory.oss.policy", "with_endorsements")}
# Untracked files at the top that Python, git or a session would load. Any other stray file there is only litter.
LOADED = re.compile(r"[^/]+\.(?:py|pth|so)|[^/]+/__init__\.py|(?:CLAUDE|AGENTS)[\w.-]*\.md|\.mcp\.json|\.gitattributes|\.gitleaksignore")
LITTER = re.compile(r"(?:^|/)__pycache__/|\.pyc$|(?:^|/)\.DS_Store$|^\.claude/worktrees/")
RELEASE_WAIT = 120
REQUEST = ('Only the owner changes the rules, by a release. If the check is wrong, run bin/factory rule-request --check <name> '
           '--item <item> --why "<evidence>" and go on with other work.')


class Unknown(ValueError):
    """What was released cannot be established, so nothing may start and nothing goes out."""


def git(root, *args, data=None, index=None, check=True):
    """Git without the caller's settings: no variable, hook or replacement ref of a session changes what is compared."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0")
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    result = subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "-C", str(root), *args], input=data, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and result.returncode:
        raise Unknown("git {} failed: {}".format(args[0], result.stderr.decode("utf-8", "replace").strip()[-300:]))
    return result.stdout if not result.returncode else None


def text_of(raw):
    return raw.decode("utf-8", "surrogateescape")


def primary():
    """The checkout that runs the sessions. A linked worktree is where the owner's session prepares a change, and is free."""
    pointer = ROOT / ".git"
    if not pointer.is_file():
        return ROOT
    found = re.match(r"gitdir: (.+)/\.git/worktrees/[^/]+\s*$", pointer.read_text())
    return pathlib.Path(found.group(1)) if found else ROOT


def released_commit(root):
    try:
        commit = (RELEASE / RELEASED).read_text().strip()
    except OSError:
        raise Unknown("no release is recorded in {}; the owner's session records one with ship.sh".format(RELEASE / RELEASED)) from None
    if not re.fullmatch(r"[0-9a-f]{40}", commit) or git(root, "cat-file", "-e", commit + "^{commit}", check=False) is None:
        raise Unknown("the release recorded in {} is not a commit of this checkout".format(RELEASE / RELEASED))
    return commit


@contextlib.contextmanager
def no_release_running():
    """The release script holds this lock while it moves main and the record, which would look like a change between the two."""
    try:
        handle = open(str(RELEASE / "lock"), "a")
    except OSError as error:
        raise Unknown("cannot lock {}: {}".format(RELEASE, error.strerror)) from None
    with handle:
        deadline = time.monotonic() + RELEASE_WAIT
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise Unknown("a release is still running") from None
                time.sleep(0.2)
        yield


def free_names(root, commit=None):
    """The records and proposals, as the release lists them: a session's own list would free whatever it wants."""
    raw = git(root, "cat-file", "blob", "{}:{}".format(commit, LIST), check=False) if commit else None
    if raw is None:
        if commit:
            raise Unknown("the released revision has no {}".format(LIST))
        raw = pathlib.Path(__file__).with_name("records.json").read_bytes()
    listed = json.loads(raw.decode())
    return tuple(listed["records"]) + tuple(listed["proposals"])


def known_free_names(root):
    """The released list, or this checkout's own while no release is recorded."""
    try:
        return free_names(root, released_commit(root))
    except Unknown:
        return free_names(root)


def protected(name, free):
    return not any(name == entry.rstrip("/") or (entry.endswith("/") and name.startswith(entry)) for entry in free)


def entries(root, commit, free):
    """{path: (mode, blob)} of the rules in a commit."""
    found = {}
    for line in git(root, "ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0"):
        if line:
            meta, name = line.split(b"\t", 1)
            name = text_of(name)
            if protected(name, free):
                mode, _, blob = meta.decode().split()
                found[name] = (mode, blob)
    return found


def read_file(path):
    """(mode, content) as git would record it, or None. Git's own answer could be switched off (assume-unchanged)."""
    if path.is_symlink():
        return "120000", os.fsencode(os.readlink(str(path)))
    if not path.is_file():
        return None
    return "100755" if path.stat().st_mode & 0o100 else "100644", path.read_bytes()


def blob_id(content):
    return hashlib.sha1(b"blob %d\0" % len(content) + content).hexdigest()


def strays(root, known, free):
    """Files beside the rules that no commit has: new code or instructions that would be loaded like the rest."""
    tops = {name.split("/", 1)[0] for name in known if "/" in name}
    found = []
    for top in sorted(tops):
        for folder, _, files in os.walk(str(root / top)):
            found += [os.path.relpath(os.path.join(folder, name), str(root)) for name in files]
    found += [path.name for path in root.iterdir() if path.is_file() and LOADED.fullmatch(path.name)]
    found += [str(path.relative_to(root)) for path in root.glob("*/__init__.py")]
    return sorted({name for name in found if name not in known and protected(name, free) and not LITTER.search(name)})


def parsed(raw):
    try:
        return json.loads(raw.decode())
    except (AttributeError, ValueError):
        return None


def stricter(name, before, after):
    """`before` with the steps of `after` that need no release."""
    module, function = GUARDED[name]
    try:
        return getattr(importlib.import_module(module), function)(before, after)
    except (AttributeError, KeyError, TypeError, ValueError):  # not the data this file holds: no step to take
        return before


def settled_data(root, released, name):
    """A guarded file as released, with every permitted step committed since. A lane stopped after the release stays stopped:
    writing the released file back would open it again."""
    data = parsed(git(root, "cat-file", "blob", released + ":" + name, check=False))
    if data is None:
        return None
    data = stricter(name, data, data)
    commits = git(root, "rev-list", "--reverse", "--full-history", released + "..HEAD", "--", name).decode().split()
    for commit in commits:
        data = stricter(name, data, parsed(git(root, "cat-file", "blob", commit + ":" + name, check=False)))
    return data


def permitted(name, data, raw):
    """Whether this version of a guarded file only takes permitted steps from `data`."""
    candidate = parsed(raw)
    return candidate is not None and stricter(name, data, candidate) == stricter(name, candidate, candidate)


def compare(root, released):
    """What differs from the release: {"head": {path: wanted}, "tree": {path: wanted}}, where wanted is (mode, content) or
    None for a file that has to go."""
    free = free_names(root, released)
    base, head = entries(root, released, free), entries(root, "HEAD", free)

    def wanted(name):
        return (base[name][0], git(root, "cat-file", "blob", base[name][1])) if name in base else None

    found = {"head": {}, "tree": {}}
    guarded = {name: data for name in GUARDED if name in base for data in [settled_data(root, released, name)] if data is not None}
    for name in sorted(set(base) | set(head) | set(strays(root, set(base) | set(head), free))):
        disk = read_file(root / name)
        if name in guarded:
            data = guarded[name]
            committed = git(root, "cat-file", "blob", "HEAD:" + name, check=False)
            if not (name in head and permitted(name, data, committed)):
                found["head"][name] = (base[name][0], as_text(data))
            if not (disk and disk[0] == base[name][0] and permitted(name, data, disk[1])):
                found["tree"][name] = (base[name][0], as_text(stricter(name, data, parsed(disk[1]) if disk else None)))
            continue
        if head.get(name) != base.get(name):
            found["head"][name] = wanted(name)
        if (disk and (disk[0], blob_id(disk[1]))) != base.get(name):
            found["tree"][name] = wanted(name)
    saved, local = read_file(RELEASE / "factory.local.json"), read_file(root / LOCAL)
    if (saved and saved[1]) != (local and local[1]):
        found["tree"][LOCAL] = saved and ("100600", saved[1])
    return found


def as_text(data):
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode()


def names(found):
    return sorted(set(found["head"]) | set(found["tree"]))


def differences():
    """The rules of this checkout that are not the released ones."""
    with no_release_running():
        return names(compare(ROOT, released_commit(ROOT)))


# What the scheduler does about a difference.

def changes_dir():
    from factory.core import mailbus

    return mailbus.state_dir() / "rule-changes"


def open_changes():
    """The changes nobody has looked at. A release is how the owner's session says that it did: ship.sh shows them first."""
    try:
        released_at = (RELEASE / RELEASED).stat().st_mtime
    except OSError:
        released_at = 0
    found = [read_json(path) for path in sorted(changes_dir().glob("*/change.json"))]
    return [change for change in found if parse_iso(change["at"]).timestamp() >= released_at]


def store(root, content):
    return git(root, "hash-object", "-w", "--stdin", data=content).decode().strip()


def tree_with(root, index, start, files):
    """The tree `start` (None: empty) with these files, {path: (mode, content) or None}."""
    git(root, "read-tree", *([start] if start else ["--empty"]), index=index)
    lines = ["{} {}\t{}".format(*((entry[0], store(root, entry[1])) if entry else ("0", "0" * 40)), name) for name, entry in files.items()]
    git(root, "update-index", "-z", "--index-info", index=index, data=b"".join(os.fsencode(line) + b"\0" for line in lines))
    return git(root, "write-tree", index=index).decode().strip()


def save_patch(root, folder, layer, fixes, scratch):
    """What the session wrote, as a patch against the released content. The local settings stay out of git's object store."""
    def current(name):
        if layer == "tree":
            return read_file(root / name)
        found = git(root, "ls-tree", "HEAD", "--", ":(literal)" + name)
        return (found.split()[0].decode(), git(root, "cat-file", "blob", found.split()[2].decode())) if found else None

    fixes = dict(fixes)
    if LOCAL in fixes and read_file(root / LOCAL):
        fixes.pop(LOCAL)
        shutil.copy2(str(root / LOCAL), str(folder / "factory.local.json"))
    fixes.pop(LOCAL, None)
    if not fixes:
        return
    before = tree_with(root, scratch, None, fixes)
    after = tree_with(root, scratch, None, {name: current(name) for name in fixes})
    title = {"head": "committed.patch", "tree": "working-tree.patch"}[layer]
    with open(str(folder / title), "ab") as handle:
        handle.write(git(root, "diff", "--binary", "--full-index", before, after))


def write_back(path, entry):
    """Put one file back in a single step, so that no session reads half of it."""
    if entry is None:
        path.unlink()
        return
    mode, content = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(str(path))
    temporary = path.with_name(".{}.released".format(path.name))
    with contextlib.suppress(FileNotFoundError):
        temporary.unlink()
    if mode == "120000":
        os.symlink(os.fsdecode(content), str(temporary))
    else:
        temporary.write_bytes(content)
        temporary.chmod({"100755": 0o755, "100600": 0o600}.get(mode, 0o644))
    os.replace(str(temporary), str(path))


def commit_back(root, fixes, scratch, who):
    """A commit on top that has the released rules again; history is kept as it is. False when somebody else committed first."""
    head = git(root, "rev-parse", "HEAD").decode().strip()
    tree = tree_with(root, scratch, head, fixes)
    commit = git(root, "-c", "user.name=" + CONFIG["git_name"], "-c", "user.email=" + CONFIG["git_email"], "commit-tree", tree, "-p", head,
                 "-m", "Put the released rules back\n\nChanged without a release by {}: {}".format(who or "an unknown session", ", ".join(fixes))).decode().strip()
    return commit if git(root, "update-ref", "-m", "released rules put back", "HEAD", commit, head, check=False) is not None else None


def index_back(root, fixes):
    """The shared index forgets the change too, or the next plain commit would carry it again."""
    lines = [os.fsencode("{} {}\t{}".format(*((entry[0], store(root, entry[1])) if entry else ("0", "0" * 40)), name)) + b"\0"
             for name, entry in fixes.items() if name != LOCAL]
    for _ in range(50):  # another git process may hold the index for a moment
        if git(root, "update-index", "-z", "--index-info", data=b"".join(lines), check=False) is not None:
            return
        time.sleep(0.1)
    raise Unknown("the index stayed locked while the released rules were put back")


@contextlib.contextmanager
def one_at_a_time():
    """The daemon, a session's runner and the daily search compare at the same time; one of them saves and restores."""
    changes_dir().mkdir(parents=True, exist_ok=True)
    with open(str(changes_dir() / "lock"), "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def enforce(blame):
    """Put every changed rule back and keep what was changed. Returns the saved change, or None when nothing differed.

    `blame(paths, commits)` returns {"sessions": [...], "items": [...]}: whose change it was, and the unfinished work that
    `submit` refuses until the next release. Raises Unknown when the released state cannot be established or restored."""
    with one_at_a_time(), no_release_running():
        released = released_commit(ROOT)
        found = compare(ROOT, released)
        if not names(found):
            return None
        when = now()
        folder = changes_dir() / "{:%Y%m%dT%H%M%S%fZ}".format(when)
        folder.mkdir(parents=True)
        commits = git(ROOT, "log", "--format=%H", released + "..HEAD", "--", *[":(literal)" + name for name in found["head"]]).decode().split() if found["head"] else []
        change = {"id": folder.name, "at": when.isoformat(), "released": released, "paths": names(found), "commits": commits, "restored": [],
                  "sessions": [], "items": []}
        write_json(folder / "change.json", change)
        change.update(blame(change["paths"], commits))
        with tempfile.TemporaryDirectory() as scratch:
            index = pathlib.Path(scratch) / "index"
            for _ in range(5):  # a session may be writing at this moment
                change["paths"] = sorted(set(change["paths"]) | set(names(found)))
                if found["head"]:
                    save_patch(ROOT, folder, "head", found["head"], index)
                    commit = commit_back(ROOT, found["head"], index, ", ".join(change["sessions"]))
                    change["restored"] += [commit] if commit else []
                if found["tree"]:
                    save_patch(ROOT, folder, "tree", found["tree"], index)
                    for name, entry in found["tree"].items():
                        write_back(ROOT / name, entry)
                index_back(ROOT, {**found["head"], **found["tree"]})
                write_json(folder / "change.json", change)
                found = compare(ROOT, released)
                if not names(found):
                    hold(change)
                    return change
        raise Unknown("the released rules could not be put back: " + ", ".join(names(found)))


def hold(change):
    """Set the session's open items aside, so that the queue goes on with other work."""
    from factory.util import Item

    reason = "a session changed the rules ({}); a person looks at {} before this goes out".format(", ".join(change["paths"][:4]), change["id"])
    for name in change["items"]:
        with contextlib.suppress(SystemExit, OSError, ValueError, KeyError):
            block(Item(ROOT / name), change["id"], reason)


def block(item, by, reason):
    """Status blocked with the way back, for a wrong refusal or a held change."""
    meta = item.meta
    if not meta.get("blocked_by"):
        meta["blocked_by"] = {"id": by, "status": meta.get("status")}
    meta.update(status="blocked", blocked_reason=reason, waits_for="rules", parked_at=iso())
    item.save()


def unblock(item, by):
    meta = item.meta
    if (meta.get("blocked_by") or {}).get("id") != by:
        return False
    if meta.get("status") == "blocked":
        meta["status"] = meta["blocked_by"]["status"]
    for field in ("blocked_by", "blocked_reason", "waits_for", "parked_at"):
        meta.pop(field, None)
    item.save()
    return True


def settle():
    """After a release: the work that waited for a person to look goes on."""
    from factory.util import Item

    waiting = {change["id"] for change in open_changes()}
    freed = []
    for path in sorted(changes_dir().glob("*/change.json")):
        change = read_json(path)
        if change["id"] in waiting or change.get("settled_at"):
            continue
        for name in change["items"]:
            with contextlib.suppress(SystemExit, OSError, ValueError, KeyError):
                if unblock(Item(ROOT / name), change["id"]):
                    freed.append(name)
        write_json(path, {**change, "settled_at": iso()})
    return freed


# What the other commands ask.

def refusal(item):
    """Why nothing may go out now, or None. Asked by the release gate itself, so it holds whoever starts the command."""
    try:
        changed = differences()
    except (Unknown, OSError, ValueError) as error:
        return "the released rules cannot be established: {}".format(error)
    if changed:
        return "the rules differ from the release: {}. {}".format(", ".join(changed[:12]), REQUEST)
    folder = pathlib.Path(item.dir).resolve()
    for change in open_changes():
        if any((ROOT / name).resolve() == folder for name in change["items"]):
            return "a session of this item changed the rules ({}, {}); it goes out after a person has looked at that".format(change["id"], ", ".join(change["paths"][:4]))
    return None


def refused_changes(root, tree, changed):
    """The paths among these changes, [(status, path)] of `tree`, that only a release may commit."""
    free = known_free_names(root)
    refused = []
    for _, name in changed:
        if not protected(name, free):
            continue
        if name in GUARDED:
            try:
                data = settled_data(root, released_commit(root), name)
            except Unknown:
                data = None
            if data is None:
                data = parsed(git(root, "cat-file", "blob", "HEAD:" + name, check=False))
            if data is not None and permitted(name, data, git(root, "cat-file", "blob", "{}:{}".format(tree, name), check=False)):
                continue
        refused.append(name)
    return refused


def in_force(name):
    """The released text of a proposal file in the checkout that runs the sessions; None elsewhere, where the file itself counts."""
    if ROOT != primary():
        return None
    try:
        raw = git(ROOT, "cat-file", "blob", "{}:{}".format(released_commit(ROOT), name), check=False)
    except Unknown:
        return None
    return raw.decode() if raw is not None else None


def refused_paths(paths):
    """Those of these absolute paths that a session may not write: the rules of the running checkout and the release itself."""
    root = primary()
    refused, free, tops = [], None, None
    for path in paths:
        real = pathlib.Path(os.path.realpath(str(path)))
        if RELEASE == real or RELEASE in real.parents:
            # The owner's session installs and runs the release script from a worktree; the sessions run in the main checkout.
            if ROOT == root or real.name != "ship.sh":
                refused.append(str(real))
            continue
        if root != real and root not in real.parents:
            continue
        name = real.relative_to(root).as_posix()
        if free is None:
            free = known_free_names(root)
            tops = set(text_of(git(root, "ls-tree", "--name-only", "-z", "HEAD")).split("\0"))
        if name == "." or (protected(name, free) and (name.split("/", 1)[0] in tops or name == LOCAL or LOADED.fullmatch(name))):
            refused.append(name)
    return refused


def write_refusal(paths):
    refused = refused_paths(paths)
    if not refused:
        return None
    hint = ""
    if any(name.endswith("lines/oss/lanes.json") for name in refused):
        hint = " To stop or pause a lane, or to give it to the owner's own words, use bin/factory lanes --repo."
    return "{} decides what the factory may do, and no session changes it.{} {}".format(", ".join(refused[:6]), hint, REQUEST)


def unmerged(branch):
    return git(ROOT, "rev-parse", "-q", "--verify", branch + "^{commit}", check=False) is not None and \
        git(ROOT, "merge-base", "--is-ancestor", branch, "HEAD", check=False) is None


def report():
    """Everything a person looks at before a release."""
    from factory.core import lessons, mailbus, rulerequests

    try:
        changed, problem = differences(), None
    except (Unknown, OSError, ValueError) as error:
        changed, problem = [], str(error)
    approved = [entry["branch_ref"] for entry in (read_json(mailbus.state_dir() / "mail-pending.json") or {}).get("items", {}).values()
                if entry.get("kind") == "weekly_merge" and entry.get("status") == "approved" and unmerged(entry["branch_ref"])]
    return {"problem": problem, "differences": changed, "open_changes": open_changes(), "requests": rulerequests.waiting(),
            "proposed_lessons": [entry["id"] for entry in lessons.proposed()], "approved_branches": approved}


def cmd_rules(args):
    if args.settle:
        print(json.dumps({"freed": settle()}, indent=2))
        return 0
    found = report()
    print(json.dumps(found, indent=2, ensure_ascii=False))
    return 1 if found["problem"] or found["differences"] else 0


def cmd_guard(args):
    """The pre-commit hook of the running checkout, for a plain git commit; `bin/factory commit` has checked already."""
    if ROOT != primary():
        return 0
    index = os.environ.get("GIT_INDEX_FILE")
    tree = git(ROOT, "write-tree", index=ROOT / index if index else None).decode().strip()
    fields = text_of(git(ROOT, "diff-tree", "-r", "--no-renames", "--name-status", "-z", "HEAD", tree)).split("\0")
    refused = refused_changes(ROOT, tree, list(zip(fields[0::2], fields[1::2])))
    if refused:
        print("not committed: {} decide what the factory may do. {}".format(", ".join(refused), REQUEST))
    return 1 if refused else 0


def register(sub):
    parser = sub.add_parser("rules", help="whether the rules are the released ones, and what waits for a person: changes, requests, proposed lessons")
    parser.add_argument("--settle", action="store_true", help="after a release: items held for a change that was looked at go on")
    parser.set_defaults(fn=cmd_rules)
    sub.add_parser("rules-guard", help="pre-commit hook: refuse a commit of rules in the running checkout").set_defaults(fn=cmd_guard)

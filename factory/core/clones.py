"""Release idle checkouts without losing local work, and restore them on demand (2026-12-22).

A checkout is disposable between tasks: uncommitted files, stashes, detached commits and unpushed branches go into a
verified bundle under archive/, and clone ensure brings the item branch and its leftovers back. Recovery bundles are
deliberately thin and require origin's history at restore time.
"""
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shutil
import stat
import tempfile

from factory.core import clean, leases, ledger, shiftlock
from factory.util import CONFIG, ROOT, CommandError, Item, clone_dir, git, iso, now, parse_iso, path_from_config, read_json, run, write_json

IDLE_MINUTES = 30
REAP_RETRY = dt.timedelta(hours=6)
REAP_BATCH = 8      # checkouts one background pass tries; the scheduler starts one every ten minutes
MAX_LEFTOVER_BYTES = 20 * 1024 ** 2
SCRATCH = (pathlib.Path("/tmp"), pathlib.Path("/var/tmp"), pathlib.Path("/dev/shm"))
MEASUREMENTS = "clone-measurements.json"
# New bundles carry a short hash of the checkout path so that two checkouts with the same directory name never share a
# bundle or a compaction group; the older name-timestamp form is still read (2026-12-22).
BUNDLE_NAME = re.compile(r"^(?P<name>.+?)(?:~(?P<key>[0-9a-f]{8}))?-(?P<stamp>\d{8}T\d{6}Z)\.bundle$")
IN_PROGRESS = {"MERGE_HEAD": "merge", "CHERRY_PICK_HEAD": "cherry-pick", "REVERT_HEAD": "revert", "BISECT_LOG": "bisect",
               "rebase-merge": "rebase", "rebase-apply": "rebase", "sequencer": "sequencer"}


def released(item):
    record = read_json(item.meta_path).get("released")
    return record if isinstance(record, dict) else None


def _items():
    statuses = {pathlib.Path(row["item"]).resolve(): row["status"] for row in ledger.load() if row.get("item")}
    runs = path_from_config("runs_dir")
    uses = {}
    for meta in sorted({*runs.glob("*/*/item.json"), *runs.glob("*/*/*/item.json")}):
        item = Item(meta.parent)
        uses.setdefault(item.clone.resolve(), []).append((item, statuses.get(item.dir, item.meta.get("status"))))
    return uses


def _data_dir():
    return path_from_config("repos_dir").parent.resolve()


def _heads(checkout):
    lines = git(checkout, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/").splitlines()
    return {ref.removeprefix("refs/heads/"): sha for ref, sha in (line.split(" ", 1) for line in lines)}


def _local_refs(checkout):
    refs = {}
    for line in git(checkout, "for-each-ref", "--format=%(refname) %(objectname)").splitlines():
        ref, sha = line.split(" ", 1)
        if ref != "refs/stash" and not ref.startswith(("refs/remotes/", "refs/factory/leftover/")):
            refs[ref] = sha
    return refs


def _git_stdin(checkout, *args, lines):
    """Run git with revisions on standard input: a clone can hold tens of thousands of tags, more than an argument list takes."""
    return run(["git", "-C", str(checkout), *args], input="".join(f"{line}\n" for line in lines)).stdout.strip()


def _bundle_refs(checkout, refs):
    if not refs:
        return {}
    names = list(refs)
    rows = _git_stdin(checkout, "cat-file", "--batch-check=%(objectname) %(objecttype)",
                      lines=[f"{ref}^{{commit}}" for ref in names]).splitlines()
    if len(rows) != len(names):
        raise CommandError("cannot resolve the local refs to commits; repair the checkout before releasing")
    tips = {}
    for ref, row in zip(names, rows):
        tip, _, kind = row.partition(" ")
        if kind != "commit":
            raise CommandError(f"local ref {ref} does not point to a commit; back it up and remove it before releasing")
        tips[ref] = tip
    unique = set(_git_stdin(checkout, "rev-list", "--stdin", "--not", "--remotes=origin",
                            lines=sorted(set(tips.values()))).splitlines())
    return {ref: refs[ref] for ref, tip in tips.items() if tip in unique}


def _dirty(checkout):
    return run(["git", "--no-optional-locks", "-C", str(checkout), "status", "--porcelain",
                "--untracked-files=all", "--ignore-submodules=none"]).stdout.strip()


def _submodule_reasons(checkout, prefix=pathlib.Path(), fetch=False):
    """Why a submodule blocks a release; with fetch, its remotes are refreshed first so stale refs prove nothing."""
    reasons = []
    entries = git(checkout, "ls-files", "--stage", "-z").split("\0")
    paths = set()
    for entry in entries:
        if entry.startswith("160000 "):
            paths.add(entry.split("\t", 1)[1])
    for path in sorted(paths):
        child = checkout / path
        if not (child / ".git").exists():
            continue
        name = prefix / path
        try:
            if fetch:
                git(child, "fetch", "--all", "--prune")
            if _dirty(child):
                reasons.append(f"submodule {name} has uncommitted or untracked files; commit or move them before releasing")
            if clean.stashes(child):
                reasons.append(f"submodule {name} has stash entries; apply and commit them or move them before releasing")
            if _git_stdin(child, "rev-list", "--max-count=1", "--stdin", "--not", "--remotes",
                          lines=["HEAD", *_local_refs(child)]):
                reasons.append(f"submodule {name} has commits no remote ref reaches; push or back them up before releasing")
            reasons.extend(_submodule_reasons(child, name, fetch))
        except CommandError as error:
            raise CommandError(f"cannot verify submodule {name}: {error}; repair or back it up before releasing") from None
    return reasons


def _remotes(checkout):
    remotes = {}
    for name in git(checkout, "remote").splitlines():
        entry = {"url": git(checkout, "remote", "get-url", name)}
        pushurl = git(checkout, "config", "--get", f"remote.{name}.pushurl", check=False)
        if pushurl:
            entry["pushurl"] = pushurl
        remotes[name] = entry
    if "origin" not in remotes:
        raise CommandError("no origin remote; add a fetchable origin before releasing")
    return remotes


# --- leftovers: what a checkout would lose beyond its branch refs ------------------------------------------------

def _z(text):
    return [part for part in text.split("\0") if part]


def _changes(checkout):
    """(changed paths, paths the working tree must stage) without refreshing or touching the index (2026-12-22)."""
    raw = run(["git", "--no-optional-locks", "-C", str(checkout), "status", "--porcelain=v1", "-z", "--untracked-files=all",
               "--ignore-submodules=none", "--no-renames"]).stdout
    paths, worktree = set(), set()
    cache_roots = None
    for entry in _z(raw):
        code, path = entry[:2], entry[3:]
        if code == "??":
            parts = pathlib.PurePosixPath(path).parts
            if len(parts) > 1 and parts[0] in clean.KNOWN_CACHES:
                if cache_roots is None:
                    cache_roots = {line.split("/", 1)[0] for line in git(checkout, "ls-files").splitlines()}
                if parts[0] not in cache_roots:
                    continue
            paths.add(path)
            worktree.add(path)
        elif code != "!!":
            paths.add(path)
            if code[1] != " ":
                worktree.add(path)
    return sorted(paths), sorted(worktree)


def _staged(checkout):
    return run(["git", "--no-optional-locks", "-C", str(checkout), "diff", "--cached", "--quiet", "HEAD", "--"],
               check=False).returncode == 1


def _operation_blockers(checkout):
    gitdir = _git_dir(checkout)
    return [f"{name} in progress ({marker}); finish or abort it before releasing"
            for marker, name in IN_PROGRESS.items() if (gitdir / marker).exists()]


def _nested_repo_blockers(checkout, paths):
    reasons = []
    for path in paths:
        candidate = checkout / path.rstrip("/")
        if candidate.is_dir() and (candidate / ".git").exists():
            reasons.append(f"untracked git repository {path.rstrip('/')} holds commits no bundle can carry; "
                           "back it up or move it before releasing")
    return reasons


def _staged_large_blockers(checkout):
    changed = set(_z(run(["git", "--no-optional-locks", "-C", str(checkout), "diff", "--cached", "--name-only", "-z",
                          "HEAD", "--"]).stdout))
    if not changed:
        return []
    blobs = {}
    for row in _z(git(checkout, "ls-files", "--stage", "-z")):
        meta, _, path = row.partition("\t")
        parts = meta.split()
        if len(parts) >= 3 and parts[2] == "0" and path in changed:
            blobs[parts[1]] = path
    if not blobs:
        return []
    rows = _git_stdin(checkout, "cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)",
                       lines=list(blobs)).splitlines()
    blockers = []
    for row in rows:
        sha, _, rest = row.partition(" ")
        kind, _, size = rest.partition(" ")
        if kind == "blob" and size.isdigit() and int(size) > MAX_LEFTOVER_BYTES:
            path = blobs.get(sha, sha)
            blockers.append(f"staged file {path} is {int(size) / 2**20:.1f} MB, over the 20 MB limit; "
                            "unstage or move it before releasing")
    return blockers


def _tree_sizes(repo, commit):
    sizes = {}
    for row in _z(run(["git", "-C", str(repo), "ls-tree", "-r", "-l", "-z", commit]).stdout):
        meta, _, path = row.partition("\t")
        parts = meta.split()
        if len(parts) >= 4 and parts[3].isdigit():
            sizes[path] = int(parts[3])
    return sizes


def _stash_large(repo, sha, index):
    parents = git(repo, "rev-list", "--parents", "-n", "1", sha).split()[1:]
    checks = []
    if parents:
        changed = set(_z(run(["git", "-C", str(repo), "diff-tree", "-r", "--no-commit-id", "--name-only", "-z", parents[0], sha]).stdout))
        sizes = _tree_sizes(repo, sha)
        checks += [(path, sizes[path]) for path in changed if path in sizes]
    if len(parents) >= 3:
        checks += list(_tree_sizes(repo, parents[2]).items())
    large = [(path, size) for path, size in checks if size > MAX_LEFTOVER_BYTES]
    if large:
        path, size = max(large, key=lambda pair: pair[1])
        return f"stash@{{{index}}}: {path} is {size / 2**20:.1f} MB, over the 20 MB limit; move it before releasing"
    return None


def _uncovered_head(checkout, head):
    return bool(_git_stdin(checkout, "rev-list", "--max-count=1", "--stdin", "--not", "--remotes=origin",
                           lines=[head, *(f"^{ref}" for ref in _local_refs(checkout))]))


def _leftover_blockers(checkout, paths=None):
    paths = _changes(checkout)[0] if paths is None else paths
    blockers = _operation_blockers(checkout) + _nested_repo_blockers(checkout, paths)
    for path in paths:
        try:
            info = os.lstat(checkout / path)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_size > MAX_LEFTOVER_BYTES:
            blockers.append(f"uncommitted or untracked file {path} is {info.st_size / 2**20:.1f} MB, over the 20 MB limit; "
                            "move it before releasing")
    if paths and _staged(checkout):
        blockers.extend(_staged_large_blockers(checkout))
    if not (checkout / ".git").is_file():
        for index, _line in enumerate(clean.stashes(checkout)):
            sha = git(checkout, "rev-parse", f"stash@{{{index}}}")
            large = _stash_large(checkout, sha, index)
            if large:
                blockers.append(large)
    return blockers


def _leftover_plan(checkout, stamp, label, dry_run=False, stashes=True):
    """What would be lost from this checkout beyond its refs, and whether saving it is safe."""
    paths, worktree_paths = _changes(checkout)
    blockers = _leftover_blockers(checkout, paths)
    head = git(checkout, "rev-parse", "--verify", "HEAD", check=False)
    branch = git(checkout, "symbolic-ref", "-q", "--short", "HEAD", check=False) or None
    staged = bool(head) and _staged(checkout)
    stash_entries = []
    if stashes:
        for index, _line in enumerate(clean.stashes(checkout)):
            sha = git(checkout, "rev-parse", f"stash@{{{index}}}")
            message = git(checkout, "log", "-1", "--format=%s", sha)
            stash_entries.append({"ref": f"refs/factory/leftover/{stamp}/{label}/stash/{index}", "sha": sha, "message": message})
    detached = None
    if head and branch is None and _uncovered_head(checkout, head):
        detached = {"ref": f"refs/factory/leftover/{stamp}/{label}/detached", "sha": head}
    worktree = {"ref": f"refs/factory/leftover/{stamp}/{label}/worktree", "parent": head, "branch": branch} if paths and head else None
    index = {"ref": f"refs/factory/leftover/{stamp}/{label}/index", "parent": head, "branch": branch} if staged else None
    plan = {"checkout": checkout, "label": label, "stamp": stamp, "paths": paths, "save": worktree_paths,
            "stashes": stash_entries, "detached": detached, "worktree": worktree, "index": index, "blockers": blockers,
            "has": bool(paths or stash_entries or detached or index), "created": {}}
    plan["fingerprint"] = None if dry_run else _fingerprint(checkout)
    return plan


def _fingerprint(checkout):
    paths, _worktree = _changes(checkout)
    parts = [_dirty(checkout), git(checkout, "rev-parse", "HEAD", check=False), "|".join(clean.stashes(checkout))]
    for path in paths:
        full = checkout / path
        try:
            if full.is_symlink():
                parts.append(f"L {path} {os.readlink(full)}")
            elif full.is_file():
                parts.append(f"F {path} {hashlib.sha256(full.read_bytes()).hexdigest()}")
            else:
                parts.append(f"D {path}")
        except OSError:
            parts.append(f"? {path}")
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


def _run_git_env(checkout, env, *args, input=None):
    return run(["git", "-C", str(checkout), *args], env=env, input=input)


def _commit_tree(checkout, tree, head, message):
    return git(checkout, "-c", f"user.name={CONFIG['git_name']}", "-c", f"user.email={CONFIG['git_email']}",
               "commit-tree", tree, "-p", head, "-m", message)


def _snapshot_commits(checkout, paths, label, stamp):
    """Commits of the staged index and of the working tree, kept apart so staged-only content survives (2026-12-22)."""
    index = pathlib.Path(git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    fd, temporary = tempfile.mkstemp(prefix="factory-leftover-index-")
    os.close(fd)
    try:
        env = {**os.environ, "GIT_INDEX_FILE": temporary}
        if index.exists():
            shutil.copyfile(index, temporary)
        else:
            _run_git_env(checkout, env, "read-tree", "HEAD")
        head = git(checkout, "rev-parse", "HEAD")
        head_tree = git(checkout, "rev-parse", "HEAD^{tree}")
        index_tree = _run_git_env(checkout, env, "write-tree").stdout.strip()
        if paths:
            payload = "".join(f"{path}\0" for path in paths)
            _run_git_env(checkout, env, "--literal-pathspecs", "add", "-A", "--pathspec-from-file=-",
                         "--pathspec-file-nul", input=payload)
        worktree_tree = _run_git_env(checkout, env, "write-tree").stdout.strip()
        index_commit = _commit_tree(checkout, index_tree, head, f"factory leftover index {stamp} {label}") if index_tree != head_tree else None
        worktree_commit = (_commit_tree(checkout, worktree_tree, head, f"factory leftover worktree {stamp} {label}")
                           if worktree_tree != head_tree else None)
        return worktree_commit, index_commit
    finally:
        pathlib.Path(temporary).unlink(missing_ok=True)


def _materialize_leftovers(plan):
    checkout = plan["checkout"]
    created = {}
    if plan["worktree"] or plan.get("index"):
        worktree_commit, index_commit = _snapshot_commits(checkout, plan["save"], plan["label"], plan["stamp"])
        for key, commit in (("worktree", worktree_commit), ("index", index_commit)):
            entry = plan.get(key)
            if not entry:
                continue
            if commit:
                git(checkout, "update-ref", entry["ref"], commit)
                entry["sha"] = commit
                created[entry["ref"]] = commit
            else:
                plan[key] = None
    for entry in plan["stashes"]:
        git(checkout, "update-ref", entry["ref"], entry["sha"])
        created[entry["ref"]] = entry["sha"]
    if plan["detached"]:
        git(checkout, "update-ref", plan["detached"]["ref"], plan["detached"]["sha"])
        created[plan["detached"]["ref"]] = plan["detached"]["sha"]
    plan["created"] = created
    return created


def _leftover_record(plans):
    refs = {ref: sha for plan in plans for ref, sha in plan.get("created", {}).items()}
    worktrees, indexes, stashes, detached = [], [], [], []
    for plan in plans:
        if plan.get("worktree") and plan["worktree"].get("sha"):
            worktrees.append({key: plan["worktree"][key] for key in ("ref", "parent", "branch", "sha") if plan["worktree"].get(key)})
        if plan.get("index") and plan["index"].get("sha"):
            indexes.append({key: plan["index"][key] for key in ("ref", "parent", "branch", "sha") if plan["index"].get(key)})
        stashes.extend(dict(entry) for entry in plan.get("stashes") or [])
        if plan.get("detached"):
            detached.append(dict(plan["detached"]))
    if not (refs or worktrees or indexes or stashes or detached):
        return None
    record = {"refs": refs}
    if worktrees:
        record["worktrees"] = worktrees
    if indexes:
        record["indexes"] = indexes
    if stashes:
        record["stashes"] = stashes
    if detached:
        record["detached"] = detached
    return record


# --- locks and idle state ----------------------------------------------------------------------------------------

def _lock_dir():
    folder = leases.directory() / "clones"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


@contextlib.contextmanager
def _flock(path, blocking=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _release_lock(blocking=True):
    return _flock(_lock_dir() / "release.lock", blocking)


def _checkout_lock(checkout, blocking=True):
    key = hashlib.sha256(str(checkout).encode()).hexdigest()[:16]
    return _flock(_lock_dir() / f"checkout-{key}.lock", blocking)


def _session_owners(at):
    owners = []
    for path in sorted(set([shiftlock.ROOT / shiftlock.STATE, *shiftlock.ROOT.glob(".shift-lock*.json")])):
        try:
            state = read_json(path)
            if state is None:
                continue
            if not (isinstance(state, dict) and isinstance(state.get("owner"), str) and state["owner"]
                    and parse_iso(state["expires_at"]).tzinfo):
                owners.append("*")
            elif parse_iso(state["expires_at"]) > at:
                owners.append(state["owner"])
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            owners.append("*")
    return owners


def _use_state(at):
    """Live leases and the newest recorded use of each repository or item from the lease log and events."""
    live = leases.status(at=at)["holders"]
    repo_use, item_use = {}, {}
    try:
        state = read_json(leases.directory() / "leases.json") or {}
    except (OSError, ValueError):
        state = {}
    for entry in (state.get("holders") or {}).values() if isinstance(state, dict) else []:
        try:
            stamp = min(parse_iso(entry.get("expires_at") or entry.get("acquired_at")).timestamp(), at.timestamp())
        except (AttributeError, TypeError, ValueError):
            continue
        if entry.get("repo"):
            repo_use[entry["repo"]] = max(repo_use.get(entry["repo"], 0), stamp)
        if entry.get("item"):
            item_use[str(pathlib.Path(entry["item"]).resolve())] = max(item_use.get(str(pathlib.Path(entry["item"]).resolve()), 0), stamp)
    try:
        lines = leases.events_path().read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("event") not in {"lease", "lease-release", "lease-expired", "stage-start"}:
            continue
        try:
            stamp = parse_iso(event["at"]).timestamp()
        except (KeyError, TypeError, ValueError):
            continue
        if event.get("repo"):
            repo_use[event["repo"]] = max(repo_use.get(event["repo"], 0), stamp)
        if event.get("item"):
            key = str(pathlib.Path(event["item"]).resolve())
            item_use[key] = max(item_use.get(key, 0), stamp)
    return {"holders": live, "repo_use": repo_use, "item_use": item_use, "sessions": _session_owners(at)}


def _git_dir(checkout):
    if (checkout / ".git").is_file():
        text = (checkout / ".git").read_text().strip()
        if text.startswith("gitdir:"):
            return pathlib.Path(text.split(":", 1)[1].strip()).resolve()
    return checkout / ".git"


def _checkout_names(checkout):
    names = {checkout.name.lower()}
    if (checkout / ".git").is_file():
        gitdir = _git_dir(checkout)
        if gitdir.parent.name == "worktrees":
            names.add(gitdir.parent.parent.parent.name.lower())
    return names


def own_dir(repo, slug, item_dir):
    """The checkout of one item. Its folder's name stays short: tests put sockets below it, whose paths may have 108 characters."""
    shared = clone_dir(repo)
    short = re.sub(r"[^A-Za-z0-9._-]+", "-", slug)[:16]
    mark = hashlib.sha256(str(item_dir).encode()).hexdigest()[:6]  # slugs with the same beginning are no rarity
    return shared.with_name(f"{shared.name}{leases.OWN}{short}-{mark}")


def is_own(checkout):
    """Whether this checkout, or the one it is a worktree of, belongs to one item."""
    return any(leases.OWN in name for name in _checkout_names(checkout))


def checkout_repos(checkout, items):
    keys = {leases.repo_key(item.meta.get("repo")) for item in items if item.meta.get("repo")}
    keys |= {name.partition(leases.OWN)[0].replace("__", "/", 1) for name in _checkout_names(checkout) if "__" in name}
    return {key for key in keys if key}


def leased_by(checkout, items, holders):
    """Those of `holders` that may work in this checkout: a lease taken by hand and one that names no item, as a scout's, cover every
    checkout of the repository, others that of their item. The checkouts that belong to no single item count as one."""
    repos, here, own, found = checkout_repos(checkout, items), _checkout_names(checkout), is_own(checkout), []
    for name, entry in holders.items():
        if entry.get("repo") not in repos:
            continue
        place = leases.place(entry["repo"], entry.get("item"))
        both_shared = not own and leases.OWN not in place
        if leases.kind(name) == "other" or not entry.get("item") or place in here or both_shared:
            found.append(name)
    return found


def _session_matches(owner, repo_keys):
    for key in repo_keys:
        slug = re.sub(r"[^a-z0-9]+", "-", key.replace("/", "-")).strip("-")
        if slug and f"-{slug[:32]}" in owner.lower():
            return True
    return False


def _cheap_mtime(checkout):
    """Top-level and git metadata times: cheap enough for every checkout in a scheduler pass."""
    candidates = [checkout]
    try:
        candidates += [entry for entry in checkout.iterdir() if entry.name != ".git"]
    except OSError:
        pass
    gitdir = _git_dir(checkout)
    candidates += [gitdir / name for name in ("index", "HEAD", "ORIG_HEAD", "packed-refs", "refs", "logs")]
    latest = 0.0
    for path in candidates:
        try:
            latest = max(latest, path.stat().st_mtime)
        except OSError:
            pass
    return latest


def _stat_last_use(checkout):
    """Newest mtime anywhere in the worktree, skipping git metadata and disposable caches (2026-12-22)."""
    latest = _cheap_mtime(checkout)
    stack = [checkout]
    while stack:
        folder = stack.pop()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.name == ".git" or entry.name in clean.KNOWN_CACHES:
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if info.st_mtime > latest:
                        latest = info.st_mtime
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(pathlib.Path(entry.path))
                    except OSError:
                        pass
        except OSError:
            pass
    return latest


def last_use(checkout, state=None, at=None, items=None):
    """The newest sign of work in this checkout: file or git metadata times and lease events (2026-12-22)."""
    at = at or now()
    state = state or _use_state(at)
    checkout = pathlib.Path(checkout).resolve()
    latest = _stat_last_use(checkout)
    items = [item for item, _ in _items().get(checkout, [])] if items is None else items
    for key in () if is_own(checkout) else checkout_repos(checkout, items):
        latest = max(latest, state["repo_use"].get(key, 0.0))
    for item in items:
        latest = max(latest, state["item_use"].get(str(item.dir), 0.0))
    return dt.datetime.fromtimestamp(latest, dt.timezone.utc) if latest else None


def _use_blockers(checkout, items, state):
    reasons = []
    repo_keys = checkout_repos(checkout, items)
    item_dirs = {item.dir for item in items}
    here = leased_by(checkout, items, state["holders"])
    for holder, entry in state["holders"].items():
        if holder in here:
            reasons.append(f"leased by {holder} ({entry.get('role')})")
        elif entry.get("item") and pathlib.Path(entry["item"]).resolve() in item_dirs:
            reasons.append(f"leased by {holder} ({entry.get('role')})")
    for owner in state["sessions"]:
        if owner == "*" or _session_matches(owner, repo_keys):
            reasons.append("live session " + ("lease unreadable" if owner == "*" else owner))
    return reasons


def _idle_blockers(checkout, items, active, state, at, used=None):
    reasons = []
    user = CONFIG["github_user"]
    if checkout == clone_dir(f"{user}/{user}").resolve():
        reasons.append("profile checkout")
    if any(item.dir in active for item in items):
        reasons.append("has pending work")
    reasons.extend(_use_blockers(checkout, items, state))
    used = last_use(checkout, state, at, items) if used is None else used
    if used and at - used < dt.timedelta(minutes=IDLE_MINUTES):
        minutes = max(0, int((at - used).total_seconds() // 60))
        reasons.append(f"used {minutes} minutes ago")
    return reasons


def _ours(path):
    """Whether a worktree of one of our clones is ours to remove: in the data directory, the factory or a scratch place.

    Workers put the base of a comparison wherever it suited them: on 2026-12-22 such leftovers kept 23 of 80 checkouts."""
    path = pathlib.Path(path).resolve()
    return any(path.is_relative_to(place.resolve()) for place in (_data_dir(), clean.ROOT, *SCRATCH))


def _linked_worktrees(checkout):
    if not (checkout / ".git").is_dir():
        return []
    paths = []
    for line in git(checkout, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            paths.append(pathlib.Path(line[len("worktree "):]).resolve())
    return [path for path in paths if path != checkout]


def _plan_linked(checkout, uses, active, state, at):
    """(paths we may remove, blockers) for linked worktrees of a primary clone."""
    allowed, blockers = [], []
    for path in _linked_worktrees(checkout):
        if not path.exists():
            allowed.append(path)
            continue
        if not _ours(path):
            blockers.append(f"linked worktree {path} is outside the places the factory works in; move or remove it before releasing")
            continue
        items = [item for item, _ in uses.get(path, [])]
        reasons = _idle_blockers(path, items, active, state, at)
        if reasons:
            blockers.append(f"linked worktree {path} is not idle: {'; '.join(reasons)}")
            continue
        allowed.append(path)
    return allowed, blockers


# --- release -----------------------------------------------------------------------------------------------------

def _why(checkout, submodules=True, linked_ok=None):
    reasons = []
    try:
        if _restoring(checkout):
            reasons.append("incomplete clone restore; finish clone ensure for the recorded item or move the checkout aside "
                           "before releasing")
        _dirty(checkout)
        if submodules:
            reasons.extend(_submodule_reasons(checkout))
        if (checkout / ".git").is_dir():
            extra = _linked_worktrees(checkout)
            for path in extra:
                if linked_ok is not None and path in linked_ok:
                    continue
                reasons.append(f"linked worktree {path} depends on this clone; release or remove it first")
        reasons.extend(_leftover_blockers(checkout))
        _remotes(checkout)
    except CommandError as error:
        raise CommandError(f"cannot verify checkout: {error}; repair it before releasing") from None
    return reasons


def _archive_dir():
    if CONFIG.get("archive_dir"):
        archive = path_from_config("archive_dir")
    else:
        archive = path_from_config("repos_dir").parent / "archive"
    archive = archive.resolve()
    if any(archive.is_relative_to(path) for path in clean.checkouts()):
        raise CommandError("archive_dir is inside a managed checkout; move it outside before releasing")
    return archive


def _checkout_key(checkout):
    return hashlib.sha256(str(pathlib.Path(checkout).resolve()).encode()).hexdigest()[:8]


def _archive(checkout, stamp=None):
    stamp = stamp or now().strftime("%Y%m%dT%H%M%SZ")
    return _archive_dir() / f"{checkout.name}~{_checkout_key(checkout)}-{stamp}.bundle"


def _bundle(checkout, destination, refs):
    destination.parent.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        with destination.open("xb"):
            created = True
        _git_stdin(checkout, "bundle", "create", str(destination), "--stdin", "--not", "--remotes=origin", lines=refs)
        git(checkout, "bundle", "verify", str(destination))
        entries = git(checkout, "bundle", "list-heads", str(destination)).splitlines()
        saved = {ref: sha for sha, ref in (entry.split(" ", 1) for entry in entries)}
        for ref, tip in refs.items():
            if saved.get(ref) != tip:
                raise CommandError(f"bundle did not preserve the tip of {ref}; keep the checkout and retry")
        _verify_bundle(checkout, destination, saved)
    except BaseException:
        if created:
            destination.unlink(missing_ok=True)
        raise


def _bundle_header(bundle):
    """Refs and prerequisite commits from the bundle header; raises when the bundle cannot be read (2026-12-22)."""
    try:
        with open(bundle, "rb") as handle:
            head = b""
            while b"\n\n" not in head and len(head) < 4 * 1024 * 1024:
                chunk = handle.read(65536)
                if not chunk:
                    break
                head += chunk
    except OSError as error:
        raise CommandError(f"cannot read bundle {bundle}: {error}") from None
    if b"\n\n" not in head:
        raise CommandError(f"cannot read bundle {bundle}: header is incomplete")
    lines = head.split(b"\n\n", 1)[0].decode("utf-8", "replace").splitlines()
    if not lines or not lines[0].startswith("# v") or "git bundle" not in lines[0]:
        raise CommandError(f"cannot read bundle {bundle}: not a git bundle")
    entries, prereqs = {}, []
    for line in lines[1:]:
        if line.startswith("-"):
            sha = line[1:].split(" ", 1)[0]
            if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
                prereqs.append(sha)
        else:
            sha, _, ref = line.partition(" ")
            if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha) and ref:
                entries[ref] = sha
    if not entries:
        raise CommandError(f"cannot read bundle {bundle}: no refs in header")
    return entries, prereqs


def _bundle_entries(bundle):
    return _bundle_header(bundle)[0]


def _verify_bundle(checkout, bundle, saved):
    """Prove every saved ref can be fetched from the bundle into an empty repository before deleting anything."""
    objects = git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
    with tempfile.TemporaryDirectory(prefix="factory-bundle-check-") as folder:
        repo = pathlib.Path(folder) / "check.git"
        run(["git", "init", "--bare", "-q", str(repo)])
        env = {**os.environ, "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(pathlib.Path(objects) / "objects"), "LC_ALL": "C"}
        result = run(["git", "-C", str(repo), "fetch", "-q", str(bundle), "+refs/*:refs/verify/*"], env=env, check=False)
        if result.returncode:
            raise CommandError(f"bundle cannot be restored from an empty clone: {result.stderr.strip()}; keep the checkout and retry")
        for ref, sha in saved.items():
            verify_ref = f"refs/verify/{ref.removeprefix('refs/')}"
            got = run(["git", "-C", str(repo), "rev-parse", verify_ref], env=env, check=False).stdout.strip()
            if got != sha:
                raise CommandError(f"bundle did not restore {ref} to {sha}; keep the checkout and retry")


def _remove_checkout(checkout, stamp):
    is_worktree = (checkout / ".git").is_file()
    common = pathlib.Path(git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")) if is_worktree else None
    aside = checkout.with_name(f".{checkout.name}.deleting-{stamp}-{os.getpid()}")
    os.rename(checkout, aside)
    if common is not None:
        git(common, "worktree", "prune", check=False)
    shutil.rmtree(aside)


def _cleanup_refs(checkout, refs):
    for ref in refs:
        git(checkout, "update-ref", "-d", ref, check=False)


def _item_records(checkout, items, heads, remotes, saved_refs, bundle_path, leftovers, stamp, main_checkout=None):
    records = []
    at = iso()
    if main_checkout is None and (checkout / ".git").is_file():
        common = pathlib.Path(git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        main_checkout = str(common.parent.resolve())
    for item in items:
        branch = item.meta.get("branch")
        head = heads.get(branch)
        if head is None and released(item) is not None:
            continue
        base = None
        if head:
            base = git(checkout, "merge-base", item.base_ref, f"refs/heads/{branch}", check=False) or None
        record = {"at": at, "branch": branch, "head": head, "base": base,
                  "origin": remotes["origin"]["url"], "remotes": remotes}
        if bundle_path:
            record["bundle"] = str(bundle_path)
        if leftovers:
            record["leftovers"] = leftovers
        if main_checkout:
            record["main_checkout"] = main_checkout
        records.append((item, record))
    return records


def _items_linked_to(checkout, uses):
    """Worktree items released earlier whose leftover work now lives in this primary checkout."""
    target = str(checkout.resolve())
    found = []
    for path, pairs in uses.items():
        if path == checkout.resolve():
            continue
        for item, _ in pairs:
            record = released(item)
            if isinstance(record, dict) and record.get("main_checkout") == target:
                found.append(item)
    return found


def _release_locked(checkout, dry_run=False, active=None):
    checkout = pathlib.Path(checkout).expanduser().resolve()
    with contextlib.ExitStack() as locks:
        if not locks.enter_context(_checkout_lock(checkout, blocking=False)):
            return {"checkout": str(checkout), "status": "busy", "released": False,
                    "why": ["checkout is in use by another factory command; retry"], "bytes": 0, "bundle": None, "items": []}
        return _release_body(checkout, dry_run, locks, active)


def _release_body(checkout, dry_run, locks, active=None):
    report = {"checkout": str(checkout), "status": "protected", "released": False, "why": [], "bytes": 0, "bundle": None, "items": []}
    if dry_run:
        report.update(dry_run=True, would_release=False)
    created_refs, removed, bundle_path, wrote_records = {}, [], None, False
    written = []
    try:
        if checkout not in clean.checkouts():
            raise CommandError("not a managed checkout; select a checkout under repos_dir or workspace")
        archive = _archive_dir()
        uses = _items()
        items = [item for item, _ in uses.get(checkout, [])]
        report["items"] = [str(item.dir) for item in items]
        at = now()
        state = _use_state(at)
        allowed, blockers = _plan_linked(checkout, uses, active or set(), state, at)
        for path in allowed:
            if path.exists() and not locks.enter_context(_checkout_lock(path, blocking=False)):
                blockers.append(f"linked worktree {path} is in use by another factory command; retry")
        linked_ok = set(_linked_worktrees(checkout))
        report["why"] = blockers + _use_blockers(checkout, items, state) + _why(checkout, submodules=dry_run, linked_ok=linked_ok)
        if dry_run:
            for path in allowed:
                if path.exists():
                    report["why"].extend(_submodule_reasons(path))
        if report["why"]:
            if not dry_run:
                report["why"].extend(_submodule_reasons(checkout))
            return report
        if not dry_run:
            git(checkout, "fetch", "--all", "--prune")
            report["why"] = _submodule_reasons(checkout, fetch=True)
            for path in allowed:
                if path.exists():
                    report["why"].extend(_submodule_reasons(path, fetch=True))
            if report["why"]:
                return report
        stamp = at.strftime("%Y%m%dT%H%M%SZ")
        linked_stashes = not (checkout / ".git").is_file()
        main_plan = _leftover_plan(checkout, stamp, "main", dry_run=dry_run, stashes=linked_stashes)
        worktree_plans = []
        for path in allowed:
            if not path.exists():
                continue
            label = re.sub(r"[^A-Za-z0-9._-]+", "-", path.name)[:40] or "worktree"
            plan = _leftover_plan(path, stamp, f"worktree-{label}", dry_run=dry_run, stashes=False)
            plan["path"] = path
            worktree_plans.append(plan)
        blockers = main_plan["blockers"] + [reason for plan in worktree_plans for reason in plan["blockers"]]
        if blockers:
            report["why"] = blockers
            return report
        if dry_run:
            refs = _local_refs(checkout)
            saved_refs = _bundle_refs(checkout, refs)
            bundle = _archive(checkout, stamp) if saved_refs or main_plan["has"] or any(p["has"] for p in worktree_plans) else None
            report.update(status="would_release", would_release=True, why=["would fetch"], bundle=str(bundle) if bundle else None)
            return report
        main_created = _materialize_leftovers(main_plan)
        created_refs.update(main_created)
        for plan in worktree_plans:
            created_refs.update(_materialize_leftovers(plan))
        user_refs = _local_refs(checkout)
        refs = {**user_refs, **created_refs}
        remotes = _remotes(checkout)
        saved_refs = _bundle_refs(checkout, refs)
        if saved_refs:
            target = _archive(checkout, stamp)
            if target.exists():
                raise CommandError(f"bundle already exists at {target}; keep it and retry after the next second")
            _bundle(checkout, target, saved_refs)
            bundle_path = target
            report["bundle"] = str(bundle_path)

        def final_reasons():
            fresh = _use_state(now())
            reasons = _why(checkout, linked_ok=linked_ok) + _use_blockers(checkout, items, fresh)
            if main_plan["fingerprint"] != _fingerprint(checkout):
                reasons.append("checkout work changed during release; stop writers and retry")
            for plan in worktree_plans:
                if not plan["path"].exists():
                    continue
                if plan["fingerprint"] != _fingerprint(plan["path"]):
                    reasons.append(f"linked worktree {plan['path']} changed during release; stop writers and retry")
                worktree_items = [item for item, _ in uses.get(plan["path"], [])]
                reasons += [f"linked worktree {plan['path']}: {reason}" for reason in _use_blockers(plan["path"], worktree_items, fresh)]
            if _local_refs(checkout) != user_refs or _remotes(checkout) != remotes:
                reasons.append("local refs or remotes changed during release; stop writers and retry")
            return reasons

        def drop_bundle():
            nonlocal bundle_path
            if bundle_path is not None:
                bundle_path.unlink(missing_ok=True)
                bundle_path = None
                report["bundle"] = None

        report["why"] = final_reasons()
        if report["why"]:
            drop_bundle()
            _cleanup_refs(checkout, created_refs)
            return report
        freed = _measured_size(checkout)
        if bundle_path is not None:
            report["compacted"] = _compact_with(checkout, bundle_path, remotes)
            uses = _items()
            items = [item for item, _ in uses.get(checkout, [])]
        report["why"] = final_reasons()
        if report["why"]:
            # Older bundles may already have been replaced by this one; deleting it now would lose what they held.
            _cleanup_refs(checkout, created_refs)
            return report
        heads = _heads(checkout)
        all_plans = [main_plan, *worktree_plans]
        main_leftover = _leftover_record(all_plans)
        records = _item_records(checkout, items, heads, remotes, saved_refs, bundle_path, main_leftover, stamp)
        for plan in worktree_plans:
            worktree_items = [item for item, _ in uses.get(plan["path"], [])]
            leftover = _leftover_record([plan]) if items else main_leftover
            records += _item_records(checkout, worktree_items, heads, remotes, saved_refs, bundle_path, leftover, stamp)
        if main_leftover and bundle_path:
            for item in _items_linked_to(checkout, uses):
                existing = released(item) or {}
                if existing.get("bundle") or existing.get("leftovers"):
                    meta = read_json(item.meta_path)
                    if meta != item.meta:
                        raise CommandError(f"item changed during release; retry after work on {item.dir} stops")
                    record = {**existing, "linked": [*(existing.get("linked") or []),
                                                     {"bundle": str(bundle_path), "leftovers": main_leftover}]}
                    written.append((item, meta))
                    write_json(item.meta_path, {**meta, "released": record})
                    wrote_records = True
                else:
                    records += _item_records(checkout, [item], heads, remotes, saved_refs, bundle_path, main_leftover, stamp,
                                             main_checkout=str(checkout))
        for item, record in records:
            meta = read_json(item.meta_path)
            if meta != item.meta:
                raise CommandError(f"item changed during release; retry after work on {item.dir} stops")
            written.append((item, meta))
            write_json(item.meta_path, {**meta, "released": record})
            wrote_records = True
        report["why"] = final_reasons()
        if report["why"]:
            for item, meta in reversed(written):
                write_json(item.meta_path, meta)
            _cleanup_refs(checkout, created_refs)
            return report
        for plan in worktree_plans:
            if plan["path"].exists():
                _remove_checkout(plan["path"], stamp)
                removed.append(plan["path"])
        _remove_checkout(checkout, stamp)
        _forget_measurement(checkout)
        for plan in worktree_plans:
            _forget_measurement(plan["path"])
        report.update(status="released", released=True, bytes=freed)
    except (CommandError, OSError, ValueError) as error:
        if bundle_path is not None and bundle_path.exists() and not wrote_records:
            bundle_path.unlink(missing_ok=True)
            report["bundle"] = None
        if not removed:
            with contextlib.suppress(Exception):
                _cleanup_refs(checkout, created_refs)
        report["status"] = "error"
        report["why"].append(f"release stopped: {error}; keep the checkout and resolve this before retrying")
    return report


def release(checkout, dry_run=False):
    with _release_lock(blocking=not dry_run) as locked:
        if not locked:
            return {"checkout": str(pathlib.Path(checkout).expanduser().resolve()), "status": "busy", "released": False,
                    "why": ["another release is running"], "bytes": 0, "bundle": None, "items": []}
        return _release_locked(checkout, dry_run=dry_run)


# --- archive compaction ------------------------------------------------------------------------------------------

def _git_objects(checkout):
    return str(pathlib.Path(git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "objects")


def _reachable_from(repo, tip, bases, env=None):
    if tip in bases:
        return True
    lines = [tip, *(f"^{base}" for base in bases)]
    result = run(["git", "-C", str(repo), "rev-list", "--max-count=1", "--stdin"], env=env,
                 input="".join(f"{line}\n" for line in lines), check=False)
    return result.returncode == 0 and not result.stdout.strip()


def _bundle_ns(bundle):
    return hashlib.sha1(str(pathlib.Path(bundle).resolve()).encode()).hexdigest()[:12]


def _prereqs_covered(old_prereqs, new_prereqs, repo, env):
    """Whether every commit the new bundle expects from a remote was already expected by the old one."""
    if set(new_prereqs) <= set(old_prereqs):
        return True
    return all(_reachable_from(repo, sha, set(old_prereqs), env) for sha in new_prereqs)


def _covers(old_path, new_path, new_entries, remote_tips, objects=None, repo=None, env=None):
    """Whether new keeps every ref name and commit of old, without asking more of remote history than old did."""
    old_entries, old_prereqs = _bundle_header(old_path)
    _, new_prereqs = _bundle_header(new_path)
    missing_names = [ref for ref in old_entries if ref not in new_entries]
    if missing_names:
        return False, [f"{new_path.name} lacks refs: {', '.join(missing_names[:3])}"]
    with contextlib.ExitStack() as stack:
        if repo is None:
            env = {**os.environ, "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects, "LC_ALL": "C"}
            folder = stack.enter_context(tempfile.TemporaryDirectory(prefix="factory-compact-"))
            repo = pathlib.Path(folder) / "check.git"
            run(["git", "init", "--bare", "-q", str(repo)])
        if not _prereqs_covered(old_prereqs, new_prereqs, repo, env):
            return False, [f"{new_path.name} needs remote history the old bundle did not require; keep the old bundle"]
        old_tips = set(old_entries.values())
        new_tips = set(new_entries.values())
        if old_tips <= new_tips:
            return True, []
        for bundle in (old_path, new_path):
            fetched = run(["git", "-C", str(repo), "fetch", "-q", str(bundle),
                           f"+refs/*:refs/bundles/{_bundle_ns(bundle)}/*"], env=env, check=False)
            if fetched.returncode:
                return False, [f"cannot verify {bundle.name} without its prerequisite history: {fetched.stderr.strip()}"]
        missing = []
        for ref, tip in old_entries.items():
            if _reachable_from(repo, tip, new_tips, env):
                continue
            if remote_tips and _reachable_from(repo, tip, remote_tips, env):
                continue
            missing.append(f"{ref} {tip}")
        if missing:
            return False, [f"holds refs not in {new_path.name} or on the recorded remote: {', '.join(missing[:3])}"]
        return True, []


def _record_bundles(record):
    bundles = [record["bundle"]] if record.get("bundle") else []
    bundles += [entry["bundle"] for entry in record.get("linked") or [] if isinstance(entry, dict) and entry.get("bundle")]
    return bundles


def _bundle_owners(extra=None):
    """Bundle path -> checkouts whose items name it, so two checkouts with the same folder name never share a group."""
    owners = {}
    runs = path_from_config("runs_dir")
    for meta_path in sorted({*runs.glob("*/*/item.json"), *runs.glob("*/*/*/item.json")}):
        try:
            data = read_json(meta_path) or {}
            record = data.get("released")
            if not isinstance(record, dict):
                continue
            bundles = _record_bundles(record)
            if not bundles:
                continue
            checkout = Item(meta_path.parent).clone.expanduser().resolve()
        except (OSError, ValueError, KeyError, TypeError):
            continue
        for bundle in bundles:
            owners.setdefault(str(pathlib.Path(bundle).resolve()), set()).add(str(checkout))
    for path, checkout in (extra or {}).items():
        owners.setdefault(str(pathlib.Path(path).resolve()), set()).add(str(pathlib.Path(checkout).resolve()))
    return owners


def _bundle_identity(path, owners):
    match = BUNDLE_NAME.match(path.name)
    if match and match.group("key"):
        return ("key", match.group("name"), match.group("key"))
    name = match.group("name") if match else path.stem
    found = owners.get(str(path.resolve()), set())
    if len(found) == 1:
        return ("key", name, _checkout_key(next(iter(found))))
    if len(found) > 1:
        return None
    return ("name", name)


def _bundle_sort_key(path):
    match = BUNDLE_NAME.match(path.name)
    return (match.group("stamp") if match else "", path.name)


def _repoint_records(old_paths, new_path):
    """Point every item.json that names an old bundle at the new bundle; raises before any bundle is deleted."""
    old = {str(path) for path in old_paths}
    runs = path_from_config("runs_dir")
    changed = []
    for meta_path in sorted({*runs.glob("*/*/item.json"), *runs.glob("*/*/*/item.json")}):
        data = read_json(meta_path) or {}
        record = data.get("released")
        if not isinstance(record, dict):
            continue
        touched = False
        if record.get("bundle") in old:
            record["bundle"] = str(new_path)
            touched = True
        for entry in record.get("linked") or []:
            if isinstance(entry, dict) and entry.get("bundle") in old:
                entry["bundle"] = str(new_path)
                touched = True
        if touched:
            write_json(meta_path, data)
            changed.append(str(meta_path))
    return changed


def _remote_tips(checkout, remotes, urls=None):
    names = [name for name, entry in remotes.items() if urls is None or entry.get("url") in urls]
    refs = [f"refs/remotes/{name}/" for name in names]
    if not refs:
        return set()
    return set(git(checkout, "for-each-ref", "--format=%(objectname)", *refs).splitlines())


def _compact_with(checkout, new_bundle, remotes):
    archive = new_bundle.parent
    owners = _bundle_owners({new_bundle: checkout})
    mine = _bundle_identity(new_bundle, owners)
    older = [path for path in sorted(archive.glob("*.bundle"))
             if path.resolve() != new_bundle.resolve() and BUNDLE_NAME.match(path.name)
             and _bundle_identity(path, owners) == mine]
    if not older:
        return {"removed": [], "kept": []}
    # Remote refs can move while the bundle is built; fetch again so a force-push during the release keeps the old bundle.
    git(checkout, "fetch", "--all", "--prune")
    new_entries, _ = _bundle_header(new_bundle)
    objects = _git_objects(checkout)
    removed, kept = [], []
    for old in older:
        urls = _recorded_remotes([old]) or [entry.get("url") for entry in remotes.values()]
        try:
            ok, why = _covers(old, new_bundle, new_entries, _remote_tips(checkout, remotes, urls), objects)
        except CommandError as error:
            ok, why = False, [str(error)]
        if not ok:
            kept.append({"bundle": str(old), "why": why})
            continue
        try:
            _repoint_records([old], new_bundle)
        except (OSError, ValueError) as error:
            kept.append({"bundle": str(old), "why": [f"could not repoint item records: {error}"]})
            continue
        old.unlink()
        removed.append(str(old))
    return {"removed": removed, "kept": kept}


def _recorded_remotes(bundles):
    names = {str(path) for path in bundles}
    urls = []
    runs = path_from_config("runs_dir")
    for meta_path in sorted({*runs.glob("*/*/item.json"), *runs.glob("*/*/*/item.json")}):
        record = (read_json(meta_path) or {}).get("released")
        if not isinstance(record, dict) or not any(bundle in names for bundle in _record_bundles(record)):
            continue
        for remote in (record.get("remotes") or {}).values():
            url = remote.get("url") if isinstance(remote, dict) else None
            if url and url not in urls:
                urls.append(url)
        origin = record.get("origin")
        if origin and origin not in urls:
            urls.append(origin)
    return urls


def _compact_group(group, dry_run, repo, remotes):
    newest = group[-1]
    try:
        new_entries, _ = _bundle_header(newest)
    except CommandError as error:
        return [], [{"bundle": str(old), "why": [str(error)]} for old in group[:-1]], 0
    env = {**os.environ, "LC_ALL": "C"}
    remote_tips = set()
    for url in _recorded_remotes(group):
        if url not in remotes:
            index = len(remotes)
            fetched = run(["git", "-C", str(repo), "fetch", "-q", "--filter=blob:none", "--no-tags", url,
                           f"+refs/heads/*:refs/remotes/r{index}/*", f"+refs/tags/*:refs/remotes/t{index}/*"], env=env, check=False)
            remotes[url] = None if fetched.returncode else set(
                run(["git", "-C", str(repo), "for-each-ref", "--format=%(objectname)", f"refs/remotes/r{index}/",
                     f"refs/remotes/t{index}/"], env=env).stdout.splitlines())
        if remotes[url]:
            remote_tips |= remotes[url]
    removed, kept, freed = [], [], 0
    for old in group[:-1]:
        try:
            ok, why = _covers(old, newest, new_entries, remote_tips, repo=repo, env=env)
        except CommandError as error:
            ok, why = False, [str(error)]
        if not ok:
            kept.append({"bundle": str(old), "why": why})
            continue
        if dry_run:
            removed.append(str(old))
            freed += old.stat().st_size
            continue
        try:
            _repoint_records([old], newest)
        except (OSError, ValueError) as error:
            kept.append({"bundle": str(old), "why": [f"could not repoint item records: {error}"]})
            continue
        freed += old.stat().st_size
        old.unlink()
        removed.append(str(old))
    return removed, kept, freed


def compact_archive(dry_run=False):
    """Delete older bundles of a checkout whose every ref is kept by a newer bundle or the recorded remote."""
    archive = _archive_dir()
    report = {"dry_run": dry_run, "removed": [], "freed": 0, "kept": []}
    if not archive.is_dir():
        return report
    with _release_lock(blocking=True):
        owners = _bundle_owners()
        groups = {}
        for path in sorted(archive.glob("*.bundle")):
            identity = _bundle_identity(path, owners)
            if identity is not None:
                groups.setdefault(identity, []).append(path)
        with tempfile.TemporaryDirectory(prefix="factory-archive-compact-") as folder:
            repo = pathlib.Path(folder) / "verify.git"
            run(["git", "init", "--bare", "-q", str(repo)])
            remotes = {}
            for identity in sorted(groups):
                group = sorted(groups[identity], key=_bundle_sort_key)
                if len(group) < 2:
                    continue
                checkout = next((pathlib.Path(next(iter(owners[str(path.resolve())]))) for path in group
                                 if len(owners.get(str(path.resolve()), ())) == 1), None)
                lock = _checkout_lock(checkout, blocking=True) if checkout else contextlib.nullcontext()
                with lock:
                    removed, kept, freed = _compact_group(group, dry_run, repo, remotes)
                report["removed"] += removed
                report["kept"] += kept
                report["freed"] += freed
    return report


# --- ensure ------------------------------------------------------------------------------------------------------

def _sidecar_marker(checkout):
    key = hashlib.sha256(str(pathlib.Path(checkout).resolve()).encode()).hexdigest()[:16]
    return _lock_dir() / f"restore-{key}.json"


def _git_marker(checkout):
    if not (checkout / ".git").exists():
        return None
    return _git_dir(checkout) / "factory-restoring"


def _markers(checkout):
    paths = [path for path in (_git_marker(checkout), _sidecar_marker(checkout)) if path is not None]
    return list(dict.fromkeys(paths))


def _restoring(checkout):
    return any(path.exists() for path in _markers(checkout))


def _marker_state(checkout):
    """What an unfinished restore of this clone must reach: {item, branch, head}; {} when the marker says nothing."""
    for path in _markers(checkout):
        try:
            state = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        return state if isinstance(state, dict) else {}
    return {}


def _git_usable(checkout):
    return run(["git", "-C", str(checkout), "rev-parse", "--git-dir"], check=False).returncode == 0


def _free_gib(path):
    parent = pathlib.Path(path)
    while not parent.exists() and parent.parent != parent:
        parent = parent.parent
    return shutil.disk_usage(parent).free / 2**30


def space_short():
    """Whether free space is below what a clone needs; a cheap stat, asked on every scheduler and queue pass."""
    try:
        return _free_gib(path_from_config("repos_dir")) < CONFIG.get("limits", {}).get("min_clone_free_gib", 12)
    except OSError:
        return False


def _make_room(checkout, minimum):
    """Release idle checkouts least recently used first when disk space is short before a clone (2026-12-22)."""
    if _free_gib(checkout.parent) >= minimum:
        return []
    released = []
    at = now()
    state = _use_state(at)
    uses = _items()
    candidates = []
    refused = {}
    target = checkout.resolve()
    for candidate in clean.checkouts():
        if candidate == target:
            continue
        items = [item for item, _ in uses.get(candidate, [])]
        if _idle_blockers(candidate, items, set(), state, at):
            continue
        used = last_use(candidate, state, at, items)
        candidates.append((used.timestamp() if used else 0.0, candidate))
    for _used, candidate in sorted(candidates):
        if _free_gib(checkout.parent) >= minimum:
            break
        items = [item for item, _ in uses.get(candidate, [])]
        with _release_lock(blocking=True):
            fresh = now()
            if _free_gib(checkout.parent) >= minimum:
                break
            if _idle_blockers(candidate, items, set(), _use_state(fresh), fresh):
                continue
            report = _release_locked(candidate, dry_run=False, active=set())
        if report["released"]:
            released.append(report)
        else:
            refused[candidate] = report["why"]
    free = _free_gib(checkout.parent)
    if free < minimum:
        holders = []
        measurements = _load_measurements()
        for candidate in clean.checkouts():
            if candidate == target:
                continue
            items = [item for item, _ in uses.get(candidate, [])]
            reasons = (_idle_blockers(candidate, items, set(), state, at) or refused.get(candidate)
                       or ["release refused or still in use"])
            size = _measured_size(candidate, measurements)
            holders.append((size, candidate, reasons))
        holders.sort(reverse=True)
        detail = "; ".join(f"{path} {size / 2**30:.2f} GiB ({', '.join(reasons)})"
                           for size, path, reasons in holders[:8]) or "no checkouts remain"
        raise CommandError(f"{free:.2f} GiB free; cloning needs at least {minimum:g} GiB even after releasing {len(released)} idle "
                           f"checkout(s); space is held by: {detail}")
    return released


def _clone(checkout, origin, remotes, restoring=None):
    minimum = CONFIG.get("limits", {}).get("min_clone_free_gib", 1)
    _make_room(checkout, minimum)
    checkout.parent.mkdir(parents=True, exist_ok=True)
    sidecar = _sidecar_marker(checkout)
    if restoring is not None and not checkout.exists():
        sidecar.write_text(json.dumps(restoring))
    run(["git", "clone", "--filter=blob:none", origin, str(checkout)])
    if restoring is not None:
        try:
            with (checkout / ".git" / "factory-restoring").open("x") as marker:
                marker.write(json.dumps(restoring))
        except FileExistsError:
            pass
        sidecar.unlink(missing_ok=True)
    _configure(checkout, remotes)
    _forget_measurement(checkout)


def _configure(checkout, remotes):
    git(checkout, "config", "user.name", CONFIG["git_name"])
    git(checkout, "config", "user.email", CONFIG["git_email"])
    for name, remote in remotes.items():
        if name != "origin" and not git(checkout, "remote", "get-url", name, check=False):
            git(checkout, "remote", "add", name, remote["url"])
        if remote.get("pushurl"):
            git(checkout, "remote", "set-url", "--push", name, remote["pushurl"])


def _present(checkout, head):
    result = run(["git", "-C", str(checkout), "cat-file", "-e", f"{head}^{{commit}}"],
                 check=False, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
    return result.returncode == 0


def _fetch_head(checkout, source, ref, head, tried):
    result = run(["git", "-C", str(checkout), "fetch", source, ref], check=False)
    if result.returncode:
        tried.append(f"{source} {ref}: failed ({result.returncode}) {result.stderr.strip()}")
        return False
    fetched = git(checkout, "rev-parse", "FETCH_HEAD")
    tried.append(f"{source} {ref}: returned {fetched}")
    if fetched != head:
        return False
    if not _present(checkout, head):
        tried[-1] += "; commit object is missing"
        return False
    return True


def _obtain(item, record, branch):
    head = record["head"]
    tried = []

    def failure(reason):
        return CommandError(f"{item.dir}: expected head {head}; {reason}; sources tried: {'; '.join(tried)}; restore a source and retry bin/factory clone ensure --item {item.dir}")

    if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", head):
        raise failure("invalid recorded commit")
    if _present(item.clone, head):
        return
    tried.append("local objects: recorded commit is missing")
    remotes = record.get("remotes", {})
    for ref in (f"refs/heads/{branch}", head):
        for remote in remotes:
            if _fetch_head(item.clone, remote, ref, head, tried):
                return
    if record.get("bundle"):
        bundle = record["bundle"]
        result = run(["git", "-C", str(item.clone), "bundle", "verify", bundle], check=False,
                     env={**os.environ, "LC_ALL": "C"})
        if result.returncode:
            detail = result.stderr.strip()
            if "prerequisite commits" in detail:
                tried.append(f"{bundle}: bundle's prerequisite commits are missing from origin; {detail}")
            else:
                tried.append(f"{bundle}: verification failed ({result.returncode}) {detail}")
        elif _fetch_head(item.clone, bundle, f"refs/heads/{branch}", head, tried):
            return
    raise failure("commit cannot be obtained")


def _apply_worktree(clone, ref, parent):
    diff = run_bytes(["git", "-C", str(clone), "diff", "--binary", parent, ref])
    if diff.returncode:
        return False
    applied = run_bytes(["git", "-C", str(clone), "apply"], input=diff.stdout)
    return applied.returncode == 0


def _apply_cached(clone, ref, parent):
    diff = run_bytes(["git", "-C", str(clone), "diff", "--binary", parent, ref])
    if diff.returncode:
        return False
    applied = run_bytes(["git", "-C", str(clone), "apply", "--cached"], input=diff.stdout)
    return applied.returncode == 0


def run_bytes(cmd, input=None):
    import subprocess

    return subprocess.run(cmd, input=input, capture_output=True)


def _has_object(clone, sha):
    return run(["git", "-C", str(clone), "cat-file", "-e", sha], check=False).returncode == 0


def _ref_map(clone):
    refs = {}
    for line in git(clone, "for-each-ref", "--format=%(refname) %(objectname)").splitlines():
        ref, sha = line.split(" ", 1)
        refs[ref] = sha
    return refs


def _restore_leftovers(item, record, branch, expected):
    """Restore the item's own bundle and any bundles linked from it; complete only when all refs came back."""
    parts = [record] + [entry for entry in record.get("linked") or [] if isinstance(entry, dict)]
    results, complete = [], True
    for part in parts:
        if not part.get("bundle"):
            continue
        result, part_complete = _restore_part(item.clone, part["bundle"], part.get("leftovers") or {}, branch, expected)
        complete = complete and part_complete
        if result is not None:
            results.append(result)
    if not results:
        return None, complete
    return {"refs": sorted({ref for result in results for ref in result["refs"]}),
            "restored": [name for result in results for name in result["restored"]],
            "how": [line for result in results for line in result["how"]]}, complete


def _restore_part(clone, bundle, leftovers, branch, expected):
    restored, how, missing = [], [], []
    bundle_failed = False
    try:
        entries = _bundle_entries(bundle)
    except CommandError:
        entries, bundle_failed = {}, True
    refs = leftovers.get("refs") or {}
    leftover_refs = [ref for ref in entries if ref.startswith("refs/factory/leftover/")]
    if refs or leftover_refs:
        fetched = run(["git", "-C", str(clone), "fetch", bundle, "+refs/factory/leftover/*:refs/factory/leftover/*"], check=False)
        if fetched.returncode:
            bundle_failed = True
    available = {}
    refs_now = _ref_map(clone)
    for ref, sha in refs.items():
        if _has_object(clone, sha):
            if ref not in refs_now:
                run(["git", "-C", str(clone), "update-ref", ref, sha], check=False)
            available[ref] = sha
    refs_now = _ref_map(clone)
    for ref in leftover_refs:
        sha = entries[ref]
        if _has_object(clone, sha):
            available.setdefault(ref, sha)
    missing.extend(sorted(set(refs) - set(available)))
    for ref, sha in entries.items():
        if ref == f"refs/heads/{branch}" or ref.startswith("refs/factory/leftover/"):
            continue
        current = refs_now.get(ref)
        if current == sha:
            continue
        if current is None:
            fetched = run(["git", "-C", str(clone), "fetch", bundle, f"+{ref}:{ref}"], check=False)
            if fetched.returncode == 0:
                restored.append(ref)
            else:
                how.append(f"git -C {clone} fetch {bundle} '+{ref}:{ref}'")
                missing.append(ref)
        else:
            how.append(f"git -C {clone} fetch {bundle} '+{ref}:{ref}'")
    worktrees = list(leftovers.get("worktrees") or [])
    if isinstance(leftovers.get("worktree"), dict):
        worktrees.insert(0, leftovers["worktree"])
    for extra in leftovers.get("other_worktrees") or []:
        if isinstance(extra, dict) and extra not in worktrees:
            worktrees.append(extra)
    clean_now = not _dirty(clone) if worktrees else True
    applied = False
    for entry in worktrees:
        ref, parent = entry.get("ref"), entry.get("parent")
        if ref not in available:
            continue
        if parent and clean_now and not applied and expected == parent and _apply_worktree(clone, ref, parent):
            restored.append(ref)
            applied = True
            clean_now = False
        else:
            how.append(f"git -C {clone} diff {parent} {ref} | git apply")
    indexes = list(leftovers.get("indexes") or [])
    if isinstance(leftovers.get("index"), dict):
        indexes.insert(0, leftovers["index"])
    for entry in indexes:
        ref, parent = entry.get("ref"), entry.get("parent")
        if ref not in available:
            continue
        if parent and expected == parent and not _staged(clone) and _apply_cached(clone, ref, parent):
            restored.append(ref)
        else:
            how.append(f"git -C {clone} diff {parent} {ref} | git apply --cached")
    stashes = leftovers.get("stashes") or []
    stored = set(git(clone, "stash", "list", "--format=%H").splitlines()) if stashes else set()
    for entry in reversed(stashes):
        sha = entry.get("sha")
        if not sha or sha in stored:
            continue
        if not _has_object(clone, sha):
            missing.append(entry.get("ref", sha))
            continue
        result = run(["git", "-C", str(clone), "stash", "store", "-m", entry.get("message", "factory restored stash"), sha],
                     check=False)
        if result.returncode == 0:
            restored.append(entry.get("ref", sha))
            stored.add(sha)
        else:
            how.append(f"git -C {clone} stash store -m '{entry.get('message', '')}' {sha}")
    detached = leftovers.get("detached") or []
    if isinstance(detached, dict):
        detached = [detached]
    for entry in detached:
        if isinstance(entry, dict) and entry.get("ref") in available:
            how.append(f"git -C {clone} checkout --detach {entry['ref']}")
    if bundle_failed and not how:
        how.append(f"git -C {clone} fetch {bundle} '+refs/factory/leftover/*:refs/factory/leftover/*'")
    complete = not bundle_failed and not missing
    if not (refs or leftover_refs or restored or how or missing or bundle_failed):
        return None, complete
    return {"refs": sorted(available), "restored": restored, "how": how}, complete


def _finish(item, created, branch, expected=None, complete=True):
    head = _heads(item.clone).get(branch)
    if expected and head != expected:
        raise CommandError(f"{item.dir}: expected head {expected}, but branch now returns {head}; keep the recovery record and move the incomplete clone aside before retrying")
    meta = read_json(item.meta_path)
    if complete and "released" in meta:
        del meta["released"]
        write_json(item.meta_path, meta)
    item.meta = meta
    if complete:
        for path in _markers(item.clone):
            path.unlink(missing_ok=True)
    return {"item": str(item.dir), "checkout": str(item.clone), "created": created, "branch": branch, "head": head}


class InUse(CommandError):
    """What was released of an item cannot come back while another item is worked on in the same checkout."""


def ensure(item):
    checkout = item.clone.expanduser().resolve()
    with _checkout_lock(checkout, blocking=True):
        branch = item.meta.get("branch")
        created = not checkout.exists()
        record = released(item) or {}
        restoring = _restoring(checkout)
        pending = bool(record.get("bundle") or record.get("leftovers"))
        if not created:
            if not (checkout / ".git").exists():
                raise CommandError(f"{checkout} is not a checkout; move it aside before ensuring {item.dir}")
            if restoring and not _git_usable(checkout):
                raise CommandError(f"{checkout} holds an unfinished clone restore that is not a usable repository; move it aside and run clone ensure again for {item.dir}")
            if not restoring and branch in _heads(checkout) and not pending:
                return _finish(item, False, branch)
            holders = {name: entry for name, entry in leases.others().items() if not leases.is_on(entry, item.dir)}
            for name in leased_by(checkout, [item], holders):
                raise InUse(f"{leases.told(name, holders[name])} works in {checkout}; what was released of {item.dir} comes back when that is over")
        if record.get("branch") and record["branch"] != branch:
            raise CommandError(f"{item.dir}: item branch differs from its release record; restore the recorded branch name before ensuring")
        expected = record.get("head")
        if restoring:
            expected = _unfinished_restore(item, record, branch)
        if created:
            origin = record.get("origin") or f"https://github.com/{item.meta['repo']}.git"
            state = {"item": str(item.dir), "branch": branch, "head": expected, "released": bool(record)}
            _clone(checkout, origin, record.get("remotes", {}), restoring=state)
        elif restoring:
            _configure(checkout, record.get("remotes", {}))
        if expected:
            if not branch:
                raise CommandError(f"{item.dir}: recorded head {expected} has no branch; restore the branch name before ensuring")
            local = _heads(checkout).get(branch)
            if local and local != expected:
                raise CommandError(f"{item.dir}: expected head {expected}, but local branch is {local}; move the incomplete clone aside and retry from the recorded sources")
            if not local:
                if not record.get("head"):
                    raise CommandError(f"{item.dir}: the clone is an unfinished restore that must reach {expected}, but item.json has no release record to restore it from; put the released block back or move the incomplete clone aside")
                _obtain(item, record, branch)
                git(checkout, "branch", branch, expected)
        if (created or restoring) and branch in _heads(checkout):
            git(checkout, "checkout", branch)
        leftovers, complete = _restore_leftovers(item, record, branch, expected)
        result = _finish(item, created, branch, expected, complete=complete)
        if leftovers is not None:
            result["leftovers"] = leftovers
        return result


def _unfinished_restore(item, record, branch):
    """The commit an unfinished restore of this clone must reach for this item, from the record or the marker."""
    state = _marker_state(item.clone)
    owner = state.get("item")
    if owner and pathlib.Path(owner).expanduser().resolve() != item.dir:
        raise CommandError(f"{item.clone} is still being restored for {owner}; run bin/factory clone ensure --item {owner} first")
    if record.get("head"):
        return record["head"]
    if not owner:
        raise CommandError(f"{item.dir}: {item.clone} is an unfinished restore with no release record and no recorded target; move the incomplete clone aside and run clone ensure again")
    if state.get("released") and not record and not state.get("head"):
        raise CommandError(f"{item.dir}: the unfinished restore started from a release record that item.json no longer has; put the released block back or move the incomplete clone aside")
    if state.get("branch") != branch:
        raise CommandError(f"{item.dir}: the unfinished restore was started for branch {state.get('branch')}, not {branch}; move the incomplete clone aside before ensuring")
    return state.get("head")


def ensure_repo(repo, checkout=None):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise CommandError("expected owner/repo; provide a repository name, not a URL or path")
    checkout = checkout or clone_dir(repo)
    with _checkout_lock(checkout.resolve(), blocking=True):
        if not checkout.exists():
            _clone(checkout, f"https://github.com/{repo}.git", {})
        elif not (checkout / ".git").exists():
            raise CommandError(f"{checkout} is not a checkout; move it aside before ensuring the repository")
    return checkout


# --- status, idle release and room making -----------------------------------------------------------------------

def _measurements_path():
    return _data_dir() / MEASUREMENTS


def _load_measurements():
    try:
        data = read_json(_measurements_path()) or {}
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_measurements(data):
    try:
        write_json(_measurements_path(), data)
    except (OSError, ValueError):
        pass


def _forget_measurement(checkout):
    data = _load_measurements()
    if data.pop(str(pathlib.Path(checkout).resolve()), None) is not None:
        _save_measurements(data)


def _remember_refusal(checkout, at):
    data = _load_measurements()
    data.setdefault(str(checkout), {})["refused"] = iso(at)
    _save_measurements(data)


def _measure_checkouts():
    """Measure checkouts with no saved size or whose cheap mtime changed; unchanged ones cost no file walk (2026-12-22)."""
    data = _load_measurements()
    checkouts = clean.checkouts()
    known = {str(checkout) for checkout in checkouts}
    dirty = any(data.pop(stale, None) is not None for stale in [key for key in data if key not in known])
    for checkout in checkouts:
        key = str(checkout)
        mtime = _cheap_mtime(checkout)
        entry = data.get(key)
        if isinstance(entry, dict) and isinstance(entry.get("size"), int):
            if entry.get("mtime") == mtime:
                continue
            if "mtime" not in entry:
                entry["mtime"] = mtime
                dirty = True
                continue
        kept = entry if isinstance(entry, dict) else {}
        data[key] = {**kept, "size": clean.size(checkout), "at": iso(), "mtime": mtime}
        dirty = True
    if dirty:
        _save_measurements(data)


def _measured_size(checkout, measurements=None):
    measurements = _load_measurements() if measurements is None else measurements
    entry = measurements.get(str(pathlib.Path(checkout).resolve()))
    if isinstance(entry, dict) and isinstance(entry.get("size"), int):
        return entry["size"]
    return clean.size(checkout)


def _structural_blockers(checkout, state, at, uses):
    reasons = []
    try:
        if _restoring(checkout):
            reasons.append("incomplete clone restore; finish clone ensure for the recorded item or move the checkout aside "
                           "before releasing")
        reasons.extend(_operation_blockers(checkout))
        remotes = git(checkout, "remote").splitlines()
        if "origin" not in remotes:
            reasons.append("no origin remote; add a fetchable origin before releasing")
        if (checkout / ".git").is_dir():
            for path in _linked_worktrees(checkout):
                if not path.exists():
                    continue
                if not _ours(path):
                    reasons.append(f"linked worktree {path} is outside the places the factory works in; move or remove it before releasing")
                    continue
                items = [item for item, _ in uses.get(path, [])]
                blocked = _idle_blockers(path, items, set(), state, at)
                if blocked:
                    reasons.append(f"linked worktree {path} is not idle: {'; '.join(blocked)}")
    except CommandError as error:
        reasons.append(str(error))
    return reasons


def status():
    """Fast per-checkout view: saved size, last use, idle or why not (2026-12-22)."""
    uses = _items()
    at = now()
    state = _use_state(at)
    measurements = _load_measurements()
    dirty = False
    rows = []
    for checkout in clean.checkouts():
        items = [item for item, _ in uses.get(checkout, [])]
        used = last_use(checkout, state, at, items)
        idle_why = _idle_blockers(checkout, items, set(), state, at, used=used)
        hard_why = _structural_blockers(checkout, state, at, uses)
        entry = measurements.get(str(checkout))
        if isinstance(entry, dict) and isinstance(entry.get("size"), int):
            size = entry["size"]
        else:
            size = clean.size(checkout)
            measurements[str(checkout)] = {"size": size, "at": iso(at), "mtime": _cheap_mtime(checkout)}
            dirty = True
        rows.append({"path": str(checkout), "size": size, "last_use": iso(used) if used else None,
                     "idle": not idle_why and not hard_why, "why": idle_why + hard_why,
                     "items": [{"item": str(item.dir), "status": state_name} for item, state_name in uses.get(checkout, [])]})
    if dirty:
        _save_measurements(measurements)
    return rows


def release_idle(active, dry_run=False):
    active = {pathlib.Path(path).resolve() for path in active}
    uses = _items()
    at = now()
    state = _use_state(at)
    checkouts = sorted(clean.checkouts(), key=lambda path: (not (path / ".git").is_file(), str(path)))
    reports = []
    for checkout in checkouts:
        items = [item for item, _ in uses.get(checkout, [])]
        if _idle_blockers(checkout, items, active, state, at):
            continue
        with _release_lock(blocking=False) as locked:
            if not locked:
                break
            reports.append(_release_locked(checkout, dry_run=dry_run, active=active))
    return {"reports": reports, "bytes": sum(report["bytes"] for report in reports)}


def reap_idle():
    """Release idle checkouts in the background, the longest unused first and a few per pass (2026-12-22).

    Unfinished work keeps its checkout, with the dependencies installed there, as long as there is space. A release asks every
    remote what it already has. GitHub refuses an address that asks too much at once, so a pass stops at the first failure, and a
    checkout that had to stay is left alone for some hours."""
    from factory.core import nextaction

    _measure_checkouts()
    active = set() if space_short() else {pathlib.Path(path).resolve() for path in nextaction.code_items()}
    uses, at = _items(), now()
    state, saved = _use_state(at), _load_measurements()
    waiting = []
    for checkout in clean.checkouts():
        refused = (saved.get(str(checkout)) or {}).get("refused")
        if refused and at - parse_iso(refused) < REAP_RETRY:
            continue
        items = [item for item, _ in uses.get(checkout, [])]
        used = last_use(checkout, state, at, items)
        if _idle_blockers(checkout, items, active, state, at, used=used):
            continue
        # Linked worktrees sort before the clone they belong to.
        waiting.append(((checkout / ".git").is_dir(), used.timestamp() if used else 0.0, checkout))
    reports = []
    for _, _, checkout in sorted(waiting)[:REAP_BATCH]:
        with _release_lock(blocking=False) as locked:
            if not locked:
                break
            report = _release_locked(checkout, active=active)
        reports.append(report)
        if report["status"] in {"protected", "error"}:
            _remember_refusal(checkout, at)
        if report["status"] == "error":
            break
    return {"reports": reports, "bytes": sum(report["bytes"] for report in reports)}


def _command(args):
    try:
        if args.clone_action == "status":
            result = status()
        elif args.clone_action == "ensure":
            if args.item:
                result = ensure(Item(args.item))
            else:
                result = {"repo": args.repo, "checkout": str(ensure_repo(args.repo))}
        elif args.clone_action == "compact-archive":
            result = compact_archive(dry_run=args.dry_run)
        elif args.idle:
            from factory.core import nextaction

            code_items = getattr(nextaction, "code_items", None)
            if not callable(code_items):
                raise CommandError("loop integration is not installed; install nextaction.code_items before releasing idle checkouts")
            result = release_idle(code_items(), dry_run=args.dry_run)
        else:
            result = release(Item(args.item).clone, dry_run=args.dry_run)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        if args.clone_action == "release":
            reports = result.get("reports", [result])
            if args.idle:
                return int(any(report["status"] == "error" for report in reports))
            return int(any(not (report["released"] or report.get("would_release")) for report in reports))
        return 0
    except (CommandError, OSError, ValueError, SystemExit) as error:
        print(json.dumps({"error": str(error)}, indent=2, ensure_ascii=False))
        return 1


def register(sub):
    group = sub.add_parser("clone", help="release idle checkouts and restore exact item branches")
    actions = group.add_subparsers(dest="clone_action", required=True)
    actions.add_parser("status", help="show saved size, last use and whether each checkout is idle").set_defaults(fn=_command)
    ensure_parser = actions.add_parser("ensure", help="restore an item checkout or clone a repository")
    target = ensure_parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--item")
    target.add_argument("--repo")
    ensure_parser.set_defaults(fn=_command)
    release_parser = actions.add_parser("release", help="archive local work and remove a safe checkout")
    target = release_parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--item")
    target.add_argument("--idle", action="store_true")
    release_parser.add_argument("--dry-run", action="store_true")
    release_parser.set_defaults(fn=_command)
    compact = actions.add_parser("compact-archive", help="remove older bundles whose refs are kept by a newer bundle or the recorded remote")
    compact.add_argument("--dry-run", action="store_true")
    compact.set_defaults(fn=_command)

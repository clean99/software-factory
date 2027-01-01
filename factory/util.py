"""Shared configuration, filesystem, command and item helpers."""
import contextlib
import datetime as dt
import json
import os
import pathlib
import re
import signal
import stat
import subprocess
import uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_config(root=None):
    root = pathlib.Path(root) if root is not None else ROOT
    cfg = json.loads((root / "factory.config.json").read_text())
    local = root / ".factory.local.json"
    if local.exists():
        override = json.loads(local.read_text())
        limits = {**cfg.get("limits", {}), **override.pop("limits", {})}
        public = {**cfg.get("public", {}), **override.pop("public", {})}
        cfg.update(override)
        cfg["limits"] = limits
        cfg["public"] = public
    if os.environ.get("FACTORY_LEDGER_FILE"):  # a test that runs the real commands writes to its own ledger
        cfg["ledger_file"] = os.environ["FACTORY_LEDGER_FILE"]
    return cfg


CONFIG = load_config()


def public_destinations(config):
    public = config.get("public", {})
    if not isinstance(public, dict):
        raise ValueError("configure public destinations as an object")
    repo, dashboard = public.get("repository", ""), public.get("dashboard_url", "")
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9][\w.-]*/[A-Za-z0-9][\w.-]*", repo, re.ASCII):
        raise ValueError("configure public.repository as owner/repository")
    owner, name = repo.split("/")
    if dashboard != f"https://{owner}.github.io/{name}/":
        raise ValueError("public.dashboard_url must be the repository's GitHub Pages URL")
    return repo, dashboard


def path_from_config(key):
    p = pathlib.Path(CONFIG[key]).expanduser()
    return p if p.is_absolute() else ROOT / p


def now():
    return dt.datetime.now(dt.timezone.utc)


def iso(t=None):
    return (t or now()).isoformat(timespec="seconds")


def parse_iso(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def hours_since(s):
    return (now() - parse_iso(s)).total_seconds() / 3600


class CommandError(RuntimeError):
    pass


class RateLimited(CommandError):
    """GitHub refused or paused reads for quota: a reason to wait for the reset, never a verdict on a repository."""


def run_group(cmd, *, timeout, cwd=None, env=None, stdin=None):
    """subprocess.run(capture_output=True, text=True) in a process group of its own. At the time limit, or on any
    other exception, the whole group is killed: a step killed alone (public publish, say) left its own children
    (the scanned push) running unsupervised. A TimeoutExpired carries the output read so far, as subprocess.run's
    does; a descendant that left the group and still holds the pipes costs at most five more seconds."""
    with subprocess.Popen(cmd, cwd=cwd, env=env, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, start_new_session=True) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except BaseException as error:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            try:
                output = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                output = (None, None)
            if isinstance(error, subprocess.TimeoutExpired):
                error.stdout, error.stderr = output
            raise
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def run(cmd, cwd=None, check=True, input=None, env=None, timeout=None):
    try:
        proc = subprocess.run(cmd, cwd=cwd, input=input, capture_output=True, text=True, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise CommandError(f"{' '.join(cmd)} timed out after {timeout}s") from None
    if check and proc.returncode != 0:
        raise CommandError(f"{' '.join(cmd)} failed ({proc.returncode}): {proc.stderr.strip()[:2000]}")
    return proc


# The oldest git the tests have passed on. Git 2.39 ignores GIT_ATTR_SOURCE without a word, so the secret scan
# skipped every file that .gitattributes marks binary.
GIT_FLOOR = (2, 46)


def git_version(text):
    """(major, minor) from the output of `git --version`; () when it cannot be read."""
    found = re.match(r"git version (\d+)\.(\d+)", text or "")
    return tuple(map(int, found.groups())) if found else ()


def git(repo, *args, check=True, lazy=True):
    """Without `lazy` a partial clone does not ask its remote for an object it lacks."""
    env = None if lazy else {**os.environ, "GIT_NO_LAZY_FETCH": "1"}
    return run(["git", "-C", str(repo), *args], check=check, env=env).stdout.strip()


# Reads only: a write that times out locally may still have landed on GitHub.
GH_READ_TIMEOUT = 120


# GitHub's own words for a refused request: primary exhaustion ("API rate limit exceeded", and the GraphQL form
# "API rate limit already exceeded"), a secondary limit, or a bare 429.
RATE_LIMITED = re.compile(r"API rate limit (?:already )?exceeded|secondary rate limit|abuse detection|HTTP 429|"
                          r"x-ratelimit-remaining:\s*0\b", re.I)
SECONDARY = re.compile(r"secondary rate limit|abuse detection|retry-after", re.I)
RETRY_AFTER = re.compile(r"retry-after:\s*(\d+)", re.I)
GITHUB_QUOTAS = ("core", "graphql", "search", "code_search")
# Secondary limits without Retry-After: wait a minute, doubling per consecutive hit, never longer than this.
SECONDARY_MAX_SECONDS = 900
# A rate_limit snapshot older than this is not used to hold back work for the reserve.
SNAPSHOT_MAX_AGE = dt.timedelta(minutes=10)
GH_REST = {"api", "run", "workflow", "release", "gist", "cache", "secret", "variable", "ruleset", "attestation"}
GH_API_VALUE_FLAGS = {"-X", "--method", "-H", "--header", "-f", "-F", "--field", "--raw-field", "-q", "--jq", "-t",
                      "--template", "--input", "--hostname", "--cache", "-p", "--preview"}


def github_pause_path():
    """One quota file per checkout, shared by every worker on the machine (owner, 2026-11-22: share the quota)."""
    return pathlib.Path(os.environ.get("FACTORY_GH_PAUSE") or ROOT / "workspace" / "github-pause.json")


def github_resource(cmd):
    """The GitHub quota a gh command spends: core, graphql, search or code_search. gh's porcelain (pr, issue, repo...)
    reads through GraphQL; `gh api` reads REST unless its endpoint is graphql or search."""
    args = [str(a) for a in cmd[1:]] if cmd and str(cmd[0]).endswith("gh") else [str(a) for a in cmd]
    if not args:
        return "core"
    if args[0] == "search":
        return "code_search" if len(args) > 1 and args[1] == "code" else "search"
    if args[0] != "api":
        return "core" if args[0] in GH_REST else "graphql"
    skip = False
    for arg in args[1:]:
        if skip:
            skip = False
            continue
        if arg in GH_API_VALUE_FLAGS:
            skip = True
            continue
        if arg.startswith("-"):
            continue
        endpoint = arg.lstrip("/")
        if endpoint == "graphql":
            return "graphql"
        if endpoint.startswith("search/code"):
            return "code_search"
        if endpoint.startswith("search/"):
            return "search"
        return "core"
    return "core"


def classify_refusal(text):
    """None for an ordinary failure, else {"kind": "primary"|"secondary", "retry_after": seconds or None}."""
    text = text or ""
    if not RATE_LIMITED.search(text):
        return None
    match = RETRY_AFTER.search(text)
    retry_after = int(match.group(1)) if match else None
    if SECONDARY.search(text):
        kind = "secondary"
    elif re.search(r"HTTP 429", text) and not re.search(r"API rate limit", text, re.I):
        # A bare 429 names no exhausted quota: treat it as a secondary limit.
        kind = "secondary"
    else:
        kind = "primary"
    return {"kind": kind, "retry_after": retry_after}


def quota_state():
    """The saved quota record: per-resource pauses, the account-wide secondary pause and the last rate_limit snapshot.
    A legacy file with only a top-level "until" is an all-resource pause."""
    try:
        data = read_json(github_pause_path()) or {}
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _until(entry):
    try:
        until = parse_iso(entry.get("until"))
    except (AttributeError, TypeError, ValueError):
        return None
    return until if until > now() else None


def github_paused_until(resource=None):
    """When reads of `resource` may go ahead again, or None when they may now. Without a resource: the latest active
    pause of any kind, for reports. A secondary or legacy pause holds every resource."""
    state = quota_state()
    pauses = [_until(state), _until(state.get("secondary") or {})]
    resources = state.get("resources") or {}
    names = GITHUB_QUOTAS if resource is None else (resource,)
    pauses += [_until(resources.get(name) or {}) for name in names if isinstance(resources.get(name), dict)]
    active = [p for p in pauses if p]
    return max(active) if active else None


def _write_quota(state):
    path = github_pause_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, state)


# GET /rate_limit shows one counter of each kind, but GitHub keeps more: a GraphQL query is paid by either of two, and
# issue and pull-request reads are counted apart. On 2026-12-22 it showed 4600 GraphQL points left while half of all
# queries were refused. Only the headers of real reads name the counter that pays.
QUOTA_LOOKS = {"graphql": [("graphql", "-f", "query={rateLimit{remaining}}")] * 3,
               "core": [("repos/cli/cli/issues/1",), ("repos/cli/cli/pulls/2",)]}


def lowest_counter(resource):
    """{"remaining", "limit", "reset"} of the emptiest counter a few real reads of `resource` met; None when none answered."""
    seen = []
    for look in QUOTA_LOOKS[resource]:
        with contextlib.suppress(CommandError, OSError):
            headers = run(["gh", "api", "-i", *look], timeout=30, check=False).stdout
            found = {name: re.search(rf"^x-ratelimit-{name}:\s*(\d+)", headers, re.I | re.M) for name in ("remaining", "limit", "reset")}
            if all(found.values()):
                seen.append({name: int(match[1]) for name, match in found.items()})
    return min(seen, key=lambda counter: counter["remaining"], default=None)


def _still_lower(saved, entry):
    """Whether an earlier look met an emptier counter whose window still runs; a counter only falls until its reset."""
    try:
        return saved["remaining"] < entry["remaining"] and saved["reset"] > now().timestamp()
    except (KeyError, TypeError):
        return False


def rate_limit_snapshot(real_reads=False):
    """GET /rate_limit (free of quota) saved as the latest snapshot; None when it cannot be read. `real_reads` spends
    five requests on the counters it does not show, except for a resource that is paused."""
    try:
        resources = json.loads(run(["gh", "api", "rate_limit"], timeout=30).stdout)["resources"]
    except (CommandError, KeyError, TypeError, ValueError, OSError):
        return None
    snapshot = {"at": iso(), "resources": {name: {"remaining": resources[name].get("remaining"), "limit": resources[name].get("limit"),
                                                  "reset": resources[name].get("reset")}
                                           for name in GITHUB_QUOTAS if isinstance(resources.get(name), dict)}}
    counters = {name: lowest_counter(name) for name in QUOTA_LOOKS if not github_paused_until(name)} if real_reads else {}
    snapshot["resources"].update({name: counter for name, counter in counters.items() if counter})
    state = quota_state()
    saved = (state.get("snapshot") or {}).get("resources") or {}
    for name, entry in snapshot["resources"].items():
        if _still_lower(saved.get(name), entry):
            snapshot["resources"][name] = saved[name]
    state["snapshot"] = snapshot
    _write_quota(state)
    return snapshot


def _window_reset(snapshot, resource, at):
    """The reset of `resource`'s current hourly window from a snapshot, when it lies within the next hour. GET
    /rate_limit can report GraphQL points left while every GraphQL request answers "API rate limit already exceeded"
    with x-ratelimit-remaining: 0 and the same reset (2026-12-12: 3684 left by the snapshot, 0 by the headers), so a
    primary refusal is believed over the snapshot's count but not over its reset."""
    try:
        reset = dt.datetime.fromtimestamp(snapshot["resources"][resource]["reset"], dt.timezone.utc)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None
    return reset if at + dt.timedelta(seconds=60) < reset <= at + dt.timedelta(minutes=61) else None


def pause_github(reason, resource=None):
    """Record a rate-limit refusal so other workers wait instead of sending doomed requests; returns when `resource`
    (or everything, for a secondary limit) may be read again.

    Primary exhaustion pauses each exhausted resource until its own reset from GET /rate_limit; other resources go
    on. A secondary limit pauses every read until Retry-After, else 60 seconds doubling per consecutive hit up to
    SECONDARY_MAX_SECONDS. A primary refusal whose resource the snapshot does not show exhausted pauses that resource
    until the snapshot's reset for it when that lies within the hour, else a minute."""
    refusal = classify_refusal(reason) or {"kind": "secondary", "retry_after": None}
    snapshot = rate_limit_snapshot(real_reads=refusal["kind"] == "primary")
    state = quota_state()
    at, minute = now(), now() + dt.timedelta(seconds=60)
    note = " ".join(str(reason).split())[:300]
    resources = state.setdefault("resources", {})
    exhausted = {}
    for name, entry in ((snapshot or {}).get("resources") or {}).items():
        try:
            if entry.get("remaining") == 0:
                exhausted[name] = max(dt.datetime.fromtimestamp(entry["reset"], dt.timezone.utc), minute)
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
    for name, until in exhausted.items():
        resources[name] = {"until": iso(until), "at": iso(at), "kind": "primary", "reason": note}
    if refusal["kind"] == "secondary" or (not exhausted and resource is None):
        previous = state.get("secondary") or {}
        strikes = 0
        try:
            if at - parse_iso(previous["until"]) <= dt.timedelta(seconds=SECONDARY_MAX_SECONDS):
                strikes = int(previous.get("strikes", 0)) + 1
        except (KeyError, TypeError, ValueError):
            strikes = 0
        if refusal["retry_after"] is not None:
            wait = max(refusal["retry_after"], 1)
        else:
            wait = min(60 * 2 ** strikes, SECONDARY_MAX_SECONDS)
        until = at + dt.timedelta(seconds=wait)
        state["secondary"] = {"until": iso(until), "at": iso(at), "strikes": strikes, "reason": note,
                              "retry_after": refusal["retry_after"]}
        # Readers from before per-resource pacing understand only the top-level pause.
        state["until"] = iso(until)
    elif resource and resource not in exhausted:
        until = _window_reset(snapshot, resource, at) or minute
        resources[resource] = {"until": iso(until), "at": iso(at), "kind": "primary", "reason": note}
    state["events"] = (state.get("events") or [])[-49:] + [{"at": iso(at), "event": "pause", "kind": refusal["kind"],
                                                             "resource": resource, "exhausted": sorted(exhausted)}]
    _write_quota(state)
    return github_paused_until(resource) or minute


def reserve_until(resource):
    """When contribution work may spend `resource` again because the saved snapshot shows its remaining budget at or
    below `github_reserve[resource]` in factory.config.json; None when it may. The reserve keeps budget for feedback and publication
    checks: processes with FACTORY_GH_PRIORITY=feedback or publish, or in the feedback or express scope, may spend it."""
    reserve = (CONFIG.get("github_reserve") or {}).get(resource)
    if not reserve or os.environ.get("FACTORY_GH_PRIORITY") in {"feedback", "publish"} or os.environ.get("FACTORY_SCOPE") in {"feedback", "express"}:
        return None
    snapshot = quota_state().get("snapshot") or {}
    try:
        if now() - parse_iso(snapshot["at"]) > SNAPSHOT_MAX_AGE:
            return None
        entry = snapshot["resources"][resource]
        reset = dt.datetime.fromtimestamp(entry["reset"], dt.timezone.utc)
        return reset if entry["remaining"] <= reserve and reset > now() else None
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def gh_read(cmd, timeout=None):
    """Run a gh read unless its quota is paused; a rate-limit refusal pauses that quota (or, for a secondary limit,
    every read) for every worker. Only gh's own error output is classified, never the arguments. A pause paces the
    work: it is never a verdict on a repository, so it raises RateLimited."""
    resource = github_resource(cmd)
    until = github_paused_until(resource)
    note = "GitHub rate limit: {} reads pause until {} for every worker; this paces the work and says nothing about any repository"
    if until:
        raise RateLimited(note.format(resource, iso(until)))
    held = reserve_until(resource)
    if held:
        raise RateLimited(note.format(resource, iso(held)) + "; the remaining budget is reserved for feedback and publication checks")
    proc = run(cmd, timeout=timeout, check=False)
    if proc.returncode == 0:
        return proc
    failure = f"{' '.join(cmd)} failed ({proc.returncode}): {proc.stderr.strip()[:2000]}"
    if classify_refusal(proc.stderr):
        raise RateLimited(f"{failure}; " + note.format(resource, iso(pause_github(proc.stderr, resource))))
    raise CommandError(failure)


def gh_json(*args, timeout=None):
    out = gh_read(["gh", *args], timeout=timeout).stdout
    return json.loads(out) if out.strip() else None


def gh_paginate(endpoint, timeout=GH_READ_TIMEOUT):
    out = gh_read(["gh", "api", "--paginate", endpoint, "--jq", ".[]"], timeout=timeout).stdout
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def read_json(path, default=None):
    path = pathlib.Path(path)
    return json.loads(path.read_text()) if path.exists() else default


WROTE_ENV = "FACTORY_WROTE"  # the file in which the commands of a scheduled session note the ledger files they write


def wrote(path):
    """Note a ledger file for the session that writes it. The radar writes the same files all the time, so their time and content
    do not tell whose a change is; on 2026-12-27 debugbar #2130 was told to commit six files that were not its own."""
    record, path = os.environ.get(WROTE_ENV), pathlib.Path(path).resolve()
    if record and path_from_config("ledger_file").parent.resolve() in path.parents:
        with open(record, "a", encoding="utf-8") as handle:
            handle.write(f"+{path}\n")


def committed(names, root):
    """What this session wrote is saved: a later change of these files is somebody else's until it writes them again."""
    record = os.environ.get(WROTE_ENV)
    if record:
        with open(record, "a", encoding="utf-8") as handle:
            handle.writelines(f"-{(pathlib.Path(root) / name).resolve()}\n" for name in names)


def unsaved():
    """The ledger files this session wrote and has not committed, or None outside a session that notes them."""
    record = os.environ.get(WROTE_ENV)
    if not record:
        return None
    lines = pathlib.Path(record).read_text(encoding="utf-8").splitlines() if os.path.exists(record) else []
    last = {line[1:]: line[0] for line in lines if line}
    return {name for name, sign in last.items() if sign == "+"}


def write_json(path, data):
    """Replace complete JSON atomically, following symlinks and retaining existing permissions."""
    path = pathlib.Path(path)
    if path.is_symlink():
        path = path.resolve()
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    temporary = None
    try:
        candidate = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        temporary = candidate
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            if mode is not None:
                os.fchmod(handle.fileno(), mode)
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        wrote(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


GITHUB_URL = re.compile(r"^https?://github\.com/([^/]+/[^/]+)/(?:issues|pull|discussions)/(\d+)(?:[/?#].*)?$")


def normalize_ref(ref):
    match = GITHUB_URL.match(ref.strip())
    return f"{match[1]}#{match[2]}" if match else ref


def split_ref(ref):
    repo, _, num = normalize_ref(ref).partition("#")
    if "/" not in repo or not num.isdigit():
        raise SystemExit(f"expected owner/repo#number, got {ref!r}")
    return repo, int(num)


def issue_number(ref, repo):
    text = str(ref or "").strip()
    match = re.fullmatch(r"#?([1-9]\d*)", text)
    if not match:
        match = re.fullmatch(rf"{re.escape(repo)}#([1-9]\d*)", text, re.I)
    if not match:
        match = re.fullmatch(rf"https://github\.com/{re.escape(repo)}/issues/([1-9]\d*)/?(?:#[\w-]+)?", text, re.I)
    if not match:
        raise ValueError(f"expected an issue number or issue URL in {repo}, got {ref!r}")
    return int(match[1])


def clone_dir(repo):
    return path_from_config("repos_dir") / repo.replace("/", "__")


class Item:
    """A unit of work: one directory holding item.json plus its evidence files."""

    def __init__(self, path):
        self.dir = pathlib.Path(path).resolve()
        self.meta_path = self.dir / "item.json"
        if not self.meta_path.exists():
            raise SystemExit(f"{self.meta_path} not found")
        self.meta = read_json(self.meta_path)

    def save(self):
        write_json(self.meta_path, self.meta)

    def file(self, name):
        return self.dir / name

    @property
    def schema(self):
        return int(self.meta.get("schema", 1))

    @property
    def clone(self):
        return pathlib.Path(self.meta.get("clone") or clone_dir(self.meta["repo"])).expanduser()

    @property
    def base_ref(self):
        """The ref this item's own diff is measured against: the branch it is stacked on, else the upstream base."""
        return self.meta.get("stacked_on") or f"origin/{self.meta.get('base', 'main')}"

    def head_sha(self):
        from factory.core.clones import released

        branch = self.meta["branch"]
        exists = self.clone.exists() and run(
            ["git", "-C", str(self.clone), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], check=False,
        ).returncode == 0
        if not exists:
            record = released(self)
            if record and record.get("head"):
                return record["head"]
        return git(self.clone, "rev-parse", branch)

    def merge_base(self):
        from factory.core.clones import released

        branch = self.meta["branch"]
        exists = self.clone.exists() and run(
            ["git", "-C", str(self.clone), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], check=False,
        ).returncode == 0
        if not exists:
            record = released(self)
            if record and record.get("base"):
                return record["base"]
            raise CommandError(f"item branch is unavailable; run bin/factory clone ensure --item {self.dir}")
        return git(self.clone, "merge-base", self.base_ref, branch)


def global_hooks_drift():
    """Files in the machine's global hooks directory that differ from the recorded baseline (L-035)."""
    import hashlib

    baseline = CONFIG.get("global_hooks_baseline") or {}
    path = run(["git", "config", "--global", "--get", "core.hooksPath"], check=False).stdout.strip()
    if not baseline or not path:
        return []
    folder = pathlib.Path(path).expanduser()
    drift = []
    for name, digest in baseline.items():
        f = folder / name
        if not f.is_file() or hashlib.sha256(f.read_bytes()).hexdigest() != digest:
            drift.append(name)
    return drift


def local_hooks_overrides():
    """Clones whose own config points core.hooksPath away from the machine's hooks, e.g. after a
    husky or lefthook install that ran without HUSKY=0 LEFTHOOK=0 (L-035)."""
    candidates = list(path_from_config("repos_dir").glob("*/.git")) + list((ROOT / "workspace").glob("*/*/.git"))
    seen, found = set(), []
    for dotgit in candidates:
        clone = dotgit.parent
        common = run(["git", "-C", str(clone), "rev-parse", "--git-common-dir"], check=False).stdout.strip()
        common = str((clone / common).resolve()) if common else str(clone)
        if common in seen:
            continue
        seen.add(common)
        value = run(["git", "-C", str(clone), "config", "--local", "--get", "core.hooksPath"], check=False).stdout.strip()
        if value:
            found.append((clone, value))
    return found

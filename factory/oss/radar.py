"""Watch GitHub between runs at next to no cost, so work starts when something happens and not at the next slot.

The owner's limits (2026-12-22): a pull request within two hours of discovery, a maintainer's message picked up within
fifteen minutes and answered within the hour. `bin/factory radar` runs every few minutes from the scheduler and makes no
model call. Each tick does three things with GitHub's search quota, which nothing else here depends on:

  1. asks which threads involving us changed, and reads only those (plus running CI and a few of the oldest reads);
  2. lists issues opened in the watched lanes since the last tick and drops the ones that are plainly not for us;
  3. reports what the feedback and express runs would find to do, for the scheduler to start them.
"""
import contextlib
import datetime as dt
import fcntl
import json
import os
import pathlib
import re
import sys
from urllib.parse import quote

from factory.core import ledger
from factory.core.repos import canonical
from factory.oss import followup, lanes, plan, qualify
from factory.util import (CONFIG, GH_READ_TIMEOUT, GITHUB_URL, ROOT, CommandError, gh_json, github_paused_until, iso, now, parse_iso,
                          rate_limit_snapshot, read_json, write_json)

STATE_ENV = "FACTORY_RADAR_STATE"
# GitHub's search index trails the site by seconds to a few minutes; reading the overlap again costs nothing.
OVERLAP = dt.timedelta(minutes=10)
# Without a cursor this recent, the changed-thread search could miss a page of history: read everything once instead.
CURSOR_MAX_AGE = dt.timedelta(hours=24)
SEARCH_PAGES = 3
SEARCH_REPOS = 10
# Every thread is still read once a day, a few per tick, for what a changed-thread search cannot see: a base branch that
# now conflicts, a resolved thread, a discussion.
STALE_AFTER = dt.timedelta(hours=24)
STALE_PER_TICK = 6
# The owner's limits (2026-12-22): discovery to PR, a person's message to work started, and to our answer.
PR_WITHIN, PICKUP_WITHIN, ANSWER_WITHIN = dt.timedelta(hours=2), dt.timedelta(minutes=15), dt.timedelta(hours=1)
CI_FIRST, CI_LAST = dt.timedelta(minutes=5), dt.timedelta(hours=6)
FRESH_KEPT = dt.timedelta(days=3)
TRIAGE_BATCH = 12  # what one short model call answers in time; the rest waits for the next pass, newest first
# The express run owns a new issue's item this long after discovery; then the contribution run may take it over.
EXPRESS_HOURS = 6
# Bots and CI often report in bursts after a push, so their findings wait for one run instead of starting several.
SETTLE = dt.timedelta(minutes=20)
BODY_KEPT = 1500
WANTED = re.compile(r"help.?wanted|good.?first|contributions?.?welcome|accepting", re.I)
CLAIM_LOOKS = 50  # issues asked about in one query, which costs one GraphQL point
GONE = "no longer there"
CLAIM_FIELDS = ("state assignees(first:5){nodes{login}} "
                "closedByPullRequestsReferences(first:5,includeClosedPrs:true){nodes{number state author{login}}}")
NOT_OURS = re.compile(r"question|discussion|duplicate|invalid|wont.?fix|stale|needs?.?(?:repro|info|more)|awaiting.?(?:repro|info)|spam|release", re.I)
FEEDBACK_WAKES = {"ci-triage", "bot-triage", "stale-head", "proposal-reply"}
ITEM_WAKES = {"coordinator-review", "ship", "takeover", "propose", "mail-request"}
# An express item that no worker holds and that lacks a file was cut off in the middle; elsewhere it waits for a timed run.
EXPRESS_WAKES = ITEM_WAKES | {"held", "repair"}
DISCUSSIONS = ("query($q:String!){search(type:DISCUSSION,first:50,query:$q){nodes{... on Discussion{number updatedAt "
               "repository{nameWithOwner}}}}}")


def state_path():
    return pathlib.Path(os.environ.get(STATE_ENV) or ROOT / "workspace" / "state" / "radar.json")


def load_state():
    try:
        data = read_json(state_path(), {})
    except (OSError, ValueError):
        # Machine-local cursors only: losing them costs one full read, never a missed thread.
        return {}
    return data if isinstance(data, dict) else {}


@contextlib.contextmanager
def locked(wait=True):
    """One reader at a time: a shift's own refresh waits for a running tick, a tick never waits for a shift."""
    path = state_path().with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


def save_state(state):
    state_path().parent.mkdir(parents=True, exist_ok=True)
    write_json(state_path(), state)


def _moment(text):
    try:
        return parse_iso(text)
    except (AttributeError, TypeError, ValueError):
        return None


def search(query, sort, newest=False):
    """Matching issues and pull requests, newest first. When GitHub holds more than this reads, it raises, or with
    `newest` returns the ones it read."""
    found = []
    for page in range(1, SEARCH_PAGES + 1):
        data = gh_json("api", f"search/issues?q={quote(query)}&sort={sort}&order=desc&per_page=100&page={page}", timeout=GH_READ_TIMEOUT)
        if not isinstance(data, dict) or not isinstance(data.get("items"), list) or data.get("incomplete_results"):
            raise ValueError("GitHub returned an incomplete search result")
        found += data["items"]
        if len(found) >= data.get("total_count", 0) or len(data["items"]) < 100:
            return found
    if newest:
        return found
    raise ValueError(f"more than {SEARCH_PAGES * 100} results for one search window")


def thread_key(url):
    """(owner/repo, number) of a GitHub thread URL, whatever the repository is called now."""
    match = GITHUB_URL.match(url or "")
    return (canonical(match[1]).lower(), int(match[2])) if match else None


def changed_threads(since):
    """{(repo, number): last update} of the threads involving us that changed after `since`."""
    items = search(f"involves:{CONFIG['github_user']} updated:>={since.astimezone(dt.timezone.utc):%Y-%m-%dT%H:%M:%SZ}", "updated")
    return {thread_key(item["html_url"]): _moment(item["updated_at"]) for item in items if thread_key(item.get("html_url"))}


def changed_discussions(since):
    """The same for discussions, which the issue search never returns. One point of GraphQL quota for all of them."""
    query = f"involves:{CONFIG['github_user']} updated:>={since.astimezone(dt.timezone.utc):%Y-%m-%dT%H:%M:%SZ} sort:updated-desc"
    data = gh_json("api", "graphql", "-f", f"query={DISCUSSIONS}", "-f", f"q={query}", timeout=GH_READ_TIMEOUT)
    return {(canonical(node["repository"]["nameWithOwner"]).lower(), node["number"]): _moment(node["updatedAt"])
            for node in data["data"]["search"]["nodes"] if node}


def ci_due(row, seen, at):
    """Whether an open PR's CI result is worth another read: soon after a push, then less and less often. A finished
    check changes no thread's update time, so the search above never reports it."""
    checks = row.get("checks")
    submitted, read = _moment(row.get("submitted_at")), _moment(row.get("last_check"))
    waiting = bool((checks or {}).get("pending")) or (not (checks or {}).get("total") and submitted and at - submitted < CURSOR_MAX_AGE)
    if row.get("status") in ledger.DONE or not waiting:
        seen.pop(row["url"], None)
        return False
    entry = seen.get(row["url"])
    if not isinstance(entry, dict) or entry.get("head") != row.get("head_sha") or not _moment(entry.get("since")):
        entry = seen[row["url"]] = {"head": row.get("head_sha"), "since": iso(at)}
    pause = min(max((at - _moment(entry["since"])) / 4, CI_FIRST), CI_LAST)
    return read is None or at - read >= pause


def due(at, state, rows, watches, reads, changed, stale):
    """The PR and issue URLs to read now: changed since we read them, still owed from a failed read, running CI, and the
    `stale` oldest reads (None: all of them)."""
    retry = set(state.get("retry") or [])
    ci = state.setdefault("ci", {})
    chosen, old = set(), []

    def consider(url, read):
        update = changed.get(thread_key(url))
        if url in retry or read is None or (update and update > read):
            chosen.add(url)
        elif at - read >= STALE_AFTER:
            old.append((read, url))

    for row in rows:
        read = _moment(row.get("last_check"))
        if row.get("status") in ledger.DONE:
            update = changed.get(thread_key(row["url"]))
            if update and read and update > read and row["status"] == "closed":
                chosen.add(row["url"])  # reopened, or a maintainer explained the close
            continue
        consider(row["url"], read)
        if ci_due(row, ci, at):
            chosen.add(row["url"])
    for watch in watches:
        consider(watch[2]["url"], reads.get(watch[2]["url"]))
    old.sort()
    chosen.update(url for _, url in (old if stale is None else old[:stale]))
    return chosen


def saved_reads():
    """When each waiting issue was last read completely, from the saved follow-up events."""
    reads = {}
    for line in ledger.event_lines(ledger.events_path()):
        if '"issue-read"' not in line:
            continue
        entry = json.loads(line)
        at = _moment(entry.get("at"))
        if entry.get("kind") == "issue-read" and at and at > reads.get(entry["url"], dt.datetime.min.replace(tzinfo=dt.timezone.utc)):
            reads[entry["url"]] = at
    return reads


def refresh(progress=None, full=False, stale=None, state=None):
    """Bring the saved observations up to date by reading only what changed; `full`, or a lost cursor, reads everything.
    Returns {"mode", "read", "failed"}. A thread whose read fails stays owed and is read again on the next refresh."""
    own = state is None
    state = load_state() if own else state
    at = now()
    cursor = _moment(state.get("threads_cursor"))
    if full or cursor is None or at - cursor > CURSOR_MAX_AGE:
        tell = progress or (lambda message: None)
        tell("checking PR observations")
        followup.run(progress=progress)
        tell("checking waiting issues")
        followup.waiting_issues(progress=progress)
        state.update(threads_cursor=iso(at), discussions_cursor=iso(at), retry=[])
        report = {"mode": "full", "read": None, "failed": []}
    else:
        # The sweep never reads PRs in abandoned repositories, so they would stay the oldest and take every spare read.
        abandoned = followup.abandoned_upstream_repos()
        rows = [row for row in ledger.load() if row["repo"].lower() not in abandoned]
        watches, _ = followup.issue_watches()
        changed = changed_threads(cursor - OVERLAP)
        if any(watch[2].get("discussion") for watch in watches):
            since = _moment(state.get("discussions_cursor")) or at - CURSOR_MAX_AGE
            try:
                changed |= changed_discussions(since - OVERLAP)
                state["discussions_cursor"] = iso(at)
            except (CommandError, KeyError, TypeError, ValueError):
                pass  # GraphQL is often the scarcer quota: the cursor stays, so the next pass asks for the same span
        chosen = due(at, state, rows, watches, saved_reads(), changed, stale)
        report = {"mode": "changed", "read": len(chosen), "failed": []}
        if chosen:
            pulls = {row["url"] for row in rows} & chosen
            if pulls:
                followup.run(progress=progress, only=pulls)
            if chosen - pulls:
                # run() starts a new event list, so without one the issue reads would repeat the last sweep's events.
                if not pulls:
                    followup.run(progress=progress, only=set())
                followup.waiting_issues(progress=progress, only=chosen - pulls)
            read_after = {row["url"]: _moment(row.get("last_check")) for row in ledger.load()} | saved_reads()
            done = {row["url"] for row in rows if row.get("status") in ledger.DONE}
            floor = at.replace(microsecond=0)
            report["failed"] = sorted(url for url in chosen - done if not (read_after.get(url) and read_after[url] >= floor))
        state.update(threads_cursor=iso(at), retry=report["failed"])
    if own:
        save_state(state)
    return report


def skip_reason(issue, me):
    """Why a new issue is plainly not for us, or None: everything else goes to a scout. Issues maintainers file stay in,
    since outsiders win a quarter of those a month (2026-12-22, 5 of the 19 newest in the evaluation's answer set)."""
    user = issue.get("user") or {}
    labels = " ".join(label.get("name") or "" for label in issue.get("labels") or [])
    if (user.get("login") or "").lower() == me:
        return "ours"
    if user.get("type") == "Bot":
        return "filed by a bot"
    if issue.get("state") != "open":
        return "already closed"
    if issue.get("assignees"):
        return "assigned"
    if issue.get("locked"):
        return "locked"
    if NOT_OURS.search(labels) and not WANTED.search(labels):
        return f"labelled {labels}"
    if len((issue.get("body") or "").strip()) < 80:
        return "no description to work from"
    offer = qualify.contribution_intent(issue["body"])  # the rule every scout applies first
    return f"its author offers the fix: {offer[:160]}" if offer else None


def watched_repositories(rows):
    """Lanes a new issue may be taken from now, by the same tests a scout is held to: {repo: None or why not}."""
    grouped = plan.by_repo(rows)
    depth = lanes.order("depth")
    standing = {repo: plan.lane_standing(repo, grouped.get(repo.lower(), []))["reasons"] for repo in depth}
    active = sum(1 for reasons in standing.values() if not reasons)
    room, _ = plan.exploration(active, 0)
    for repo in lanes.order("explore") if room is None or room > 0 else []:
        standing[repo] = plan.lane_standing(repo, grouped.get(repo.lower(), []))["reasons"]
    return {repo: "; ".join(reasons) or None for repo, reasons in standing.items()}


def fresh_key(repo, number):
    from factory.core.nextaction import identifier

    return identifier("fresh", f"{canonical(repo).lower()}#{number}", {})


def new_issue_queries(repositories, since):
    """Search queries for the issues opened there since then, a few repositories at a time."""
    opened = f"created:>={since.astimezone(dt.timezone.utc):%Y-%m-%dT%H:%M:%SZ}"
    for start in range(0, len(repositories), SEARCH_REPOS):
        names = " ".join(f"repo:{repo}" for repo in repositories[start:start + SEARCH_REPOS])
        yield f"{names} is:issue {opened}"


def find_fresh(at, state, rows):
    """Add issues opened since the last tick to state["fresh"], each with the moment we found it, and return them."""
    cursor = _moment(state.get("issues_cursor"))
    day_ago = at - CURSOR_MAX_AGE
    since = max((cursor or at - dt.timedelta(minutes=50)) - OVERLAP, day_ago)
    known = {entry["key"] for entry in state.setdefault("fresh", [])}
    standing = watched_repositories(rows)
    open_lanes = sorted(repo for repo, reason in standing.items() if not reason)
    # A lane that was closed until now is asked for its last day: the cursor moved on while nobody looked there.
    before = set(state.get("issue_lanes", open_lanes))
    queries = [*new_issue_queries([repo for repo in open_lanes if repo in before], since),
               *new_issue_queries([repo for repo in open_lanes if repo not in before], day_ago)]
    me, added = CONFIG["github_user"].lower(), []
    for query in queries:
        for issue in search(query, "created", newest=True):
            repo, number = thread_key(issue["html_url"])
            key = fresh_key(repo, number)
            if key in known:
                continue
            known.add(key)
            reason = skip_reason(issue, me)
            entry = {"key": key, "repo": next((name for name in open_lanes if name.lower() == repo), repo), "number": number,
                     "url": issue["html_url"], "title": issue.get("title") or "", "by": (issue.get("user") or {}).get("login"),
                     "association": issue.get("author_association"), "labels": [label.get("name") for label in issue.get("labels") or []],
                     "opened_at": issue["created_at"], "seen_at": iso(at), "status": "skip" if reason else "new", "why": reason}
            if not reason:
                entry["body"] = (issue.get("body") or "")[:BODY_KEPT]
            added.append(entry)
    state["fresh"] += added
    state.update(issues_cursor=iso(at), issue_lanes=open_lanes)
    return added


def claimed(issue, me):
    """Who has this issue already, or None. A PR that was closed without merging leaves it free."""
    if issue["state"] != "OPEN":
        return "closed"
    assigned = [user["login"] for user in issue["assignees"]["nodes"] if user["login"].lower() != me]
    if assigned:
        return "assigned to " + ", ".join(assigned)
    for pr in issue["closedByPullRequestsReferences"]["nodes"]:
        author = (pr["author"] or {}).get("login") or "a deleted account"
        if pr["state"] != "CLOSED" and author.lower() != me:
            return f"PR #{pr['number']} by {author} closes it"
    return None


def read_claims(entries):
    """{key: who has it, or None} for these issues, read in one query."""
    fields = []
    for index, entry in enumerate(entries):
        owner, name = entry["repo"].split("/")
        fields.append(f"i{index}:repository(owner:{json.dumps(owner)},name:{json.dumps(name)})"
                      f"{{issue(number:{int(entry['number'])}){{{CLAIM_FIELDS}}}}}")
    try:
        data = gh_json("api", "graphql", "-f", "query=query{" + " ".join(fields) + "}", timeout=GH_READ_TIMEOUT)["data"]
    except CommandError as error:
        if "could not resolve" not in str(error).lower():
            raise
        # One deleted or moved issue fails the whole query: find it, so that the next pass asks without it.
        if len(entries) == 1:
            return {entries[0]["key"]: GONE}
        half = len(entries) // 2
        return {**read_claims(entries[:half]), **read_claims(entries[half:])}
    me = CONFIG["github_user"].lower()
    return {entry["key"]: claimed(data[f"i{index}"]["issue"], me) for index, entry in enumerate(entries)}


def mark_taken(at, state):
    """Note on each new or chosen issue who has it by now, so that no worker is spent on finding out. On the first day
    seven of the nine chosen issues got a PR from their own reporter, five of them within seven minutes. A claim that
    goes away, like the PR of a deleted account, gives the issue back."""
    waiting = [entry for entry in state["fresh"] if entry["status"] in {"new", "go"} and entry.get("taken") != GONE]
    asking = sorted(waiting, key=lambda entry: entry["opened_at"], reverse=True)[:CLAIM_LOOKS]
    if not asking:
        return []
    claims = read_claims(asking)
    for entry in asking:
        claim = claims[entry["key"]]
        if claim:
            entry["taken"] = claim
            entry.setdefault("taken_at", iso(at))
        else:
            entry.pop("taken", None)
            entry.pop("taken_at", None)
    return [key for key, claim in claims.items() if claim]


def prune(at, state):
    state["fresh"] = [entry for entry in state.get("fresh") or [] if at - parse_iso(entry["seen_at"]) < FRESH_KEPT]


def to_triage(at, state):
    """The new issues to ask the model about in this pass. After two unusable answers an issue is asked about alone, so
    that one bad text cannot hold up the others, and one still open after two hours is left to the timed scouts."""
    waiting = []
    for entry in state["fresh"]:
        if entry["status"] == "new" and at - parse_iso(entry["seen_at"]) >= PR_WITHIN:
            entry.update(status="skip", why=entry.get("taken") or "no usable triage answer in two hours")
            entry.pop("body", None)
        elif entry["status"] == "new" and not entry.get("taken"):
            waiting.append(entry)
    waiting.sort(key=lambda entry: entry.get("opened_at") or "", reverse=True)
    batch = [entry for entry in waiting if entry.get("asked", 0) < 2][:TRIAGE_BATCH]
    if not batch:
        batch = sorted(waiting, key=lambda entry: entry["asked"])[:1]
    for entry in batch:
        entry["asked"] = entry.get("asked", 0) + 1
    return batch


def decide(decisions, at=None):
    """Record the triage of new issues: {key: {"go": bool, "why": text}}. Unknown or settled keys are ignored."""
    with locked():
        state = load_state()
        changed = []
        for entry in state.get("fresh") or []:
            verdict = decisions.get(entry["key"])
            if entry["status"] == "new" and isinstance(verdict, dict):
                entry.update(status="go" if verdict.get("go") else "skip", why=str(verdict.get("why") or "")[:300], triaged_at=iso(at or now()))
                entry.pop("body", None)
                changed.append(entry["key"])
        save_state(state)
    return changed


def express_issues(at=None, late=False):
    """{(repo, number): entry} of the new issues an express run owns now: chosen, and found within EXPRESS_HOURS. With
    `late`, the chosen ones past that instead, which the timed scouts look at."""
    at = at or now()
    return {(canonical(entry["repo"]).lower(), entry["number"]): entry for entry in load_state().get("fresh") or []
            if entry.get("status") == "go" and (at - parse_iso(entry["seen_at"]) >= dt.timedelta(hours=EXPRESS_HOURS)) == late}


def discovered_at(repo, number):
    """When the radar first saw this issue, or None: an item made from it counts its two hours from then."""
    wanted = (canonical(repo).lower(), number)
    return next((entry["seen_at"] for entry in load_state().get("fresh") or []
                 if (canonical(entry["repo"]).lower(), entry["number"]) == wanted), None)


def owed(at):
    """What a run of each scope would find to do now, from saved state: {scope: [{"key", "kind", "target", "people"}]}.
    Work a live worker holds is left out, and housekeeping or scouting for older candidates never starts a run."""
    from factory.core import leases, nextaction

    with nextaction.in_every_scope():
        pending = nextaction.actions(observe=False, include_release=False)
    holders, fresh = leases.status(at)["holders"], express_issues(at)

    def scope_of(target):
        meta = nextaction.saved_meta(target)
        if meta is None or meta.get("pr_url"):
            return "feedback"
        return "express" if nextaction.issue_key(meta) in fresh else "contribution"

    def cut_off(entry):
        """An express item left unfinished by a worker that is gone."""
        if entry["kind"] not in EXPRESS_WAKES or scope_of(entry["target"]) != "express":
            return False
        return not nextaction.lease_holder({"repo": nextaction.saved_meta(entry["target"])["repo"], "item": entry["target"]}, holders)

    found = {"feedback": [], "express": [], "contribution": []}
    for entry in pending:
        for task in nextaction.wave_tasks(entry):
            new = task["key"].startswith("fresh-")
            if (task.get("item") or new) and not nextaction.lease_holder(task, holders):
                found["express" if new else scope_of(task["item"])].append(
                    {"key": task["key"], "kind": task["role"], "target": task.get("item") or task["repo"],
                     "people": bool(task.get("people"))})
        if entry["kind"] in FEEDBACK_WAKES:
            found["feedback"].append({"key": entry["id"], "kind": entry["kind"], "target": entry["target"], "people": entry["kind"] == "proposal-reply"})
        elif entry["kind"] in ITEM_WAKES or cut_off(entry):
            found[scope_of(entry["target"])].append({"key": entry["id"], "kind": entry["kind"], "target": entry["target"], "people": bool(entry.get("people"))})
        elif entry["kind"] == "issue-confirmed":
            found["contribution"].append({"key": entry["id"], "kind": entry["kind"], "target": entry["target"], "people": True})
    return found


def ripe(at, state, scope, found):
    """The owed work that should start a run now. A person's message counts at once; bots and CI wait SETTLE from when
    they were first seen, so that one run answers the whole burst."""
    seen = state.setdefault("owed", {}).get(scope) or {}
    seen = {entry["key"]: seen.get(entry["key"]) or iso(at) for entry in found}
    state["owed"][scope] = seen
    first = {entry["key"]: parse_iso(seen[entry["key"]]) for entry in found}
    if scope != "feedback":
        return found
    ready = [entry for entry in found if entry["people"] or at - first[entry["key"]] >= SETTLE]
    return found if ready else []


def tick(progress=None):
    """One radar pass. Each part fails alone: a refused search never hides feedback that is already saved."""
    at, report = now(), {"ok": True, "at": iso(now()), "errors": []}
    with locked(wait=False) as mine:
        if not mine:
            return {**report, "skipped": "another refresh is running"}
        state = load_state()
        if not state.get("threads_cursor"):
            # The first tick, or one after the state was lost, asks for a day of changes instead of a full sweep; each
            # thread is then compared with its own last read, and what is older than a day is read as stale.
            if any(row.get("last_check") for row in ledger.load()):
                state["threads_cursor"] = iso(at - CURSOR_MAX_AGE + dt.timedelta(hours=1))
        for part, work in (("threads", lambda: refresh(progress, stale=stale_room(), state=state)),
                           ("issues", lambda: [entry["key"] for entry in find_fresh(at, state, ledger.load())]),
                           ("taken", lambda: mark_taken(at, state))):
            try:
                report[part] = work()
            except (CommandError, OSError, ValueError, KeyError, TypeError) as error:
                report["errors"].append(f"{part}: {' '.join(str(error).split())[:300]}")
        prune(at, state)
        report["triage"] = to_triage(at, state)
        save_state(state)
        try:
            report["owed"] = {scope: ripe(at, state, scope, found) for scope, found in owed(at).items()}
        except (CommandError, OSError, ValueError, KeyError, TypeError, SystemExit) as error:
            report["owed"] = {}
            report["errors"].append(f"owed: {' '.join(str(error).split())[:300]}")
        save_state(state)
    report["ok"] = not report["errors"]
    return report


def stale_room():
    """How many old reads this tick may add: none while GraphQL is paused or down to what running work needs. The
    snapshot it saves is also what holds contribution work back in time (util.reserve_until): without a recent one the
    reserve for messages and new issues only worked after GitHub had refused somebody."""
    snapshot = rate_limit_snapshot(real_reads=True)
    if snapshot is None or github_paused_until("graphql"):
        return 0
    left = (snapshot["resources"].get("graphql") or {}).get("remaining") or 0
    return STALE_PER_TICK if left > 2000 else 0


def cmd_radar(args):
    if args.decide:
        data = json.load(sys.stdin)
        if not isinstance(data, dict):
            raise SystemExit("--decide reads a JSON object {key: {\"go\": bool, \"why\": text}} from standard input")
        print(json.dumps({"ok": True, "decided": decide(data)}))
        return 0
    report = tick(progress=lambda message: print("radar: " + message, file=sys.stderr, flush=True))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def register(sub):
    parser = sub.add_parser("radar", help="read what changed on GitHub since the last pass and list new issues; no model calls, no writes to GitHub")
    parser.add_argument("--decide", action="store_true", help="record triage decisions for new issues from standard input")
    parser.set_defaults(fn=cmd_radar)

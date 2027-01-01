"""Where a shift starts: which items can move now, which repos have room, and how our merged
work ranks in the repos that took it.

`run` reads only local files and clones. `influence` makes read-only GitHub calls and, with
record=True, appends one line to ledger/influence.jsonl. Anything that cannot be checked is
reported with the reason, never counted as passing.
"""
import datetime as dt
import json
import statistics

from factory.core import clones, closing, gate, ledger, provenance, review as protocol, reviewrun, verdicts
from factory.core.repos import canonical
from factory.oss import records
from factory.util import CONFIG, ROOT, CommandError, GH_READ_TIMEOUT, Item, gh_json, iso, now, parse_iso, path_from_config, read_json

PARKED = {"parked", "blocked"}
INACTIVE = PARKED | {"dropped", "closed", "abandoned", "merged"}
CONTRIBUTOR_PAGES = 5
PAGE_SIZE = 100


def rel(path):
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def ledger_rows():
    try:
        rows = ledger.load()
    except (OSError, ValueError) as error:
        raise SystemExit(f"ledger {path_from_config('ledger_file')} is unreadable ({error}); repair it before planning") from None
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise SystemExit(f"ledger {path_from_config('ledger_file')} is not a list of PR rows; repair it before planning")
    return rows


def validate(item, part):
    try:
        return getattr(protocol, f"validate_{part}")(item)
    except (OSError, ValueError) as error:
        raise verdicts.EvidenceError(f"{protocol.PARTS[part]}: {error}; repair the evidence and re-review") from None


def classify(item):
    """(bucket, entry) for one item; unreadable evidence does not stop the other items."""
    entry = {"item": rel(item.dir), "repo": item.meta.get("repo"), "status": item.meta.get("status")}
    try:
        return _classify(item, entry)
    except verdicts.EvidenceError as error:
        return "errors", {**entry, "error": str(error)}


def _classify(item, entry):
    meta = item.meta
    if item.schema >= 2:
        problems = validate(item, "demand")
        if problems:
            return "held", {**entry, "reasons": problems}
        if read_json(item.file("demand.json"))["decision"] == "drop":
            return "held", {**entry, "reasons": ["the scout dropped this candidate: set status to dropped in item.json with the reason"]}
        if not item.file("value-review.json").exists():
            return "needs_value_review", entry
        unrecorded = reviewrun.missing(item, "value")
        if unrecorded and (verdicts.read_self_review(item) or {}).get("verdict") != "ship":
            return "needs_value_review", {**entry, "reasons": [unrecorded]}
        problems = [unrecorded] if unrecorded else validate(item, "value")
        if problems:
            return "held", {**entry, "reasons": problems}
        value = read_json(item.file("value-review.json"))
        if type(value.get("complete", True)) is not bool:
            return "held", {**entry, "reasons": ["Add value-review.complete as true or false."]}
        if value.get("complete") is False:
            return "held", {**entry, "reasons": ["Finish value-review.json and set complete to true before continuing."]}
        if value["verdict"] == "drop":
            return "held", {**entry, "reasons": ["the value review says drop: set status to dropped in item.json and copy its reason"]}
        if value["verdict"] == "propose":
            if (verdicts.markdown_text(item.file("proposal.md")) or "").strip():
                return "proposal_ready", {**entry, "verdict": "propose"}
            return "held", {**entry, "reasons": ["write proposal.md as the value-review card describes"]}
        if not item.file("verify.md").exists():
            return "needs_implementation", entry
        if not meta.get("pr_url"):
            self_review = verdicts.read_self_review(item) or {}
            if self_review.get("verdict") != "ship":
                return "needs_implementation", entry
    else:
        try:
            review = verdicts.read_review(item)
        except (OSError, UnicodeError) as error:
            raise verdicts.EvidenceError(f"review.md cannot be read ({error}); restore readable Markdown and re-review") from None
    try:
        clone = item.clone
    except KeyError:
        return "errors", {**entry, "error": "item.json names neither clone nor repo"}
    if not clone.is_dir() and clones.released(item) is None:
        return "missing_clone", {**entry, "clone": str(clone)}
    if item.schema >= 2:
        try:
            if item.head_sha() == item.merge_base():
                return "needs_implementation", entry
        except (CommandError, OSError, KeyError) as error:
            return "errors", {**entry, "error": f"cannot compare branch with base: {error}; restore the item branch and base ref"}
        review = verdicts.read_review(item)
        verdicts.read_coordinator(item)
    if review is None:
        waits = closing.hold(item)
        return ("held", {**entry, "reasons": waits}) if waits else ("unreviewed", entry)
    try:
        head = item.head_sha()
    except (CommandError, KeyError) as error:
        return "errors", {**entry, "error": f"branch head unknown: {error}"}
    reviewed = review["head"]
    entry.update(verdict=review["verdict"], reviewed=reviewed, head=head)
    if item.schema >= 2:
        problems = validate(item, "review")
        moved = (bool(reviewed) and not verdicts.bound(item, head, reviewed) or
                 bool(review["pr_sha256"]) and review["pr_sha256"] != verdicts.pr_text_sha256(item))
        unrecorded = reviewrun.missing(item)
        if moved or unrecorded and reviewed:
            waits = closing.hold(item)
            if waits:
                return "held", {**entry, "reasons": waits}
            return "stale_reviews", {**entry, "reasons": problems + [unrecorded] * bool(unrecorded)}
        why = reviewrun.problem(item)
        if why:
            problems.append(why)
        if problems:
            return "held", {**entry, "reasons": problems}
    if not reviewed:
        field = "head field" if item.schema >= 2 else "head: line"
        target = rel(item.dir)
        repair = (f"if it reviewed the current head, bind it with bin/factory review stamp --item {target} review --head <head>; "
                  f"if it reviewed an earlier head, archive it with bin/factory review round --item {target} and let next request a fresh review")
        return "held", {**entry, "reasons": [f"{review['source']} has no {field}, so it is bound to no commit; {repair}"]}
    if not verdicts.bound(item, head, reviewed):
        return "stale_reviews", entry
    if entry["verdict"] == "fix-needed" and item.schema >= 2 and closing.ready(item):
        return "stale_reviews", {**entry, "reasons": ["every finding has an outcome that holds: the closing review judges them"]}
    if entry["verdict"] == "fix-needed":
        suffix = "json" if item.schema >= 2 else "md"
        return "fix_round", {**entry, "review": rel(item.file(review["source"])),
                             "review_rounds": len(list(item.dir.glob(f"review-round*.{suffix}")))}
    reasons = [] if entry["verdict"] == "ship" else [f"review verdict is {entry['verdict'] or 'missing'}"]
    self_review = (verdicts.read_self_review(item) or {}).get("verdict")
    if self_review != "ship":
        reasons.append(f"verify.md verdict is {self_review or 'missing'}")
    if item.schema >= 2:
        reasons.extend(validate(item, "demand"))
    else:
        missing = gate.user_impact_missing(item.file("verify.md"))
        if missing:
            reasons.append(f"verify.md lacks {' and '.join(missing)}")
    if reasons:
        return "held", {**entry, "reasons": reasons}
    if item.schema >= 2:
        problems = validate(item, "coordinator")
        if problems:
            return "needs_coordinator_review", {**entry, "reasons": problems}
    rep = gate.Report()
    gate.coordinator_check(item, rep, head)
    if not rep.ok:
        return "needs_coordinator_review", {**entry, "reasons": [r["detail"] for r in rep.rows if not r["ok"]]}
    author = provenance.not_ours(item)
    if author:
        return "held", {**entry, "reasons": [f"{author}: {provenance.REWORK}"]}
    return "ship_ready", entry


# Statuses that say a maintainer has not answered the PR yet, and those that say one has.
UNANSWERED = ("silent", "community-review")
ANSWERED = ("in-review", "changes-requested")


def maintainer_answered(row):
    """Whether followup saw a maintainer answer on this PR, by its recorded responses or its review status."""
    return bool((row.get("responded") or {}).get("maintainer")) or row.get("status") in ANSWERED


def answered_since(row, oldest):
    """Whether a maintainer acted on this PR at or after oldest: a merge or close then, or an answer recorded then.
    An answer whose time followup has not recorded yet counts, since the history cannot rule it out, and so does a
    close, because the ledger does not record who closed the PR."""
    for status, field in (("merged", "merged_at"), ("closed", "closed_at")):
        if row.get("status") == status:
            return bool(row.get(field)) and parse_iso(row[field]) >= oldest
    if row.get("status") in ledger.DONE or not maintainer_answered(row):
        return False
    when = row.get("maintainer_answered_at")
    return not when or parse_iso(when) >= oldest


def unresponsive(rows, at=None):
    """Why maintainers have long left our work in this repository unanswered; empty when the history is not enough.

    There is no count cap and no short wait (owner, 2026-11-22). A repository stops only when at least
    unresponsive_min_prs of our PRs there have waited unresponsive_days or more with no maintainer response, and no
    maintainer has acted on any of our PRs there since the oldest of them was opened (see answered_since). Fewer such
    PRs, or any such action, is not enough history to stop it."""
    limits = CONFIG["limits"]
    days, least = limits.get("unresponsive_days", 30), limits.get("unresponsive_min_prs", 3)
    at = at or now()
    waiting = []
    for r in rows:
        if r.get("status") in UNANSWERED and not maintainer_answered(r) and r.get("submitted_at"):
            age = (at - parse_iso(r["submitted_at"])).total_seconds() / 86400
            if age >= days:
                waiting.append((parse_iso(r["submitted_at"]), age, r))
    if len(waiting) < least:
        return []
    oldest = min(opened for opened, _, _ in waiting)
    if any(answered_since(r, oldest) for r in rows):
        return []
    waits = ", ".join(f"#{r.get('number')} ({age:.0f} days)" for _, age, r in sorted(waiting, key=lambda w: w[0]))
    return [f"{len(waiting)} of our PRs ({waits}) have had no maintainer response for {days}+ days, and none of our PRs "
            f"here has been answered since {oldest.date().isoformat()}"]


def pool_prs(rows):
    """Our PRs that take a place in the PR pool. An issue deserves at least one PR, so the PR that answers it takes none,
    whoever opened the issue (owner, 2026-12-23: 『一个issue至少对应一个pr，这个pr不应该占额度』). Another PR for the same
    issue does, while the first is open."""
    answered, found = set(), []
    for row in sorted(rows, key=lambda r: str(r.get("submitted_at") or "")):
        issue = row.get("issue")
        if not issue or issue in answered:
            found.append(row)
        elif row.get("status") not in ledger.DONE:
            answered.add(issue)
    return found


def first_contact(rows):
    """Why another PR must wait in a repository whose maintainers have never answered us (2026-11-30); None otherwise.

    Until a maintainer has merged or answered one of our PRs there, at most first_contact_open_prs of them may be
    open at once. One merge or one maintainer answer, on any PR of ours there, lifts the cap for good."""
    limit = CONFIG["limits"].get("first_contact_open_prs", 2)
    if any(r.get("status") == "merged" or maintainer_answered(r) for r in rows):
        return None
    waiting = [r for r in pool_prs(rows) if r.get("status") not in ledger.DONE]
    if len(waiting) < limit:
        return None
    return (f"{len(waiting)} of our PRs in {canonical(rows[0].get('repo'))} are open and no maintainer has answered any yet; "
            "wait for a response before opening another")


def window_events(rows, at, timeout):
    """Our PRs in one repository up to `at`: the sorted (time, kind, when the PR opened) events that move its window,
    the PRs still waiting for a first answer, and when we opened the newest one.

    A close uses last_check when closed_at is absent. An answer whose time was never recorded counts as in time. A PR
    outside the pool only shows that the maintainers answer and merge; its silence or its close costs nothing."""
    def past(value):
        when = parse_iso(value) if value else None
        return when if when and when <= at else None

    events, in_flight, newest = [], [], None
    pool = {id(row) for row in pool_prs(rows)}
    for r in rows:
        done = r.get("status") in ledger.DONE
        end = (r.get("merged_at") or r.get("closed_at") or r.get("last_check")) if done else None
        opened, ended = past(r.get("submitted_at")), past(end)
        if not opened or r.get("status") == "abandoned" or (done and not end):
            continue
        if ended and r["status"] == "merged":
            events += [(ended, "answered", opened), (ended, "merged", opened)]
        first, latest = past(r.get("maintainer_first_answered_at")), past(r.get("maintainer_answered_at"))
        events += [(when, "answered", opened) for when in (first, latest) if when]
        undated = maintainer_answered(r) and not (r.get("maintainer_first_answered_at") or r.get("maintainer_answered_at"))
        if undated:
            events.append((ended or at, "answered", opened))
        if id(r) not in pool:
            continue
        newest = max(newest or opened, opened)
        if ended and r["status"] != "merged":
            events.append((ended, "closed", opened))
        answered = first or latest or undated
        waited = min(filter(None, (first, ended)), default=at) - opened
        if waited >= timeout and (first or not answered):
            events.append((opened + timeout, "lost", opened))
        elif not answered and not ended:
            in_flight.append(r)
    return sorted(events), in_flight, newest


def open_window(rows, at=None):
    """How many unanswered PRs a repository that has answered us may hold at `at`, by TCP-style congestion control
    (owner, 2026-12-22); None before its first answer, which first_contact governs, or when no window is configured.

    A PR is in flight until a maintainer answers it, it ends, or repo_window_timeout_days pass, when it counts as lost.
    The window starts at repo_window_start; a merge adds one, up to repo_window_max; a close without merge halves it,
    and so do losses, once per timeout. When no maintainer answered anything of ours there since a lost PR opened, the
    repository is silent: the next PR is a single probe one timeout after our newest PR there, and that wait doubles
    with each further silent round, up to four timeouts, until a maintainer answers. A close alone is not an answer,
    since a bot or we may have closed it."""
    at, limits = at or now(), pool_limits("repo_window")
    if limits is None:
        return None
    events, in_flight, newest = window_events(rows, at, limits[2])
    if not any(kind == "answered" for _, kind, _ in events):
        return None
    window, retry_at = congestion(events, newest, *limits)
    return {"window": window, "in_flight": in_flight, "retry_at": retry_at}


def pool_limits(pool):
    """(start, max, timeout) of a pool from limits.<pool>_start, _max and _timeout_days; None when it is not configured."""
    window, most, days = (CONFIG["limits"].get(f"{pool}_{name}") for name in ("start", "max", "timeout_days"))
    return (window, most, dt.timedelta(days=days)) if window and most and days else None


def congestion(events, newest, window, most, timeout):
    """(window, when to send the next probe or None) after these (time, kind, when it was sent) events in time order."""
    def new_round(previous, when):
        return previous is None or when - previous >= timeout

    silent_rounds, last_answer, last_loss, last_silence = 0, None, None, None
    for when, kind, opened in events:
        if kind == "answered":
            last_answer, silent_rounds, last_silence = when, 0, None
        elif kind == "merged":
            window = min(most, window + 1)
        elif kind == "closed":
            window = (window + 1) // 2
        else:
            if new_round(last_loss, when):
                window, last_loss = (window + 1) // 2, when
            silent = last_answer is None or last_answer < opened
            if silent and new_round(last_silence, when):
                silent_rounds, last_silence = silent_rounds + 1, when
    return window, newest + timeout * min(2 ** (silent_rounds - 1), 4) if silent_rounds else None


def no_room(meta, rows, asked=None, at=None):
    """Why this item's PR must wait for room; None when it may go out. The PR that answers an issue never waits (pool_prs).
    Where ship first opens an issue of our own, the question pool has to have room for that issue. `asked` holds the
    repository's entries of proposals() when the caller has read them."""
    issue = meta.get("issue")
    if issue and not any(row.get("issue") == issue and row.get("status") not in ledger.DONE for row in rows):
        return None
    if not issue and meta.get("issue_first") == "issue":
        return question_held(meta["repo"]) if asked is None else proposals_full(meta["repo"], asked, at)
    return first_contact(rows) or window_full(rows, at)


def free_places(rows, at=None):
    """How many more PRs without an issue this repository can take now; None when nothing limits them."""
    state = open_window(rows, at)
    if state is None:
        if any(r.get("status") == "merged" or maintainer_answered(r) for r in rows):
            return None
        waiting = [r for r in pool_prs(rows) if r.get("status") not in ledger.DONE]
        return CONFIG["limits"].get("first_contact_open_prs", 2) - len(waiting)
    return 1 if state["retry_at"] else state["window"] - len(state["in_flight"])


def under_way(runs=None):
    """The unfinished changes without an issue, which will each need a place, as {repository in lower case: [{"item", "created_at",
    "asks"}]}. `asks` marks work that starts with a question or an issue of ours: that is the other pool."""
    found = {}
    for path in sorted((runs or path_from_config("runs_dir")).glob("*/*/item.json")):
        try:
            meta = read_json(path)
            if (meta.get("line", "oss") != "oss" or meta.get("issue") or meta.get("pr_url") or meta.get("proposal_url")
                    or meta.get("status") in INACTIVE or (read_json(path.with_name("qualify.json"), {}) or {}).get("verdict") == "skip"):
                continue
            asks = meta.get("issue_first") == "issue" or (read_json(path.with_name("demand.json"), {}) or {}).get("decision") == "propose"
            entry = {"item": rel(path.parent), "created_at": meta["created_at"], "asks": asks}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue  # an unreadable item is reported by run()
        found.setdefault((canonical(meta.get("repo")) or "").lower(), []).append(entry)
    return found


def no_place(meta, rows, others, asked=None, at=None):
    """Why no work on this change should begin; None when its PR will find room. Like no_room, but the unfinished changes begun
    before it (`others`, from under_way) keep the places they will need: until 2026-12-27 room was asked for when a change was
    finished, and 27 of 70 dropped items had been worked on for a window that was full."""
    full = no_room(meta, rows, asked, at)
    if full or meta.get("issue"):
        return full
    asks = meta.get("issue_first") == "issue"
    if asks:
        asked = proposals().get((canonical(meta["repo"]) or "").lower(), []) if asked is None else asked
        window, held, _ = question_window(asked, at) or (None, [], None)
        free = None if window is None else window - len(held)
    else:
        free = free_places(rows, at)
    begun = [entry["item"].rsplit("/", 1)[-1] for entry in others if entry["asks"] == asks]
    if free is None or len(begun) < free:
        return None
    return (f"unfinished {'questions' if asks else 'changes without an issue'} of ours in {canonical(meta['repo'])} ({', '.join(begun)}) take its last free "
            "places; finish or drop one of them first")


def window_full(rows, at=None):
    """Why another PR must wait in a repository that is slow to answer the ones already open; None otherwise."""
    at = at or now()
    state = open_window(rows, at)
    if state is None:
        return None
    waiting, repo = state["in_flight"], canonical(rows[0].get("repo"))
    if len(waiting) >= state["window"]:
        numbers = ", ".join(f"#{r.get('number')}" for r in sorted(waiting, key=lambda r: r["submitted_at"]))
        return (f"unanswered PRs of ours in {repo} ({numbers}) fill its window of {state['window']}; "
                f"open another once fewer than {state['window']} wait, and work in other repositories until then")
    if state["retry_at"] and at < state["retry_at"]:
        return (f"{repo} let our last PRs time out unanswered; send one probe PR on or after "
                f"{state['retry_at'].date().isoformat()}, or earlier once a maintainer answers")
    return None


def heard(*kinds):
    """When somebody wrote in a thread of ours, as {issue or discussion URL in lower case: sorted times}, from the events that
    were saved before the message store (2026-12-27) or that say something without words."""
    found = {}
    for line in ledger.event_lines(ledger.events_path()):
        if any(f'"{kind}"' in line for kind in kinds):
            event = json.loads(line)
            if event.get("kind") in kinds:
                said = (event.get("detail") or {}).get("created_at") or event["at"]
                found.setdefault(str(event.get("url")).lower(), []).append(parse_iso(said))
    return {url: sorted(times) for url, times in found.items()}


def with_messages(events, role):
    from factory.oss import messages

    found = messages.heard(role)
    return {url: sorted({*events.get(url, []), *found.get(url, [])}) for url in events.keys() | found.keys()}


def maintainer_replies():
    return with_messages(heard("proposal-maintainer-reply", "issue-confirmed", "issue-reopened"), "maintainer")


def community_replies():
    return with_messages(heard("proposal-community-reply"), "community")


def pr_answers(row):
    """When a maintainer answered this PR, by its ledger row; the last look at it when only the fact was recorded."""
    times = [row[key] for key in ("maintainer_first_answered_at", "maintainer_answered_at", "merged_at") if row.get(key)]
    if not times and row.get("submitted_at") and maintainer_answered(row):
        times = [row.get("last_check") or row["submitted_at"]]
    return [parse_iso(when) for when in times]


def proposal(folder, meta, replies, row=None):
    """What the question pool needs to know of an item that wants something from a maintainer: a comment that asks, or an
    issue of our own. Where, when, the maintainer's answers, and whether it still waits; `row` is the ledger row of its PR.
    None for an item that did neither. Parked and blocked items count like any other: the question stands in the
    maintainer's issue whatever we call our own record (rollup, 2026-12-22). An issue of ours keeps its place when its PR is
    out, until a maintainer answers either: the PR takes no place of its own."""
    own = not meta.get("proposal_url")
    if own and not opened_by_us(folder, meta):
        return None
    url = meta.get("proposal_url") or meta.get("tracking_issue")
    if not isinstance(url, str) or not url.startswith("https://"):
        return None
    row = row or {}
    # Items older than 2026-12-23 name the time of the question only in the later ones of these records.
    opened = [entry.get("at") for entry in meta.get("issues_opened") or [] if entry.get("url") == url]
    approval = read_json(folder / "approval-proposal.json", {}) or {}
    asked = first_time(meta.get("proposal_at"), meta.get("tracking_issue_at"), *opened, approval.get("at"), meta["created_at"])
    answers = [when for when in replies.get(url.split("#", 1)[0].lower(), []) if when >= asked]
    if own:
        answers = sorted([*answers, *pr_answers(row)])
    ended, waits_with_pr = None, own and row and row.get("status") not in ledger.DONE
    if not waits_with_pr and (meta.get("pr_url") or meta.get("question_ended_at") or meta.get("status") in INACTIVE - PARKED):
        times = (meta.get(key) for key in ("question_ended_at", "submitted_at", "dropped_at", "closed_at", "updated_at"))
        ended = max(asked, first_time(row.get("merged_at"), row.get("closed_at"), *times, iso()))
    answer = meta.get("answer") or {}
    decision = answer.get("decision") if answers and answer.get("at") and parse_iso(answer["at"]) >= answers[-1] else None
    if decision == "build" and meta.get("status") in PARKED and not meta.get("waits_for"):
        decision = None  # told to go ahead and then laid aside: that is the promise we used to forget
    return {"url": url, "own": own, "asked": asked, "since": parse_iso(answer["at"]) if decision == "clarify" else asked,
            "answers": answers, "ended": ended, "merged": "merged" in {meta.get("status"), row.get("status")},
            "pr": bool(meta.get("pr_url")), "item": rel(folder), "status": meta.get("status"), "decision": decision}


def opened_by_us(folder, meta):
    """Whether an item's tracking issue is ours: early items also name there somebody else's issue that they work on. Only
    open-issue makes that issue the item's own (`issue`) or notes when it was opened."""
    try:
        author = (read_json(folder / "qualify.json", {}) or {}).get("author")
    except (OSError, ValueError, AttributeError):
        author = None
    if author:
        return author.lower() == CONFIG["github_user"].lower()
    return bool(meta.get("issue") or meta.get("tracking_issue_at") or meta.get("issues_opened"))


def first_time(*values):
    """The first of these ISO times that is set."""
    return parse_iso(next(filter(None, values)))


def proposals(runs=None):
    """Every question we put to maintainers, as {repository in lower case: [proposal]}."""
    replies, found = maintainer_replies(), {}
    prs = {row.get("url"): row for row in ledger.load()}
    for path in sorted((runs or path_from_config("runs_dir")).glob("*/*/item.json")):
        try:
            meta = read_json(path)
            entry = proposal(path.parent, meta, replies, prs.get(meta.get("pr_url")))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue  # an unreadable item is reported by run()
        if entry:
            found.setdefault((canonical(meta.get("repo")) or "").lower(), []).append(entry)
    return found


def undecided(entries):
    """The questions a maintainer answered and for which nobody recorded what follows. A posted reply does not settle one: on
    raptor #61 we promised a PR on 2026-12-18 and on recharts #2932 we were told to start, and nothing remembered either."""
    return [entry for entry in entries if entry["answers"] and entry["ended"] is None and not entry["decision"] and not entry["pr"]]


def their_move(entry):
    """Whether this open question waits for the maintainers: nobody answered it, or we asked back."""
    return not entry["answers"] or entry["decision"] == "clarify"


def question_held(repo, asked=None):
    """proposals_full for the questions on record; `asked` is proposals() when the caller has read them."""
    return proposals_full(repo, (proposals() if asked is None else asked).get((canonical(repo) or "").lower(), []))


def proposals_full(repo, asked, at=None):
    """Why we may ask the maintainers of this repository nothing more for now; None when there is room (owner, 2026-12-23).

    Questions and issues of our own have a window of their own, driven like the PR window, so an unanswered one never holds
    back a PR for an issue, nor a slow PR a question. One holds its place until a maintainer answers it, or for
    proposal_window_timeout_days, when it is closed (questions.py); once answered, until we act on the answer, however long
    that takes: on rollup we asked the next question while the last answer lay unused."""
    from factory.oss import lanes

    if lanes.prose_mode(repo) == "email-hitl":
        return f"the maintainers of {canonical(repo)} want to read a person's own words, so the factory writes no proposal there"
    state, at = question_window(asked, at), at or now()
    if state is None or not asked:
        return None
    window, held, retry_at = state
    if len(held) >= window:
        where = ", ".join(f"{entry['url'].split('#', 1)[0]} ({'unanswered' if their_move(entry) else 'answered, our move'})" for entry in held)
        return f"open questions of ours in {canonical(repo)} fill its proposal window of {window}: {where}"
    if retry_at and at < retry_at:
        return f"{canonical(repo)} left our last questions unanswered; ask the next one on or after {retry_at.date().isoformat()}"
    return None


def question_window(asked, at=None):
    """(window, the questions that hold a place, when to ask again or None) of the question pool; None when it is not configured."""
    limits, at = pool_limits("proposal_window"), at or now()
    if limits is None:
        return None
    if not asked:
        return limits[0], [], None
    timeout, events, held = limits[2], [], []
    for entry in asked:
        sent, since, answers, ended = entry["asked"], entry["since"], entry["answers"], entry["ended"]
        events += [(when, "answered", sent) for when in answers]
        if entry["merged"]:
            events += [(ended, "answered", sent), (ended, "merged", sent)]
        first = min([when for when in (*answers, ended) if when and when > since], default=at)
        if first - since >= timeout and (entry["own"] or not entry["pr"]):
            events.append((since + timeout, "lost", since))
        if ended is None and (at - since < timeout if their_move(entry) else not entry["pr"]):
            held.append(entry)
    window, retry_at = congestion(sorted(events), max(entry["asked"] for entry in asked), *limits)
    return window, held, retry_at


def first_contact_probation_expired(rows, at=None):
    """Why a repository with zero merges and zero maintainer replies has exceeded first-contact probation (2026-12-16)."""
    limits = CONFIG["limits"]
    cap = limits.get("first_contact_open_prs", 2)
    days = limits.get("first_contact_probation_days", 21)
    if any(r.get("status") == "merged" or maintainer_answered(r) for r in rows):
        return None
    at = at or now()
    open_rows = [r for r in rows if r.get("status") not in ledger.DONE and r.get("submitted_at")]
    if len(open_rows) < cap:
        return None
    oldest_days = max((at - parse_iso(r["submitted_at"])).total_seconds() / 86400 for r in open_rows)
    if oldest_days < days:
        return None
    repo = canonical(open_rows[0].get("repo"))
    return (f"{len(open_rows)} first-contact PRs in {repo} have waited up to {oldest_days:.0f} days "
            f"(>= {days}d probation) with zero maintainer response")


def idle_reason(repo, rows, record, at=None):
    """Why a merge-recency record (health.merge_recency) rules out a new PR here; None when it does not.

    The record counts outside contributors other than us. A PR of ours merged within the same window shows that the
    maintainers are merging, and an answer of theirs to a question of ours that somebody there reads us, so either clears the
    repository unless it is archived. On SecureForge #64 a maintainer accepted our proposal and assigned us, and the work was
    refused because GitHub no longer shows the last outside PR they had merged (2026-12-23)."""
    from factory.oss import attitude

    if not isinstance(record, dict) or not (record.get("idle") or attitude.suspected(repo, record)):
        return None
    days = CONFIG["limits"].get("merge_recency_days", 90)
    at = at or now()
    if record.get("archived"):
        return f"{canonical(repo)} is archived; a new PR here cannot be merged. Park the item"
    if any(r.get("status") == "merged" and r.get("merged_at") and (at - parse_iso(r["merged_at"])).days < days for r in rows):
        return None
    for url, times in maintainer_replies().items():
        where = "/".join(url.split("/")[3:5])  # under the name the repository had then
        if (canonical(where) or "").lower() == (canonical(repo) or "").lower() and (at - times[-1]).days < days:
            return None
    if marked := attitude.suspected(canonical(repo), record):
        return marked
    if record.get("last_outside_merge"):
        waited = (at - parse_iso(record["last_outside_merge"])).days
        last = f"last: #{record.get('last_outside_pr')} on {parse_iso(record['last_outside_merge']).date().isoformat()}"
        what = f"no outside contributor's PR merged in {canonical(repo)} for {waited} days ({last})"
    else:
        what = (f"no outside contributor's PR merged in {canonical(repo)} among the {record.get('sampled_merged', 0)} "
                "merged PRs sampled")
    return what + "; a new PR here would wait unanswered. Open an issue only if a maintainer is active, or park the item"


def repo_rows(repo, rows=None):
    key = (canonical(repo) or "").lower()
    return [r for r in (ledger.load() if rows is None else rows) if (canonical(r.get("repo")) or "").lower() == key]




def min_stars_reason(repo, record):
    """Why no new work is chosen in this repository; None when it has enough stars, is our own, or nobody has read them yet.
    `record` is its merge-recency record; the policy scan holds the stars too. Merged work there or a place in the Core Pool
    makes no difference, and work that was chosen already is not asked again (owner, 2026-12-24)."""
    floor = CONFIG["limits"].get("min_stars")
    own = {canonical(name).lower() for name in CONFIG.get("own_repositories", []) if isinstance(name, str)}
    if not floor or (canonical(repo) or "").lower() in own:
        return None
    for known in (record, records.load(repo, "policy")):
        stars = (known or {}).get("stars")
        if isinstance(stars, int):
            return f"{canonical(repo)} has {stars} stars; new work is chosen only from {floor}" if stars < floor else None
    return None


def lane_standing(repo, rows, others=()):
    """A scout lane's standing from the ledger and the saved merge-recency record, with no GitHub read: why it is
    closed to new work (empty when open), why it takes no PR without an issue (`own_held`), how many of our PRs it merged,
    and its recent outside merges."""
    from factory.oss import attitude, health

    record = health.saved_recency(repo)
    reasons = [reason for reason in (
        idle_reason(repo, rows, record),
        min_stars_reason(repo, record),
        attitude.reason(repo, record),
    ) if reason]
    return {"reasons": reasons, "own_held": no_place({"repo": repo}, rows, others),
            "merged": sum(1 for r in rows if r.get("status") == "merged"),
            "outside_merges": (record or {}).get("outside_merges_in_window") or 0}


def exploration(depth_active, spent):
    """How many more repositories outside the active Core Pool may be scouted this ISO week, None when unbounded, and
    why (2026-12-15). Exploration is closed while core_pool_min_active depth lanes are active; below that it is
    open for at most explore_weekly_budget candidates a week. Without either limit configured it stays unbounded."""
    limits = CONFIG["limits"]
    least, budget = limits.get("core_pool_min_active"), limits.get("explore_weekly_budget")
    if least is not None and depth_active >= least:
        return 0, (f"closed: {depth_active} active Core Pool lanes reach core_pool_min_active ({least}), so no exploration "
                   "lane is scouted and no new-repository search runs")
    pool = f"{depth_active} active Core Pool lanes" + (f" are below core_pool_min_active ({least})" if least is not None else "")
    if budget is None:
        return None, f"open: {pool}; no weekly exploration budget is configured"
    left = max(budget - spent, 0)
    return left, f"{'open' if left else 'spent'}: {pool}; {spent} of {budget} exploration candidates used this ISO week"


def slot(rows):
    """A repository's standing for new work: no open-PR cap, only the long-history unresponsive test."""
    merged = [r for r in rows if r.get("status") == "merged"]
    open_rows = [r for r in rows if r.get("status") not in ledger.DONE]
    hours = [(parse_iso(r["merged_at"]) - parse_iso(r["submitted_at"])).total_seconds() / 3600
             for r in merged if r.get("merged_at") and r.get("submitted_at")]
    ages = [(now() - parse_iso(r["submitted_at"])).total_seconds() / 86400 for r in open_rows if r.get("submitted_at")]
    reasons = unresponsive(rows)
    return {
        "repo": canonical(rows[0].get("repo")), "open": len(open_rows),
        "merged": len(merged), "median_merge_hours": round(statistics.median(hours), 1) if hours else None,
        "oldest_open_days": round(max(ages), 1) if ages else None, "stopped": bool(reasons), "stop_reasons": reasons,
    }


def by_repo(rows):
    grouped = {}
    for r in rows:
        grouped.setdefault((canonical(r.get("repo")) or "").lower(), []).append(r)
    return grouped


def repo_slots(rows):
    """Repos that merged our work, those not stopped first, then by merges and merge speed."""
    slots = []
    for repo, group in by_repo(rows).items():
        if not any(r.get("status") == "merged" for r in group):
            continue
        try:
            slots.append(slot(group))
        except (ValueError, TypeError) as error:
            raise SystemExit(f"ledger rows for {repo} carry an unreadable date ({error}); repair them before planning") from None
    return sorted(slots, key=lambda s: (s["stopped"], -s["merged"],
                                        s["median_merge_hours"] is None, s["median_merge_hours"] or 0))


def _proposal_posted(item):
    """A question is out as a comment (proposal_url) or as the item's own issue, opened to ask before the fix."""
    meta = item.meta
    if meta.get("status") != "awaiting-maintainer":
        return False
    if meta.get("proposal_url") or (meta.get("tracking_issue") and meta.get("issue_asks")):
        return True
    if not meta.get("tracking_issue"):
        return False
    try:
        value = read_json(item.file("value-review.json"), {})
    except (OSError, ValueError):
        return False
    return isinstance(value, dict) and value.get("verdict") == "propose" and value.get("complete", True) is True


def run():
    report = {"at": iso(), "ship_ready": [], "needs_coordinator_review": [], "fix_round": [], "stale_reviews": [], "held": [], "unreviewed": [],
              "missing_clone": [], "errors": [], "parked_or_blocked": [], "repo_slots": repo_slots(ledger_rows()),
              "needs_value_review": [], "proposal_ready": [], "needs_implementation": []}
    for path in sorted(path_from_config("runs_dir").glob("*/*/item.json")):
        try:
            item = Item(path.parent)
            meta, status = item.meta, item.meta.get("status")
        except (OSError, ValueError, AttributeError) as error:
            report["errors"].append({"item": rel(path.parent), "error": f"item.json unreadable: {error}"})
            continue
        if status in PARKED:
            reason = meta.get("blocked_reason") or meta.get("parked_reason") or ""
            report["parked_or_blocked"].append({"item": rel(item.dir), "repo": meta.get("repo"), "status": status, "reason": reason[:160]})
        elif not meta.get("pr_url") and status not in INACTIVE:
            if item.schema >= 2 and _proposal_posted(item):
                continue
            bucket, entry = classify(item)
            report[bucket].append(entry)
    return report


def contributor_rank(repo, user):
    """1-based position of user among the first CONTRIBUTOR_PAGES pages of contributors, and how many were seen."""
    rank, seen = None, 0
    for page in range(1, CONTRIBUTOR_PAGES + 1):
        batch = gh_json("api", f"repos/{repo}/contributors?per_page={PAGE_SIZE}&page={page}", timeout=GH_READ_TIMEOUT) or []
        if not isinstance(batch, list):
            raise ValueError(f"contributors page {page} is not a list")
        for person in batch:
            seen += 1
            if rank is None and str(person.get("login") or "").lower() == user.lower():
                rank = seen
        if len(batch) < PAGE_SIZE:
            break
    return rank, seen


def repo_reading(repo, merged, user):
    try:
        stars = gh_json("api", f"repos/{repo}", "--jq", ".stargazers_count", timeout=GH_READ_TIMEOUT)
        if type(stars) is not int:
            raise ValueError(f"stargazers_count is {stars!r}")
        rank, seen = contributor_rank(repo, user)
    except (CommandError, ValueError) as error:
        return {"repo": repo, "merged": merged, "error": str(error)[:300]}
    return {"repo": repo, "merged": merged, "stars": stars, "rank": rank, "contributors_seen": seen}


def history_path():
    return path_from_config("ledger_file").with_name("influence.jsonl")


def last_reading(path):
    lines = [line for line in (path.read_text().splitlines() if path.exists() else []) if line.strip()]
    if not lines:
        return None
    try:
        previous = json.loads(lines[-1])
    except ValueError:
        previous = None
    if not isinstance(previous, dict) or not isinstance(previous.get("repos"), list):
        raise SystemExit(f"the last line of {path} is not an influence reading; repair it so deltas compare against real data")
    return previous


def previous_by_repo(entries):
    """Earlier readings by current name; one taken before a rename was mapped can list the repo twice."""
    before = {}
    for r in entries:
        if not isinstance(r, dict):
            continue
        key = canonical(str(r.get("repo"))).lower()
        old = before.get(key)
        if old:
            rank = old.get("rank") if type(old.get("rank")) is int else r.get("rank")
            r = {**old, "merged": (old.get("merged") or 0) + (r.get("merged") or 0), "rank": rank}
        before[key] = r
    return before


def with_delta(reading, previous):
    before = previous_by_repo(previous["repos"])
    repos = []
    for r in reading["repos"]:
        old = before.get(r["repo"].lower())
        if old is None:
            delta = {"new": True, "merged": r["merged"], "rank": None, "previous_rank": None}
        else:
            ranks = (r.get("rank"), old.get("rank"))
            delta = {"merged": r["merged"] - (old.get("merged") or 0), "previous_rank": ranks[1],
                     "rank": ranks[0] - ranks[1] if all(type(x) is int for x in ranks) else None}
        repos.append({**r, "delta": delta})
    followers = (reading.get("followers"), previous.get("followers"))
    return {**reading, "repos": repos, "previous_at": previous.get("at"),
            "followers_delta": followers[0] - followers[1] if all(type(x) is int for x in followers) else None}


def influence(record=False):
    """Where our merged work stands. Rank deltas are new minus old, so a negative rank delta means we climbed."""
    user = CONFIG["github_user"]
    path = history_path()
    previous = last_reading(path)
    groups = by_repo(ledger_rows())
    merged = {canonical(group[0]["repo"]): sum(r.get("status") == "merged" for r in group) for key, group in groups.items() if key}
    repos = sorted((repo_reading(repo, count, user) for repo, count in merged.items() if count),
                   key=lambda r: ("error" in r, -r.get("stars", 0), r["repo"].lower()))
    reading = {"at": iso(), "user": user, "followers": None, "public_repos": None,
               "merged_total": sum(r["merged"] for r in repos), "repos": repos}
    try:
        profile = gh_json("api", f"users/{user}", timeout=GH_READ_TIMEOUT) or {}
        reading.update(followers=profile["followers"], public_repos=profile["public_repos"])
    except (CommandError, ValueError, KeyError, TypeError) as error:
        reading["profile_error"] = str(error)[:300]
    report = with_delta(reading, previous) if previous else {**reading, "previous_at": None}
    report["recorded"] = None
    if record:
        refused = ("profile lookup failed" if "profile_error" in reading
                   else "every repo lookup failed" if repos and all("error" in r for r in repos) else None)
        if refused:
            report["record_refused"] = f"{refused}; nothing appended to {rel(path)}"
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as handle:
                handle.write(json.dumps(reading, ensure_ascii=False) + "\n")
            report["recorded"] = rel(path)
    return report

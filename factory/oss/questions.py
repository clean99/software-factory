"""Close the questions nobody answers (owner, 2026-12-23: 『超过一定时间没人管，就要关掉。比如3天没人理直接关掉。然后如果维护者回了，
我们没动作，没回复，就是我们的问题』).

After proposal_window_timeout_days without a word from anybody, an issue of our own is closed on GitHub, and a question under
somebody else's issue ends in our records, since that issue is not ours to close. Both stay watched: a maintainer's later
answer opens the item again (followup.wake), and an issue that then gets its fix is reopened."""
import re

from factory.core import leases
from factory.oss import followup, lanes, plan
from factory.util import CONFIG, ROOT, CommandError, Item, gh_json, gh_paginate, iso, now, parse_iso, run, split_ref

NOTE = "Closing this to keep the tracker tidy, since it got no reply. If you want the change, I can reopen it and send a PR."
IDLE = {"awaiting-maintainer", *plan.PARKED}  # an item being built or shipped is no idle question
TOUCHES = {"commented", "labeled", "unlabeled", "assigned", "milestoned", "renamed", "reopened", "pinned", "cross-referenced"}


def lapsed(at=None):
    """The open questions in which nobody has written for the timeout, oldest first."""
    limits, at = plan.pool_limits("proposal_window"), at or now()
    if limits is None:
        return []
    others, found = plan.heard("proposal-community-reply"), []
    for entry in (entry for entries in plan.proposals().values() for entry in entries):
        if entry["ended"] or entry["pr"] or entry["status"] not in IDLE or not plan.their_move(entry):
            continue
        last = max([entry["since"], *others.get(entry["url"].split("#", 1)[0].lower(), [])])
        if at - last >= limits[2]:
            found.append({**entry, "days": limits[2].days})
    return sorted(found, key=lambda entry: entry["since"])


def read_own(url):
    """An issue we opened: whether it is open, when somebody else last touched it, when a maintainer last wrote there or
    reopened it, and the numbers of the open or merged PRs that refer to it. A deleted issue counts as closed. None when
    somebody else opened it."""
    repo, number = split_ref(url)
    me = CONFIG["github_user"].lower()
    try:
        issue = gh_json("api", f"repos/{repo}/issues/{number}")
        events = gh_paginate(f"repos/{repo}/issues/{number}/timeline?per_page=100")
    except CommandError as error:
        if not re.search(r"HTTP (404|410)\b", str(error)):
            raise
        return {"open": False, "touched": None, "answered": None, "pulls": []}
    if ((issue.get("user") or {}).get("login") or "").lower() != me:
        return None
    touched, answered, pulls = [], [], set()
    for event in events:
        source = (event.get("source") or {}).get("issue") or {}
        if source.get("pull_request") and (source.get("state") == "open" or source["pull_request"].get("merged_at")):
            pulls.add(source["number"])
        person = source.get("user") or event.get("actor") or event.get("user") or {}
        kind = followup.response_kind({"author": person, "authorAssociation": event.get("author_association"), "body": event.get("body")})
        if event.get("event") not in TOUCHES or not event.get("created_at") or kind == "bot" or (person.get("login") or "").lower() == me:
            continue
        touched.append(parse_iso(event["created_at"]))
        if event["event"] == "reopened" or event["event"] == "commented" and kind == "maintainer":
            answered.append(touched[-1])
    return {"open": issue["state"] == "open", "touched": max(touched, default=None), "answered": max(answered, default=None), "pulls": sorted(pulls)}


def reason_to_keep(own, entry, at):
    """Why an issue from our records stays open although we know of no answer; None when it may be closed."""
    if own is None:
        return "somebody else opened it; correct tracking_issue in the item"
    if own["pulls"]:
        return f"PR #{own['pulls'][0]} refers to it"
    if own["answered"] and own["answered"] > entry["since"]:
        return "a maintainer answered there"
    if own["touched"] and (at - own["touched"]).days < entry["days"]:
        return f"somebody touched it at {iso(own['touched'])}"
    return None


def still_waits(meta, entry):
    """Whether nothing was decided, built or sent since lapsed() read the item: another session may work on it."""
    answer = meta.get("answer") or {}
    return meta.get("status") == entry["status"] and not meta.get("pr_url") and (not answer or parse_iso(answer["at"]) <= entry["since"])


def close(entry, at=None, dry_run=False):
    """End one lapsed question: on GitHub when the issue is ours, and in our records."""
    at, url = at or now(), entry["url"].split("#", 1)[0]
    done, still_open = {"url": url, "item": entry["item"], "closed": "our record"}, False
    if entry["own"]:
        own = read_own(url)
        if kept := reason_to_keep(own, entry, at):
            return {**done, "closed": None, "kept": kept}
        still_open = own["open"]
    item = Item(ROOT / entry["item"])
    if not still_waits(item.meta, entry):
        return {**done, "closed": None, "kept": "the item moved on meanwhile"}
    if still_open:
        done["closed"] = "the issue"
    if dry_run:
        return {**done, "dry_run": True}
    # followup.wake lets an answer given after this moment open the item again, however late we read it. The mark comes before
    # the close on GitHub, so that a crash in between does not make our own close look like somebody else's.
    item.meta.update(unanswered_at=iso(at), unanswered_since=iso(entry["since"]))
    if still_open:
        item.save()
        close_issue(url, NOTE)
    item.meta.update(status="dropped", dropped_at=iso(at), question_ended_at=iso(at),
                     dropped_reason=f"nobody answered {url} within {entry['days']} days")
    item.save()
    return done


def close_issue(url, note=None):
    """Close an issue of ours as not planned. Where people want a person's own words it closes without a note."""
    repo, number = split_ref(url)
    spoken = [] if not note or lanes.prose_mode(repo) == "email-hitl" or followup.person_asked([url]) else ["--comment", note]
    run(["gh", "issue", "close", str(number), "-R", repo, "--reason", "not planned", *spoken])


def settle(url, decision):
    """Bring our own issue in line with the decision on its answer: open while we go on with it, closed when we drop it,
    unless another PR refers to it. Returns what changed, or None."""
    own = read_own(url) if "/issues/" in url else None
    if own is None:
        return None
    repo, number = split_ref(url)
    if decision != "drop" and not own["open"]:
        run(["gh", "issue", "reopen", str(number), "-R", repo])
        return "reopened"
    if decision == "drop" and own["open"] and not own["pulls"]:
        close_issue(url)
        return "closed"
    return None


def close_lapsed(at=None, dry_run=False):
    """One pass over every lapsed question. Each fails alone, and what failed is tried again by the next pass."""
    done = []
    for entry in lapsed(at):
        try:
            with leases.publication("questions-" + split_ref(entry["url"])[0]):
                done.append(close(entry, at, dry_run))
        except (CommandError, OSError, ValueError, KeyError, SystemExit) as error:
            done.append({"url": entry["url"], "item": entry["item"], "error": " ".join(str(error).split())[:300]})
    return done

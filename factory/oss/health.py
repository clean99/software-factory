"""Is this repo a good place to spend effort?

Three numbers decide most of it: how many outsiders actually get merged, how fast, and how
flooded the repo is with outsider PRs that die unmerged (the AI-slop pressure on maintainers).
"""
import datetime as dt

from factory.oss import attitude, records
from factory.util import CONFIG, CommandError, gh_json, iso, now, parse_iso

CORE = {"OWNER", "MEMBER", "COLLABORATOR"}
QUERY = """query($q:String!,$cursor:String){search(query:$q,type:ISSUE,first:100,after:$cursor){issueCount pageInfo{hasNextPage endCursor}
nodes{... on PullRequest{number authorAssociation createdAt mergedAt closedAt author{login __typename} mergedBy{login}}}}}"""


def search(q, pages=2):
    nodes, cursor, total = [], None, 0
    for _ in range(pages):
        args = ["api", "graphql", "-f", f"q={q}", "-f", f"query={QUERY}"]
        if cursor:
            args += ["-f", f"cursor={cursor}"]
        data = gh_json(*args)["data"]["search"]
        total = data["issueCount"]
        nodes += [n for n in data["nodes"] if n]
        if not data["pageInfo"]["hasNextPage"]:
            break
        cursor = data["pageInfo"]["endCursor"]
    return total, nodes


def mergers(*groups):
    """Logins that merged PRs here: team members whose org membership is private still show up as CONTRIBUTOR."""
    return {((n.get("mergedBy") or {}).get("login") or "").lower() for g in groups for n in g} - {""}


def outsider(n, team=frozenset()):
    author = n.get("author") or {}
    return author.get("__typename") == "User" and n["authorAssociation"] not in CORE and author.get("login", "").lower() not in team


def run(repo, days=30, me=None):
    since = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    meta = gh_json("api", f"repos/{repo}")
    merged_total, merged = search(f"repo:{repo} is:pr is:merged merged:>={since}")
    _, created = search(f"repo:{repo} is:pr created:>={since}", pages=3)

    team = mergers(merged, created)
    ext_merged = [n for n in merged if outsider(n, team)]
    hours = sorted((parse_iso(n["mergedAt"]) - parse_iso(n["createdAt"])).total_seconds() / 3600 for n in ext_merged)
    authors = {}
    for n in ext_merged:
        authors[n["author"]["login"]] = authors.get(n["author"]["login"], 0) + 1

    ext_created = [n for n in created if outsider(n, team)]
    ec_merged = [n for n in ext_created if n["mergedAt"]]
    ec_closed = [n for n in ext_created if n["closedAt"] and not n["mergedAt"]]
    ec_open = [n for n in ext_created if not n["closedAt"]]
    resolved = len(ec_merged) + len(ec_closed)
    rejection = round(len(ec_closed) / resolved, 2) if resolved else None
    backlog = round(len(ec_open) / len(ext_created), 2) if ext_created else None
    newcomers = [n for n in ext_created if n["authorAssociation"] in ("FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", "NONE")]

    out = {
        "repo": repo, "at": iso(), "stars": meta["stargazers_count"], "archived": meta["archived"],
        "default_branch": meta["default_branch"], "window_days": days,
        "merged_prs": merged_total, "sampled_merged": len(merged),
        "outsider_merged_in_sample": len(ext_merged),
        "distinct_outsider_authors": len(authors),
        "one_off_outsider_authors": sum(1 for v in authors.values() if v == 1),
        "median_hours_to_merge_outsider": round(hours[len(hours) // 2]) if hours else None,
        "outsider_prs_created": len(ext_created), "outsider_created_merged": len(ec_merged),
        "outsider_created_closed_unmerged": len(ec_closed), "outsider_created_open": len(ec_open),
        "outsider_rejection_rate": rejection, "outsider_backlog_share": backlog,
        "newcomer_prs_created": len(newcomers),
        "flood_index": rejection,
        "caveat": "authorAssociation is the current one, so merged newcomers count as CONTRIBUTOR; core members with private org membership look like outsiders (check the repo's team list)",
    }
    if me:
        _, mine = search(f"repo:{repo} is:pr author:{me}", pages=1)
        out["my_prs"] = {
            "open": sum(1 for n in mine if not n["closedAt"]),
            "merged": sum(1 for n in mine if n["mergedAt"]),
            "closed_unmerged": sum(1 for n in mine if n["closedAt"] and not n["mergedAt"]),
        }
    return out


RECORD_QUERY = """query($q:String!){search(query:$q,type:ISSUE,first:50){issueCount nodes{... on PullRequest{
number createdAt mergedAt authorAssociation author{login __typename} mergedBy{login}
comments(first:20){totalCount nodes{authorAssociation createdAt author{login __typename}}}
reviews(first:20){totalCount nodes{authorAssociation submittedAt author{login __typename}}}
timelineItems(first:5,itemTypes:[CLOSED_EVENT]){nodes{... on ClosedEvent{createdAt actor{login __typename}}}}}}}}"""


def utc_text(moment):
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def truncated(connection):
    """Whether GitHub holds more comments or reviews than the query returned."""
    return (connection.get("totalCount") or 0) > len(connection.get("nodes") or [])


def responsiveness(repo, at=None, refresh=False):
    """The long outsider-PR record behind the first-PR test (owner, 2026-11-22), in one GraphQL query.

    It reads up to 50 PRs opened between responsiveness_record_days and unresponsive_days ago, so each has had the
    full window to be answered, and counts outside contributors' PRs that a maintainer answered within
    unresponsive_days: a merge, a review or comment by a core member or a merger, or a close by someone other than
    the author and not a bot. Only at least responsiveness_min_outside_prs outside PRs from at least
    responsiveness_min_outside_authors authors, with fewer than responsiveness_min_response_percent answered, make
    the repository unresponsive; a smaller sample is not enough history to reject it. Only the first 20 comments and
    reviews of each PR are read: a PR with more and no answer among them is unknown, and an unknown PR counts as
    answered when deciding a rejection; a PR GitHub dates less than unresponsive_days ago is left out. The result is saved to the repository
    record and reused for responsiveness_record_max_age_days while the settings that produced it are unchanged;
    refresh reads it again."""
    limits = CONFIG["limits"]
    days = limits.get("unresponsive_days", 30)
    record = limits.get("responsiveness_record_days", 180)
    least = limits.get("responsiveness_min_outside_prs", 10)
    people = limits.get("responsiveness_min_outside_authors", 5)
    share = limits.get("responsiveness_min_response_percent", 20) / 100
    at = at or now()
    settings = {"record_days": record, "response_days": days, "min_outside_prs": least, "min_outside_authors": people,
                "min_response_share": share}
    saved = records.load(repo, "responsiveness")
    max_age = dt.timedelta(days=limits.get("responsiveness_record_max_age_days", 30))
    if not refresh and records.fresh(saved, max_age, at=at, settings=settings):
        return saved
    first, last = at - dt.timedelta(days=record), at - dt.timedelta(days=days)
    first_text, last_text = utc_text(first), utc_text(last)
    query = f"repo:{repo} is:pr created:{first_text}..{last_text} sort:created-desc"
    data = gh_json("api", "graphql", "-f", f"q={query}", "-f", f"query={RECORD_QUERY}")["data"]["search"]
    nodes = [n for n in data["nodes"] if n]
    team = mergers(nodes)

    def person(actor):
        return bool(actor) and actor.get("__typename") != "Bot" and not actor.get("login", "").lower().endswith("[bot]")

    def core(entry):
        actor = entry.get("author") or {}
        return person(actor) and (entry.get("authorAssociation") in CORE or actor.get("login", "").lower() in team)

    outside, answered, unknown = [], 0, 0
    for n in nodes:
        if not outsider(n, team) or parse_iso(n["createdAt"]) > last:
            continue
        deadline = parse_iso(n["createdAt"]) + dt.timedelta(days=days)
        author = n["author"]["login"].lower()
        comments, reviews = n.get("comments") or {}, n.get("reviews") or {}
        times = [n["mergedAt"]] if n.get("mergedAt") else []
        times += [c["createdAt"] for c in comments.get("nodes") or [] if c and core(c)]
        times += [r["submittedAt"] for r in reviews.get("nodes") or [] if r and r.get("submittedAt") and core(r)]
        times += [e["createdAt"] for e in (n.get("timelineItems") or {}).get("nodes") or []
                  if e and person(e.get("actor")) and e["actor"].get("login", "").lower() != author]
        if any(parse_iso(t) <= deadline for t in times):
            answered += 1
        elif truncated(comments) or truncated(reviews):
            unknown += 1
            continue
        outside.append(n)
    window = f"{first_text}..{last_text}"
    authors = len({n["author"]["login"].lower() for n in outside})
    enough = len(outside) >= least and authors >= people
    # An unknown PR may well have been answered, so it counts as answered for a rejection.
    unresponsive = enough and answered + unknown < share * (len(outside) + unknown)
    if not enough:
        reason = (f"{len(outside)} outside PRs from {authors} authors opened {window}, short of {least} PRs from {people} "
                  "authors: not enough history to reject the repository for unresponsiveness")
    else:
        reason = (f"{answered} of {len(outside)} outside PRs opened {window} got a maintainer response within {days} days"
                  + (f", under {share:.0%}: unresponsive" if unresponsive else ""))
    return records.save(repo, "responsiveness", {
        "repo": repo, "at": iso(at), "settings": settings, "window": window, "response_days": days,
        "prs_in_window": data["issueCount"],
        "sampled_prs": len(nodes), "outside_prs": len(outside), "outside_authors": authors, "answered": answered,
        "unknown_prs": unknown,
        "response_share": round(answered / len(outside), 2) if outside else None,
        "enough_history": enough, "unresponsive": unresponsive, "reason": reason,
    }, settings=settings)


MERGED_SAMPLE = 100
MERGED_QUERY = """query($owner:String!,$name:String!){repository(owner:$owner,name:$name){isArchived stargazerCount
labels(first:100,orderBy:{field:CREATED_AT,direction:DESC}){nodes{name}}
pullRequests(states:MERGED,first:%d,orderBy:{field:UPDATED_AT,direction:DESC}){nodes{
number mergedAt authorAssociation author{login __typename} mergedBy{login}}}}}""" % MERGED_SAMPLE


def recency_settings():
    """What a saved record must have been made with. Version 2 (2026-12-24) holds the stars, which min_stars_reason needs,
    version 3 (2026-12-25) what the maintainers said about work made with AI, version 4 (2026-12-27) what became of the PRs they
    marked as automated."""
    return {"days": CONFIG["limits"].get("merge_recency_days", 90), "sample": MERGED_SAMPLE, "version": 4}


def saved_recency(repo, at=None):
    """The saved merge-recency record while it is young enough and made under the current settings, else None.
    It never reads GitHub, so the shift loop and the backtest can call it."""
    saved = records.load(repo, "merge_recency")
    max_age = dt.timedelta(days=CONFIG["limits"].get("merge_recency_record_max_age_days", 7))
    return saved if records.fresh(saved, max_age, at=at, settings=recency_settings()) else None


def merge_recency(repo, at=None, refresh=False):
    """When this repository last merged an outside contributor's PR (2026-11-30), normally in one GraphQL query.

    It reads the repository's most recently updated merged PRs and keeps those an outside contributor wrote: the
    author is a person, not a bot and not our account, is not a core member, and has never merged a PR in the sample.
    The repository is idle when it is archived, or when no such PR merged within merge_recency_days and the sample
    covers that window: it reaches back past the window's start, or it holds every merged PR the repository has. In
    a busy repository the team's own merges can fill the sample within days; then one search of the window's merged
    PRs (two pages at most) looks for an outside merge, and a search that is cut short leaves the repository not
    idle with partial coverage, because nothing was proven. Our own merges do not count here; the ledger knows them,
    and plan.idle_reason sets them against this record. The result is saved to the repository record and reused for
    merge_recency_record_max_age_days while the settings are unchanged; refresh reads it again."""
    at = at or now()
    settings = recency_settings()
    days = settings["days"]
    if not refresh:
        saved = saved_recency(repo, at)
        if saved:
            return saved
    owner, name = repo.split("/", 1)
    data = gh_json("api", "graphql", "-f", f"owner={owner}", "-f", f"name={name}", "-f", f"query={MERGED_QUERY}")
    repository = data["data"]["repository"]
    since = at - dt.timedelta(days=days)

    def merged(found):
        return [n for n in found if n and n.get("mergedAt") and parse_iso(n["mergedAt"]) <= at]

    def outside_of(found):
        team = mergers(found) | {CONFIG["github_user"].lower()}
        return sorted((n for n in found if outsider(n, team) and not n["author"]["login"].lower().endswith("[bot]")),
                      key=lambda n: parse_iso(n["mergedAt"]), reverse=True)

    nodes = merged(repository["pullRequests"]["nodes"])
    outside = outside_of(nodes)
    recent = [n for n in outside if parse_iso(n["mergedAt"]) >= since]
    oldest = min((parse_iso(n["mergedAt"]) for n in nodes), default=None)
    covered = len(nodes) < MERGED_SAMPLE or oldest < since
    span = (at - oldest).days if oldest else None
    searched = None
    if not covered and not recent:
        total, found = search(f"repo:{repo} is:pr is:merged merged:>={utc_text(since)} sort:created-desc")
        found = merged(found)
        searched = {"merged_in_window": total, "read": len(found)}
        # Whoever merged a PR in either reading is on the team.
        seen = {n["number"] for n in nodes}
        nodes += [n for n in found if n["number"] not in seen]
        outside = outside_of(nodes)
        recent = [n for n in outside if parse_iso(n["mergedAt"]) >= since]
        covered = total <= len(found)
    last = outside[0] if outside else None
    archived = bool(repository.get("isArchived"))
    days_since = (at - parse_iso(last["mergedAt"])).days if last else None
    sample = f"the {len(nodes)} merged PRs sampled"
    if recent:
        reason = (f"last outside contributor's merge: #{last['number']} on {parse_iso(last['mergedAt']).date().isoformat()}, "
                  f"{days_since} days ago; {len(recent)} outside merges in the last {days} days among {sample}")
    elif not covered:
        reason = (f"no outside merge among {sample}, which span only {span} days of the {days}-day window: "
                  "not enough to call the repository idle")
    elif last:
        reason = (f"last outside contributor's merge: #{last['number']} on {parse_iso(last['mergedAt']).date().isoformat()}, "
                  f"{days_since} days ago; none in the last {days} days among {sample}")
    else:
        reason = f"no outside merge among {sample}, the most recently updated"
    if archived:
        reason = "the repository is archived; " + reason
    result = {
        "repo": repo, "at": iso(at), "settings": settings, "stars": repository["stargazerCount"],
        "window_days": days, "sampled_merged": len(nodes),
        "sample_span_days": span, "coverage": "full" if covered else "partial",
        "last_outside_merge": last["mergedAt"] if last else None, "last_outside_pr": last["number"] if last else None,
        "days_since": days_since, "outside_merges_in_window": len(recent), "archived": archived,
        "idle": archived or (covered and not recent), "reason": reason,
        "against_ai": attitude.read(repo, at, gh_json),
        "suspected": attitude.marked(repo, [label["name"] for label in (repository.get("labels") or {}).get("nodes") or []], at, gh_json),
    }
    if searched:
        result["search"] = searched
    return records.save(repo, "merge_recency", result, settings=settings)


def refused_then(rows, row, limit):
    """Whether the first-contact cap would have refused this PR when it was opened, replayed from ledger times.
    An answer with no recorded time counts as given before the PR, so the replay never invents a refusal."""
    opened = parse_iso(row["submitted_at"])
    earlier = [r for r in rows if r is not row and r.get("submitted_at") and parse_iso(r["submitted_at"]) < opened]

    def before(value):
        return not value or parse_iso(value) < opened

    for r in earlier:
        if r.get("status") == "merged" and before(r.get("merged_at")):
            return False
        answered = (r.get("responded") or {}).get("maintainer") or r.get("status") in ("in-review", "changes-requested")
        if answered and before(r.get("maintainer_answered_at")):
            return False
    still_open = [r for r in earlier if r.get("status") not in ("merged", "closed", "abandoned")
                  or not before(r.get("merged_at") or r.get("closed_at"))]
    return len(still_open) >= limit


def backtest(rows, since=None, refresh=False, at=None):
    """What the merge-recency gate and the first-contact cap would have refused among our PRs opened since a date,
    and how many of those were merged or answered by a maintainer anyway (the rules' false positives).

    It reads the ledger and saved merge-recency records only; refresh reads GitHub for each repository."""
    from factory.core.repos import canonical

    limits = CONFIG["limits"]
    days, cap = limits.get("merge_recency_days", 90), limits.get("first_contact_open_prs", 2)
    start = parse_iso(since + "T00:00:00+00:00") if since else None
    grouped = {}
    for r in rows:
        grouped.setdefault((canonical(r.get("repo")) or "").lower(), []).append(r)

    def tally():
        return {"prs": 0, "merged": 0, "maintainer_answered": 0, "unanswered": 0, "urls": []}

    out = {"since": since, "prs": 0, "without_record": 0, "merged_after_submission": 0, "partial_coverage": 0,
           "unread": [],
           "merge_recency": tally(), "first_contact": tally(), "either": tally(), "allowed": tally()}
    saved = {}
    for key, group in sorted(grouped.items()):
        for row in sorted((r for r in group if r.get("submitted_at")), key=lambda r: parse_iso(r["submitted_at"])):
            opened = parse_iso(row["submitted_at"])
            if start and opened < start:
                continue
            out["prs"] += 1
            if key not in saved:
                saved[key] = records.load(row["repo"], "merge_recency")
                if refresh:
                    try:
                        saved[key] = merge_recency(row["repo"], at=at, refresh=True)
                    except (CommandError, KeyError, TypeError, ValueError) as error:
                        # One repository GitHub would not answer for keeps its saved record, if any.
                        out["unread"].append(f"{row['repo']}: {str(error).splitlines()[-1][:160]}")
            record, idle = saved[key], False
            if not isinstance(record, dict):
                out["without_record"] += 1
            elif record.get("archived"):
                idle = True
            elif record.get("coverage") == "partial" and not record.get("outside_merges_in_window"):
                out["partial_coverage"] += 1
            elif not record.get("last_outside_merge"):
                idle = True
            elif parse_iso(record["last_outside_merge"]) > opened:
                # The record shows a merge after this PR was opened; the one before it is not known.
                out["merged_after_submission"] += 1
            else:
                idle = opened - parse_iso(record["last_outside_merge"]) > dt.timedelta(days=days)
            capped = refused_then(group, row, cap)
            merged = row.get("status") == "merged"
            answered = merged or bool((row.get("responded") or {}).get("maintainer")) or row.get("status") in ("in-review", "changes-requested")
            names = [name for name, hit in (("merge_recency", idle), ("first_contact", capped), ("either", idle or capped),
                                            ("allowed", not (idle or capped))) if hit]
            for name in names:
                out[name]["prs"] += 1
                out[name]["merged"] += merged
                out[name]["maintainer_answered"] += answered
                out[name]["unanswered"] += not answered
                out[name]["urls"].append(row.get("url"))
    out["false_positives"] = {name: out[name]["maintainer_answered"] for name in ("merge_recency", "first_contact", "either")}
    out["caveat"] = (f"A repository's state when each PR was opened cannot be rebuilt exactly. Merge recency is the days "
                     f"from the saved record's last outside merge to the PR's submitted_at (refused over {days}); a PR "
                     "opened before that merge is counted under merged_after_submission and not refused, and a "
                     "repository without a saved record under without_record, and one whose sample did not cover the window "
                     "under partial_coverage. The first-contact replay uses ledger "
                     "times and counts an undated answer as given before the PR. maintainer_answered includes merged.")
    return out

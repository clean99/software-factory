"""Command-line entry points for contribution preparation, review and release."""
import argparse
import datetime as dt
import functools
import json
import os
import pathlib
import re
import shutil
import sys

from factory.core import clones, leases, origins, reviewer
from factory.oss import messages
from factory.util import CONFIG, ROOT, CommandError, Item, gh_json, git, iso, parse_iso, path_from_config, read_json, normalize_ref, run, split_ref, write_json


def emit(data):
    print(json.dumps(data, indent=2, ensure_ascii=False))


def cmd_doctor(a):
    ok = True

    def line(good, what):
        nonlocal ok
        ok &= good
        print(f"[{'ok' if good else 'FAIL'}] {what}")

    for tool in ("git", "gh", "python3", "gitleaks"):
        line(bool(shutil.which(tool)), f"{tool} on PATH")
    try:
        login = gh_json("api", "user")["login"]
        line(login.lower() == CONFIG["github_user"].lower(), f"gh authenticated as {login} (expected {CONFIG['github_user']})")
    except CommandError as e:
        line(False, f"gh auth: {e}")
    repos = path_from_config("repos_dir")
    repos.mkdir(parents=True, exist_ok=True)
    line(repos.is_dir(), f"repos dir {repos}")
    line(bool(shutil.which("node")), "node on PATH (most target repos need it)")
    line((ROOT / ".claude" / "settings.json").exists(), "Claude Code stop hook wired (.claude/settings.json)")
    hooks = run(["git", "-C", str(ROOT), "config", "core.hooksPath"], check=False).stdout.strip()
    line(hooks == ".githooks", "git core.hooksPath = .githooks (size guard on commits)")
    from factory.util import global_hooks_drift, local_hooks_overrides

    drift = global_hooks_drift()
    line(not drift, "machine global git hooks match the baseline" + (f" (changed: {', '.join(drift)})" if drift else ""))
    overrides = local_hooks_overrides()
    line(not overrides, "no clone overrides core.hooksPath" + "".join(f"\n      {c} -> {v}" for c, v in overrides))
    return 0 if ok else 1


def cmd_health(a):
    from factory.oss import attitude, health, plan

    if a.backtest:
        from factory.core import ledger

        emit(health.backtest(ledger.load(), since=a.since, refresh=a.refresh))
        return 0
    if not a.repos:
        raise SystemExit("give at least one owner/repo, or --backtest")
    any_closed = False
    for repo in a.repos:
        if a.merge_recency:
            record = health.merge_recency(repo, refresh=a.refresh)
            closed = plan.idle_reason(repo, plan.repo_rows(repo), record) or attitude.reason(repo, record)
            any_closed = any_closed or bool(closed)
            emit({**record, "closed_to_us": closed})
        elif a.responsiveness:
            emit(health.responsiveness(repo, refresh=a.refresh))
        else:
            emit(health.run(repo, a.days, CONFIG["github_user"]))
    return 1 if any_closed else 0


def cmd_retro(a):
    from factory.oss import retro

    emit(retro.run(CONFIG["github_user"], a.since))


def cmd_watch(a):
    from factory.oss import watch

    try:
        report = watch.run(repos=a.repo, since=a.since, dry_run=a.dry_run)
    except ValueError as error:
        raise SystemExit(str(error)) from None
    for line in watch.summary(report):
        print(line)
    return 1 if any(row["status"] == "error" for row in report["repos"]) else 0


def cmd_policy(a):
    from factory.oss import policy

    if a.note and not a.endorse:
        raise SystemExit("--note goes with --endorse")
    result = policy.refresh(a.repo)
    if a.endorse:
        try:
            policy.endorse(result, a.note)
        except ValueError as error:
            raise SystemExit(str(error)) from None
    result["owner_endorsed"] = policy.endorsed(result)
    result["automation_blockers"] = policy.blockers(result)
    emit(result)
    return 2 if result["automation_blockers"] else 0


READ_HELP = "an open PR that matches a keyword or changes the same place but is other work: its number and what it changes instead, after reading its diff"


def readings(values):
    """{PR number: why it is other work} from `--read 512='it changes the docs of ...'`."""
    found = {}
    for value in values or []:
        number, _, reason = value.partition("=")
        number, reason = number.strip().lstrip("#"), " ".join(reason.split())
        if not number.isdigit() or len(reason) < 30:
            raise SystemExit(f"--read takes the PR number and a sentence on what that PR changes instead: --read 512='...'; got {value!r}")
        found[number] = {"reason": reason, "at": iso()}
    return found


def cmd_qualify(a):
    from factory.oss import policy, qualify

    item = Item(a.item) if a.item else None
    read = {**((item.meta.get("other_work") if item else None) or {}), **readings(a.read)}
    if "#" in normalize_ref(a.ref):
        repo, num = split_ref(a.ref)
        discussion = a.discussion or "/discussions/" in a.ref
        result = qualify.run(repo, num, a.keyword or [], "discussion" if discussion else "issue", read)
    elif re.fullmatch(r"[\w.-]+/[\w.-]+", a.ref):
        if not a.keyword:
            raise SystemExit("a repository without an issue needs --keyword terms that a competing PR would contain")
        result = qualify.run(a.ref, None, a.keyword, "none", read)
    else:
        raise SystemExit(f"expected owner/repo#number, an issue URL, or owner/repo with --keyword; got {a.ref!r}")
    target = repo if "#" in normalize_ref(a.ref) else a.ref
    rules = policy.current(target)
    blocked = policy.blockers(rules) + qualify.standing(target, result, chosen=bool(a.item), meta=item.meta if item else qualify.route(rules, a.question))
    if blocked:
        result["verdict"] = "skip"
        result.setdefault("skip", []).extend(blocked)
    result["policy"] = rules
    if item:
        write_json(item.file("policy.json"), rules)
        write_json(item.file("qualify.json"), result)
        if a.read:
            item.meta["other_work"] = {**read, **(result.get("read") or {})}
            for number, reading in item.meta["other_work"].items():
                if not reading.get("head"):
                    reading["head"] = gh_json("api", f"repos/{target}/pulls/{number}")["head"]["sha"]
            item.save()
    emit(result)
    return 0 if result["verdict"] == "ok" else 2


def cmd_park(a):
    item = Item(a.item)
    reason = " ".join(a.reason.split())
    if len(reason) < 20:
        raise SystemExit("give the evidence-backed reason as a sentence: what was found and what would reopen the item")
    if reviewer.out() and re.search(r"review(?:er|_model| model)|quota|评审|额度", reason, re.I):
        raise SystemExit(reviewer.told() + "; go on with other work")
    meta = item.meta
    if meta.get("status") in {"merged", "closed", "dropped", "abandoned"}:
        raise SystemExit(f"the item is already {meta['status']}; nothing to park")
    if a.waits_for:
        meta["waits_for"] = a.waits_for
    elif (read_json(item.file("redgreen.json")) or {}).get("green_exit") == 0:
        raise SystemExit("this change is finished: its regression fails without it and passes with it. Name what it waits for with "
                         "--waits-for: owner, maintainer, upstream (a competing PR or a closed issue) or defect (in the change). A check "
                         "that cannot run here, a failed rerun or a stale review is no reason to park: docs/repairs.md, \"Finish what is built\"")
    key = "blocked_reason" if a.blocked else "parked_reason"
    meta.update(status="blocked" if a.blocked else "parked", parked_at=iso())
    meta[key] = reason
    if a.reopen_when:
        meta["reopen_when"] = " ".join(a.reopen_when.split())
    item.save()
    emit({"item": str(item.dir), "status": meta["status"], key: reason})


def keep_place(item_dir, meta):
    """Save a new item, which keeps its place in the repository from now on, or say why there is none for it. Two scouts never
    take the last place together."""
    from factory.oss import lanes, plan

    with leases.publication(meta["repo"]):
        if (item_dir / "item.json").exists():
            return None
        others = plan.under_way().get(plan.canonical(meta["repo"]).lower(), [])
        held = lanes.closed(meta) or plan.no_place(meta, plan.repo_rows(meta["repo"]), others)
        if not held:
            item_dir.mkdir(parents=True, exist_ok=True)
            write_json(item_dir / "item.json", meta)
        return held


def prepare_clone(repo, clone, base, branch):
    fresh = not clone.exists()
    if fresh:
        clones.ensure_repo(repo, clone)
    git(clone, "config", "user.name", CONFIG["git_name"])
    git(clone, "config", "user.email", CONFIG["git_email"])
    git(clone, "fetch", "--quiet", "origin", base)
    if not git(clone, "branch", "--list", branch):
        git(clone, "branch", branch, f"origin/{base}")
    if fresh:
        git(clone, "checkout", "--quiet", branch)


def where_from(a, repo, num):
    """The origin of a new item. A maintainer's word goes before everything else that was given; then come the lead that a person
    stands behind, the issue, the lead of our own, the message it answers and --origin."""
    from factory.core import nextaction
    from factory.oss import lanes

    found, lead = [], {}
    if a.lead:
        lead = nextaction.lead_named(repo, a.lead)
        if lead is None:
            raise SystemExit(f"{nextaction.leads_path(repo)} has no lead {a.lead!r}; copy its title from the task note")
        if lanes.leads_only(repo) and not lead.get("checked"):
            raise SystemExit(f"nobody checked the lead {a.lead!r}, and {repo} takes checked leads only")
        found.append(origins.read(lead))
    if a.answers:
        for message in messages.pick(a.answers, messages.load()):
            messages.check_project(message, repo)
            found.append({"kind": "maintainer" if message["role"] == "maintainer" else "report", "url": message["url"]})
    if a.origin:
        found.append(a.origin)
    for origin in found:
        if origin["kind"] == "maintainer":
            return origin
    if num and not origins.asked(lead):
        return {"kind": "report", "url": f"https://github.com/{repo}/{'discussions' if a.discussion else 'issues'}/{num}"}
    if not found:
        raise SystemExit("an item without an issue needs --lead, or --origin report=<link>, maintainer=<link>, use or code-reading: where it comes from")
    return found[0]


def branch_of(repo, branch, item_dir):
    """The PR of another item that has this branch in our fork. Until every item had its own checkout, the second one went on in the
    first one's branch."""
    from factory.core import nextaction
    from factory.oss import plan

    for row in plan.repo_rows(repo):
        meta = nextaction.saved_meta(row["item"]) if row.get("item") else None
        if meta and meta.get("branch") == branch and nextaction.local_path(row["item"]) != item_dir.resolve():
            return row["url"]
    return None


def cmd_new(a):
    from factory.oss import policy, qualify, radar, rivals

    if "#" in normalize_ref(a.ref):
        repo, num = split_ref(a.ref)
        target = "discussion" if a.discussion or "/discussions/" in a.ref else "issue"
    else:
        repo, num, target = a.ref, None, "none"
        if not a.keyword:
            raise SystemExit("an item without an issue needs --keyword terms for the collision check")
    places = [rivals.place(text) for text in a.touches or []]
    came_from = where_from(a, repo, num)
    day = dt.date.today().isoformat()
    item_dir = path_from_config("runs_dir") / day / "-".join(str(x) for x in (repo.split("/")[1], num, a.slug) if x is not None)
    # An item keeps its checkout for life: proofs name its path, and edits that are not committed lie in it (2026-12-28).
    before = read_json(item_dir / "item.json", None) or {}
    clone = pathlib.Path(before["clone"]) if before.get("repo") == repo and before.get("clone") else clones.own_dir(repo, a.slug, item_dir)
    rules = policy.current(repo)
    base = a.base or gh_json("api", f"repos/{repo}")["default_branch"]
    branch = f"contrib/{a.slug}"
    if taken := branch_of(repo, branch, item_dir):
        raise SystemExit(f"{taken} has the branch {branch} in our fork; choose another slug")
    seen = radar.fresh_entry(repo, num) if num else {}
    meta = {
        "line": "oss", "repo": repo, "issue": num, "slug": a.slug, "branch": branch, "base": base,
        "clone": str(clone), "kind": a.kind, "lane": a.lane, "implementer": a.implementer, "status": "preparing",
        "created_at": iso(), "discovered_at": seen.get("seen_at") or iso(), "found_by": "radar" if seen.get("status") == "go" else "scout",
        "test_cmd": None, "test_cwd": ".", "test_files": [], "keywords": a.keyword or [],
        "no_test_reason": None, "comment_justification": None, "allow_lockfile": False, "title_pattern": None,
        "ai_disclosure": None, "ai_disclosure_lines": [], "precondition_met": None,
        "target": target, "origin": came_from, "schema": 2, "required_checks": [], "tags": [], "closed_format": None,
        **({} if num else qualify.route(rules, a.question)), **({"lead": a.lead} if a.lead else {}),
    }
    made = not (item_dir / "item.json").exists()
    held = keep_place(item_dir, meta)
    if held:
        print(f"no item made: {held}")
        return 2
    try:
        prepare_clone(repo, clone, base, branch)
    except BaseException:
        if made:
            (item_dir / "item.json").unlink(missing_ok=True)  # give the place back; the same command makes the item again
        raise
    templates = ROOT / "lines" / "oss" / "templates"
    for t in templates.glob("*.md"):
        destination = item_dir / t.name
        if t.name in ("review.md", "issue.md") or (t.name in ("design.md", "proposal.md") and a.kind != "large"):
            continue
        if not destination.exists():
            shutil.copy(t, destination)
    q = qualify.run(repo, num, a.keyword or [], target, readings(a.read))
    if places:
        try:
            q = rivals.early(q, rivals.before(repo, clone, f"origin/{base}", a.touches), readings(a.read))
        except CommandError as error:
            print(f"touches: open PRs at the same place were not read, look for them yourself: {error}")
    learned = {**({"other_work": q["read"]} if q.get("read") else {}), **({"touches": a.touches} if places else {})}
    if learned:
        write_json(item_dir / "item.json", {**read_json(item_dir / "item.json"), **learned})
    closed = qualify.standing(repo, q, meta=read_json(item_dir / "item.json"))
    if closed:
        q["verdict"] = "skip"
        q.setdefault("skip", []).extend(closed)
    write_json(item_dir / "qualify.json", q)
    write_json(item_dir / "policy.json", rules)
    messages.bind(a.answers, Item(item_dir))
    print(f"item: {item_dir}\nclone: {clone}\nbranch: {branch} (from origin/{base})\nqualify: {q['verdict']} {q['skip'] or ''}")
    if not places:
        print("touches: none named, so nobody looked for an open PR on the same lines; rerun with --touches <file>:<from>-<to>")
    # An older clone may be shared with a worker or reviewer on another branch, so it is never switched here (2026-11-08: edits landed on the wrong branch twice).
    current = git(clone, "branch", "--show-current").strip()
    if current != branch:
        print(f"checkout: the clone is on {current or 'a detached HEAD'}; run `git -C {clone} checkout {branch}` once nothing else uses the clone, before editing")
    return 0 if q["verdict"] == "ok" else 2


def cmd_redgreen(a):
    from factory.core import redgreen

    item = Item(a.item)
    clones.ensure(item)
    result = redgreen.run(item, timeout=a.timeout)
    emit(result)
    return 0 if result["ok"] else 1


def cmd_slop(a):
    from factory.core import slop

    item = Item(a.item)
    clones.ensure(item)
    result = slop.check(item)
    emit(result)
    return 0 if result["ok"] else 1


def cmd_scan_repo(a):
    from factory.core import scan_repo

    result = scan_repo.run(a.path, a.allow_file, a.artifact)
    emit(result)
    return 0 if result["ok"] else 1


def cmd_gate(a):
    from factory.core import gate

    item = Item(a.item)
    clones.ensure(item)
    mode = getattr(a, "mode", None)
    rep, result = gate.run(item, mode=mode, with_approval=a.approval)
    print(rep.text())
    print(f"\nGATE {'PASS' if result['ok'] else 'FAIL'} at {result['head_sha'][:12]}")
    if result["ok"] and not a.approval and mode in (None, "review") and item.meta.get("status") == "preparing":
        item.meta["status"] = "ready"
        item.save()
    return 0 if result["ok"] else 1


def cmd_approve(a):
    from factory.core import provenance

    item = Item(a.item)
    head = item.head_sha()
    standing = (CONFIG.get("standing_approval_note") or "").strip()
    by = "standing" if standing and a.note.strip().startswith(standing) else "user"
    provenance.keep_published(item)
    write_json(item.file("approval.json"), {"at": iso(), "head_sha": head, "pr_sha256": _sha(item.file("pr.md")), "by": by, "note": a.note})
    item.meta["status"] = "approved"
    item.save()
    print(f"approved {item.dir.name} at {head[:12]}")


def _sha(path):
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def publication_findings(item, label, text):
    from factory.core import leaks, privacy
    from factory.core.slop import prose_findings

    fails, soft = prose_findings(label, text, allow=tuple(item.meta.get("sensitive_allow", [])))
    fails += leaks.scan(text=text, item_dir=item.dir, label=label)
    return [privacy.redact(f) for f in fails], [privacy.redact(s) for s in soft]


def cmd_strip_image(a):
    from factory.core import images

    try:
        images.strip(a.files)
    except (OSError, ValueError):
        raise SystemExit("strip-image: unreadable or invalid image; nothing published") from None
    return 0


def owner_typed(item, name):
    """Whether this file holds a reply the owner sent by mail: named after a request of this item, with the words that
    the mailbus received for it."""
    from factory.core import mailbus

    request = re.fullmatch(r"owner-reply-(r\d+)\.md", name)
    return bool(request) and item.file(name).is_file() and mailbus.received(request[1].upper(), item.dir, item.file(name).read_text())


def fit_to_post(item, kind, path):
    """Refuse text that is too long, misses the reproduction or the idea of the fix, or labels itself as made by AI
    (owner, 2026-12-23). What the owner typed goes out as it is."""
    from factory.core.slop import disclosure_demanded, text_findings

    if owner_typed(item, path.name):
        return
    found = text_findings(kind, path.name, path.read_text(), demanded=kind == "issue" and disclosure_demanded(item, "issue"))
    if found:
        raise SystemExit("\n".join(found))


def owner_words_only(item, name):
    """Refuse agent-written text where people want a person's own words: on an email-hitl lane, or in a thread where a
    maintainer said so."""
    from factory.oss import followup, lanes

    if owner_typed(item, name):
        return
    meta = item.meta
    asked = followup.person_asked([meta.get("pr_url"), meta.get("tracking_issue"), *followup.posted_urls(meta)])
    if not asked and lanes.prose_mode(meta["repo"]) != "email-hitl":
        return
    why = f"{asked['by']} asked for a person in {asked['url']}" if asked else f"the lane of {meta['repo']} is email-hitl"
    raise SystemExit(f"{name} not accepted: {why}, so nothing written by an agent is posted there. Ask the owner with bin/factory mail "
                     f"request-reply --item {item.dir} --thread <issue URL>, or --quote '<their words>' for a pull request (docs/repairs.md)")


def cmd_approve_proposal(a):
    item = Item(a.item)
    proposal = item.file(a.file)
    if not proposal.exists():
        raise SystemExit(f"{a.file} missing")
    owner_words_only(item, a.file)
    fit_to_post(item, {"proposal.md": "proposal", "issue.md": "issue"}.get(a.file, "reply"), proposal)
    write_json(item.file(f"approval-{proposal.stem}.json"), {"at": iso(), "sha256": _sha(proposal), "by": "user", "note": a.note})
    print(f"approved {a.file} for {item.dir.name}")


def asks_first(item):
    return (read_json(item.file("value-review.json"), {}) or {}).get("verdict") == "propose"


def new_question(item):
    """Why this repository gets no new question from us now; None when its proposal window has room."""
    from factory.oss import attitude, health, plan

    repo = item.meta["repo"]
    marked = attitude.suspected(repo, health.saved_recency(repo)) and plan.idle_reason(repo, plan.repo_rows(repo), health.saved_recency(repo))
    return marked or plan.question_held(repo)


def one_question_at_a_time(command):
    """Two sessions must not both find room in the window of a repository and both ask."""
    @functools.wraps(command)
    def locked(a):
        from factory.core import leases

        with leases.publication("questions-" + Item(a.item).meta["repo"]):
            return command(a)
    return locked


@one_question_at_a_time
def cmd_open_issue(a):
    from factory.core import prereview
    item = Item(a.item)
    meta, draft = item.meta, item.file(a.file)
    owner_words_only(item, draft.name)
    held = prereview.block_reason(item, "open-issue", text_file=draft)
    if not held and not meta.get("tracking_issue"):
        messages.bind(a.answers, item)
        held = messages.held(meta["repo"], item) or new_question(item)
    if held:
        raise SystemExit(held)
    approval = read_json(item.file(f"approval-{draft.stem}.json"))
    if not approval or approval["sha256"] != _sha(draft):
        raise SystemExit(f"{a.file} not approved in its current form; run approve-proposal --file {a.file}")
    fit_to_post(item, "issue", draft)
    text = draft.read_text().strip()
    fails, soft = publication_findings(item, draft.name, text)
    if fails or len(soft) > CONFIG["limits"]["max_soft_slop_hits"]:
        raise SystemExit(f"{a.file} fails hygiene: " + "; ".join(fails + soft))
    first, _, rest = text.partition("\n")
    title, body = (first[2:].strip(), rest.strip()) if first.startswith("# ") else ((meta.get("issue_title") or "").strip(), text)
    if not title:
        raise SystemExit(f"no title: start {a.file} with '# <title>' or set issue_title in item.json")
    if meta.get("issue_title") and not first.startswith("# "):
        fails, _ = publication_findings(item, "issue_title", title)
        if fails:
            raise SystemExit("issue_title fails hygiene: " + "; ".join(fails))
    if not a.before_fix:
        clones.ensure(item)
        meta = item.meta
    if not a.before_fix and meta.get("branch"):
        ahead = git(item.clone, "rev-list", "--count", f"{item.base_ref}..{meta['branch']}", check=False)
        if not ahead.isdigit() or int(ahead) == 0:
            raise SystemExit("the fix is not built yet: an issue that names the fix invites a faster duplicate PR (L-030). "
                             "Build and gate the item first, or pass --before-fix when the repo wants discussion before code")
    if not a.before_fix:
        from factory.core import gate

        rep, _ = gate.pre_issue(item)
        if not rep.ok:
            raise SystemExit("pre-issue release checks failed; repair the evidence and re-review before opening the issue:\n" + rep.text())
    mine = gh_json("issue", "list", "-R", meta["repo"], "--author", CONFIG["github_user"], "--state", "all", "--search", title, "--json", "url,title") or []
    same = [i["url"] for i in mine if i["title"].strip() == title]
    if same:
        url = same[0]
    else:
        import tempfile

        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
            f.write(body + "\n")
        url = run(["gh", "issue", "create", "-R", meta["repo"], "--title", title, "--body-file", f.name]).stdout.strip().splitlines()[-1]
    if url != meta.get("tracking_issue"):
        meta.update(tracking_issue=url, tracking_issue_at=iso())
    meta.update(status="awaiting-maintainer", issue_asks=a.before_fix or asks_first(item))
    if not meta.get("issue"):
        meta.update(issue=int(url.rstrip("/").rsplit("/", 1)[1]), target="issue", precondition_met=url)
    pr = item.file("pr.md")
    if pr.exists() and "#ISSUE" in pr.read_text():
        pr.write_text(pr.read_text().replace("#ISSUE", f"#{meta['issue']}"))
    meta.setdefault("issues_opened", []).append({"file": draft.name, "url": url, "at": iso()})
    item.save()
    print(url)


def thread_number(meta):
    """The number of the issue or discussion where the item speaks, or None."""
    issue = meta.get("issue") or meta.get("tracking_issue")
    return int(issue.rstrip("/").split("/")[-1].lstrip("#")) if isinstance(issue, str) else issue


@one_question_at_a_time
def cmd_propose(a):
    from factory.core import prereview
    item = Item(a.item)
    meta, proposal = item.meta, item.file(a.file)
    owner_words_only(item, proposal.name)
    held = prereview.block_reason(item, "propose", text_file=proposal)
    # Whatever the file is called, our first words in a thread are a question to its maintainers, unless somebody waits for them.
    thread = f"https://github.com/{meta['repo']}/{'discussions' if meta.get('target') == 'discussion' else 'issues'}/{thread_number(meta)}"
    first = not (meta.get("proposal_url") or meta.get("tracking_issue") or meta.get("issue_comments") or messages.on_thread(thread))
    if not held and first:
        held = messages.held(meta["repo"], item, thread=thread) or new_question(item)
    if held:
        raise SystemExit(held)
    approval = read_json(item.file(f"approval-{proposal.stem}.json"))
    if not approval or approval["sha256"] != _sha(proposal):
        raise SystemExit("proposal not approved in its current form; show it to the user and run approve-proposal")
    fit_to_post(item, "proposal" if proposal.name == "proposal.md" else "reply", proposal)
    fails, soft = publication_findings(item, "proposal.md", proposal.read_text())
    if fails or len(soft) > CONFIG["limits"]["max_soft_slop_hits"]:
        raise SystemExit("proposal fails hygiene: " + "; ".join(fails + soft))
    me = CONFIG["github_user"].lower()
    body = proposal.read_text().strip()
    issue = thread_number(meta)
    if not issue:
        raise SystemExit("item has neither issue nor tracking_issue; nowhere to post the proposal")
    if meta.get("target") == "discussion":
        from factory.oss import qualify

        q = qualify.run_discussion(meta["repo"], meta["issue"])
        owner, name = meta["repo"].split("/")
        query = "query($o:String!,$n:String!,$num:Int!){repository(owner:$o,name:$n){discussion(number:$num){comments(first:100){nodes{url body author{login}}}}}}"
        nodes = gh_json("api", "graphql", "-f", f"query={query}", "-F", f"o={owner}", "-F", f"n={name}", "-F", f"num={meta['issue']}")["data"]["repository"]["discussion"]["comments"]["nodes"]
        mine = [c for c in nodes if (c.get("author") or {}).get("login", "").lower() == me and c["body"].strip() == body]
        if mine:
            url = mine[0]["url"]
        else:
            mutation = "mutation($id:ID!,$body:String!){addDiscussionComment(input:{discussionId:$id,body:$body}){comment{url}}}"
            url = gh_json("api", "graphql", "-f", f"query={mutation}", "-f", f"id={q['node_id']}", "-f", f"body={body}")["data"]["addDiscussionComment"]["comment"]["url"]
    else:
        comments = gh_json("api", f"repos/{meta['repo']}/issues/{issue}/comments", "--paginate") or []
        mine = [c for c in comments if c["user"]["login"].lower() == me and c["body"].strip() == body]
        if mine:
            url = mine[0]["html_url"]
        else:
            url = run(["gh", "issue", "comment", str(issue), "-R", meta["repo"], "--body-file", str(proposal)]).stdout.strip()
    if first or proposal.name == "proposal.md" and not meta.get("tracking_issue"):
        # The time of the first question stays: answers count from there, and a reworded one must not erase them.
        meta.update(proposal_url=url, proposal_at=meta.get("proposal_at") or iso(), status="awaiting-maintainer")
    else:
        meta.setdefault("issue_comments", []).append({"file": proposal.name, "url": url, "at": iso()})
    item.save()
    messages.answered(url)
    print(url)


def cmd_answered(a):
    """Record what follows from a maintainer's answer to our question. Until then the answer stays a pending action."""
    from factory.oss import plan, questions, radar

    item = Item(a.item)
    meta, note = item.meta, " ".join(a.note.split())
    asked = plan.proposal(item.dir, meta, plan.maintainer_replies())
    if not asked or not asked["answers"]:
        raise SystemExit("no saved maintainer answer to a question of this item; run bin/factory next --refresh first")
    if asked["ended"] or asked["pr"]:
        raise SystemExit(f"the item is already {meta['status']}" + (f" with {meta['pr_url']}" if meta.get("pr_url") else ""))
    if len(note) < 20:
        raise SystemExit("--note quotes what the maintainer wants, or why nothing is built")
    issue = asked["url"].split("#", 1)[0]
    if a.decision == "build" and (offers := messages.offers(issue)):
        raise SystemExit("somebody else waits for our word in this issue; answer them before building: " + messages.quoted(offers[0]))
    if a.decision == "clarify":
        ours = [parse_iso(comment["at"]) for comment in meta.get("issue_comments", []) if comment.get("at")]
        if not ours or max(ours) < asked["answers"][-1]:
            raise SystemExit("clarify means that we asked back: post the question first (approve-proposal and propose --file)")
        meta.update(status="awaiting-maintainer", issue_asks=asked["own"])
    elif a.decision == "drop":
        meta.update(status="dropped", dropped_at=iso(), dropped_reason=note)
    else:
        value = item.file("value-review.json")
        if (read_json(value, {}) or {}).get("verdict") == "propose":
            value.rename(item.file(f"value-review-propose-{dt.date.today():%Y%m%d}.json"))
        meta["status"] = "preparing"
    if meta["status"] != "dropped":
        for field in ("parked_at", "parked_reason", "blocked_reason", "reopen_when", "waits_for"):
            meta.pop(field, None)
    changed = questions.settle(issue, a.decision) if asked["own"] else None
    for field in ("unanswered_at", "unanswered_since"):
        meta.pop(field, None)
    meta["answer"] = {"decision": a.decision, "at": iso(), "url": issue, "note": note}
    item.save()
    if a.decision == "build":
        messages.bind_answer(issue, item)
        repo, number = split_ref(issue)
        title = (read_json(item.file("qualify.json"), {}) or {}).get("title") or meta["slug"]
        radar.go_ahead(repo, number, issue, title, "a maintainer agreed: " + note)
    emit({"item": str(item.dir), "status": meta["status"], "answer": meta["answer"], **({"our_issue": changed} if changed else {})})


def cmd_close_unanswered(a):
    """Close the questions and issues of ours that nobody answered in time; the radar does it every hour."""
    from factory.oss import questions

    emit(questions.close_lapsed(dry_run=a.dry_run))


def cmd_approve_reply(a):
    item = Item(a.item)
    reply = item.file(a.file)
    if not reply.exists():
        raise SystemExit(f"{reply} missing")
    owner_words_only(item, reply.name)
    fit_to_post(item, "reply", reply)
    write_json(item.file(f"approval-{reply.stem}.json"), {"at": iso(), "sha256": _sha(reply), "by": "user", "note": a.note})
    print(f"approved {reply.name} for {item.dir.name}")


def not_held(item):
    """No answer goes out in a thread that another session is working on."""
    if taken := leases.refusal(item):
        raise SystemExit("not posted: " + taken)


def cmd_reply(a):
    """Post an approved reply on the item's PR. Idempotent: an identical comment is recorded, not reposted."""
    from factory.core import prereview
    from factory.oss import thread_reply

    item = Item(a.item)
    not_held(item)
    meta, reply = item.meta, item.file(a.file)
    held = prereview.block_reason(item, "reply", text_file=reply)
    if held:
        raise SystemExit(held)
    approval = read_json(item.file(f"approval-{reply.stem}.json"))
    if not approval or approval["sha256"] != _sha(reply):
        raise SystemExit(f"{reply.name} not approved in its current form; show it to the user and run approve-reply")
    # Checked again here: the approval may be older than the maintainer's wish for a person or than the text rules.
    owner_words_only(item, reply.name)
    fit_to_post(item, "reply", reply)
    withdrawn = [r for r in meta.get("replies", []) if r.get("withdrawn_at")
                 and (r.get("file") == reply.name or r.get("sha256") == _sha(reply))]
    if withdrawn:
        # A comment the owner had deleted stays deleted: no repost, no substitute (vercel/ai #24322, 2026-11-25).
        raise SystemExit(f"{reply.name} was withdrawn on {withdrawn[0]['withdrawn_at']} ({withdrawn[0].get('withdrawn_reason', 'owner')}); "
                         "do not repost it or post a replacement")
    fails, soft = publication_findings(item, reply.name, reply.read_text())
    if fails or len(soft) > CONFIG["limits"]["max_soft_slop_hits"]:
        raise SystemExit(f"{reply.name} fails hygiene: " + "; ".join(fails + soft))
    print(thread_reply.comment(item, reply.name, reply.read_text().strip(), force=a.force))


def cmd_submit(a):
    from factory.core import clean
    from factory.oss import submit

    item = Item(a.item)
    messages.bind(a.answers, item)
    clones.ensure(item)
    result = submit.run(item, dry_run=a.dry_run, draft=a.draft)
    if "report" in result:
        print(result.pop("report"))
    if result["ok"] and not a.dry_run:
        result["deps_removed"] = clean.after_submit(item)
    emit(result)
    return 0 if result["ok"] else 1


def cmd_followup(a):
    from factory.core import notify
    from factory.oss import followup

    actions = followup.run() + followup.waiting_issues()
    for line in actions:
        print(line)
    if not actions:
        print("nothing needs attention")
    elif a.notify:
        notify.send(f"{len(actions)} PR updates need you: " + actions[0][:150])


def cmd_clean(a):
    from factory.core import clean

    emit(clean.run_clean(prune=a.prune, dry_run=a.dry_run))


def cmd_ledger(a):
    from factory.core import ledger

    rows = ledger.load()
    ledger.render(rows)
    print((ROOT / "ledger" / "README.md").read_text())


def cmd_recorded(a):
    from factory.core import ledger
    from factory.util import iso

    with ledger.locked():
        rows = ledger.load()
        missing = [url for url in a.urls if not ledger.find(rows, url)]
        if missing:
            raise SystemExit(f"not in the ledger: {', '.join(missing)}")
        for url in a.urls:
            row = ledger.find(rows, url)
            if not ledger.adopted(row):
                raise SystemExit(f"{url} is {row['status']}, not merged")
            row["recorded_at"] = iso()
        ledger.save(rows)
    print(f"recorded {len(a.urls)}")


def cmd_lesson(a):
    from factory.core import ledger, lessons

    add = getattr(lessons, "add_legacy", ledger.add_lesson)
    lid = add(a.title, a.rule, a.scope, a.source or a.pr or "", a.enforced_by, a.status, a.pr)
    print(lid)


def cmd_status(a):
    from factory.core import ledger, rulelock, rulerequests

    rows = ledger.load()
    by = {}
    for r in rows:
        by.setdefault(r["status"], []).append(r["url"])
    items = {}
    for meta_path in sorted(path_from_config("runs_dir").glob("*/*/item.json")):
        meta = read_json(meta_path)
        items.setdefault(meta.get("status", "?"), []).append(str(meta_path.parent.relative_to(ROOT)))
    emit({"prs": by, "items": items, "missing_lessons": [r["url"] for r in ledger.missing_lessons(rows)],
          "rule_requests": rulerequests.waiting(),
          "rule_changes": [{key: change[key] for key in ("id", "sessions", "paths", "items")} for change in rulelock.open_changes()]})


def cmd_notify(a):
    from factory.core import notify

    notify.send(a.message)
    if not a.owner_step:
        return 0
    result = notify.ask_owner(a.message, a.owner_step, a.another_step)
    if result.get("pr_over"):
        print("Not queued: the PR in this step is merged or closed, so nobody waits for the owner. Record the outcome and go on. If a "
              "signature would reopen it, give only the link to sign at.")
    if result.get("already_asked"):
        print("Not queued: the owner was asked about this link already (see `earlier`). For a different step there, run it again with --another-step.")
    emit(result)
    return 0 if result["ok"] else 1


def cmd_stop_check(a):
    from factory.core import stopcheck

    return stopcheck.main()


# loop-v2: plan-influence
def cmd_plan(a):
    from factory.oss import plan

    report = plan.run()
    emit(report)
    return 1 if report["errors"] else 0


def cmd_influence(a):
    from factory.oss import plan

    report = plan.influence(record=a.record)
    emit(report)
    failed = report.get("profile_error") or report.get("record_refused") or any("error" in r for r in report["repos"])
    return 1 if failed else 0
# end loop-v2: plan-influence


# loop-v2: profile-check
def cmd_profile_check(a):
    from factory.oss import profile_readme

    try:
        result = profile_readme.run(a.readme)
    except ValueError as error:
        raise SystemExit(f"profile-check refused: {error}") from None
    emit(result)
    return 0 if result["ok"] else 1
# end loop-v2: profile-check


# loop-v2: commit-lock
def cmd_commit(a):
    from factory.core import commit

    result = commit.run_commit(a.message, a.path or [], push=not a.no_push)
    emit(result)
    return 0 if result["ok"] else 1


def cmd_lock(a):
    from factory.core import shiftlock

    generation = getattr(a, "generation", None)
    options = {"generation": generation} if generation is not None or a.action == "renew" else {}
    result = shiftlock.run(a.action, a.owner, a.ttl_hours, a.force, **options)
    emit(result)
    return 0 if result["ok"] else 1
# end loop-v2: commit-lock


# loop-v2: ship
def cmd_ship(a):
    from factory.oss import ship

    if a.answers:
        messages.bind(a.answers, Item(ship.locate(a.item)))
    result = ship.run(a.item, dry_run=a.dry_run)
    emit(result)
    return 0 if result["ok"] and not result["warnings"] else 1
# end loop-v2: ship


# loop-v2: followup-threads
def cmd_thread_reply(a):
    """Post an approved reply inside an inline review thread. Idempotent within that thread."""
    from factory.core import prereview
    from factory.oss import thread_reply

    item = Item(a.item)
    not_held(item)
    held = prereview.block_reason(item, "reply", text_file=item.file(a.file))
    if held:
        raise SystemExit(held)
    name, text = thread_reply.approved_text(item, a.file)
    owner_words_only(item, name)
    fit_to_post(item, "reply", item.file(name))
    fails, soft = publication_findings(item, name, text)
    if fails or len(soft) > CONFIG["limits"]["max_soft_slop_hits"]:
        raise SystemExit(f"{name} fails hygiene: " + "; ".join(fails + soft))
    print(thread_reply.run(item, name, text.strip(), a.comment_id, force=a.force))
# end loop-v2: followup-threads


# loop-v2: clone-heal
def cmd_clone_heal(a):
    from factory.core import clone_heal

    result = clone_heal.heal(a.clone, dry_run=a.dry_run)
    emit(result)
    return 0 if result["ok"] else 1
# end loop-v2: clone-heal


# loop-v3: repo-rename
def cmd_repo_renames(a):
    from factory.core import repos

    if not a.check:
        repos.renames()
        emit({"repo_renames": CONFIG.get("repo_renames", {})})
        return 0
    result = repos.check()
    emit(result)
    return 0 if result["ok"] else 1
# end loop-v3: repo-rename


def cmd_footer_removal(a):
    from factory.oss import footer

    if a.action == "plan":
        result = footer.plan(a.dir)
    elif a.action == "apply":
        result = footer.apply(a.dir, dry_run=a.dry_run, limit=a.limit)
    else:
        result = footer.verify(a.dir)
    emit(result)
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] in (["gh"], ["push"]):
        from factory.core import publication

        return publication.main(argv[0], argv[1:])
    p = argparse.ArgumentParser(prog="factory", description="Open-source contribution factory")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("gh", help="scan exact gh arguments before publication; [-C repo] [--item item] [--] <gh args>")
    sub.add_parser("push", help="scan exact git push updates; [-C repo] [--item item] [--] <push args>")
    sub.add_parser("doctor", help="check the environment").set_defaults(fn=cmd_doctor)
    s = sub.add_parser("strip-image", help="remove image metadata without re-encoding pixels")
    s.add_argument("files", nargs="+")
    s.set_defaults(fn=cmd_strip_image)

    s = sub.add_parser("health", help="repo merge stats and AI-flood index")
    s.add_argument("repos", nargs="*")
    s.add_argument("--days", type=int, default=30)
    s.add_argument("--merge-recency", action="store_true",
                   help="when an outside contributor's PR was last merged; exits 1 when the repository is idle")
    s.add_argument("--backtest", action="store_true",
                   help="replay the merge-recency gate and the first-contact cap over ledger PRs, from saved records")
    s.add_argument("--since", help="with --backtest: only PRs opened on or after YYYY-MM-DD")
    s.add_argument("--responsiveness", action="store_true",
                   help="the first-PR test: did maintainers answer outside PRs within unresponsive_days, over a long record")
    s.add_argument("--refresh", action="store_true", help="with --responsiveness, --merge-recency or --backtest: read GitHub again instead of the saved record")
    s.set_defaults(fn=cmd_health)

    s = sub.add_parser("footer-removal", help="remove the factory disclosure line from our published PR bodies (plan, apply, verify)")
    s.add_argument("action", choices=["plan", "apply", "verify"])
    s.add_argument("--dir", required=True, help="private manifest directory outside the repository")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--limit", type=int)
    s.set_defaults(fn=cmd_footer_removal)

    s = sub.add_parser("policy", help="contribution and AI rules of a repo")
    s.add_argument("repo")
    s.add_argument("--endorse", action="store_true",
                   help="coordinator only: record that the owner's standing endorsement covers the repo's current AI-policy rules, "
                        "which may only ask a person to take responsibility for or review AI work")
    s.add_argument("--note", help="with --endorse: which rules ask for that and why nothing else is restricted")
    s.set_defaults(fn=cmd_policy)

    s = sub.add_parser("qualify", help="is owner/repo#N still free and worth it")
    s.add_argument("ref")
    s.add_argument("--keyword", action="append")
    s.add_argument("--discussion", action="store_true", help="N is a GitHub Discussion, not an issue")
    s.add_argument("--item")
    s.add_argument("--read", action="append", metavar="PR=WHY", help=READ_HELP)
    s.add_argument("--question", action="store_true", help="the change begins with an issue or a question of ours, which has a place of its own")
    s.set_defaults(fn=cmd_qualify)

    s = sub.add_parser("new", help="start an item: clone, branch, item dir, qualify, policy")
    s.add_argument("ref")
    s.add_argument("--slug", required=True)
    s.add_argument("--kind", choices=["small", "large"], default="small")
    s.add_argument("--lane", default="")
    s.add_argument("--base")
    s.add_argument("--implementer", default="", help="model/agent that writes the code")
    s.add_argument("--discussion", action="store_true", help="N is a GitHub Discussion, not an issue")
    s.add_argument("--origin", type=origins.argument, metavar="KIND[=LINK]",
                   help="where the work comes from: report=<link>, maintainer=<link>, use or code-reading. An issue, --lead and --answers say it themselves; "
                        "the PR text may not claim another")
    s.add_argument("--keyword", action="append", help="terms a competing PR would contain (required without an issue)")
    s.add_argument("--read", action="append", metavar="PR=WHY", help=READ_HELP)
    messages.answers_option(s)
    s.add_argument("--question", action="store_true", help="the change begins with an issue or a question of ours, which has a place of its own")
    s.add_argument("--lead", metavar="TITLE", help="the checked lead (ledger/leads) this item takes, by its title")
    s.add_argument("--touches", action="append", metavar="FILE[:FROM-TO]", help="where the change will go, to find open PRs that were there before us")
    s.set_defaults(fn=cmd_new)

    s = sub.add_parser("redgreen", help="prove the test fails without the fix and passes with it")
    s.add_argument("item")
    s.add_argument("--timeout", type=int, default=1800)
    s.set_defaults(fn=cmd_redgreen)

    s = sub.add_parser("slop", help="diff and prose hygiene")
    s.add_argument("item")
    s.set_defaults(fn=cmd_slop)

    s = sub.add_parser(
        "scan-repo", help="scan HEAD, all-ref history and untracked non-ignored files before publishing",
        epilog="Placeholder hosts include reserved domains, uppercase labels and labels containing your/example. "
        "Binary files require review; shallow history cannot pass. "
        "Local config private_terms and private_repos are never printed.",
    )
    s.add_argument("path")
    s.add_argument("--allow-file", help='JSON array of {"string": "exact match", "reason": "why it is fake"}')
    s.add_argument("--artifact", action="append", metavar="file", help="also scan a .tar.gz/.tgz/.tar/.zip/.whl archive without extracting (repeatable)")
    s.set_defaults(fn=cmd_scan_repo)

    s = sub.add_parser("gate", help="all checks an item must pass before a human sees it")
    s.add_argument("item")
    s.add_argument("--approval", action="store_true", help="use release mode, including coordinator review and human approval")
    s.add_argument("--mode", choices=["prepare", "review", "release"], help="check preparation, independent review (default), or release")
    s.set_defaults(fn=cmd_gate)

    s = sub.add_parser("approve", help="record the user's approval for the current head (only after they said yes)")
    s.add_argument("item")
    s.add_argument("--note", required=True, help="the user's words")
    s.set_defaults(fn=cmd_approve)

    s = sub.add_parser("approve-proposal", help="record the user's approval of proposal.md (or --file) as it is now")
    s.add_argument("item")
    s.add_argument("--file", default="proposal.md")
    s.add_argument("--note", required=True)
    s.set_defaults(fn=cmd_approve_proposal)

    s = sub.add_parser("answered", help="record what follows from a maintainer's answer to our question: build it, ask back, or drop it")
    s.add_argument("item")
    choice = s.add_mutually_exclusive_group(required=True)
    for name, text in (("build", "they agree or say how: a PR is due in two hours"), ("clarify", "we asked back in the thread and wait again"),
                       ("drop", "nothing of ours follows")):
        choice.add_argument(f"--{name}", dest="decision", action="store_const", const=name, help=text)
    s.add_argument("--note", required=True, help="the maintainer's words that decide it, or why nothing is built")
    s.set_defaults(fn=cmd_answered)

    s = sub.add_parser("close-unanswered", help="close our questions and issues that nobody answered in time; the radar does it every hour")
    s.add_argument("--dry-run", action="store_true", help="only list them")
    s.set_defaults(fn=cmd_close_unanswered)

    s = sub.add_parser("propose", help="post the approved proposal.md (or --file) as an issue or discussion comment (idempotent)")
    s.add_argument("item")
    s.add_argument("--file", default="proposal.md")
    s.set_defaults(fn=cmd_propose)

    s = sub.add_parser("open-issue", help="open the approved issue.md (or --file) as a new issue in the item's repo (idempotent)")
    s.add_argument("item")
    s.add_argument("--file", default="issue.md")
    s.add_argument("--before-fix", action="store_true", help="discussion before code: only the current issue text approval is required, not code release checks")
    messages.answers_option(s)
    s.set_defaults(fn=cmd_open_issue)

    s = sub.add_parser("approve-reply", help="record the user's approval of a reply file as it is now")
    s.add_argument("item")
    s.add_argument("--file", default="reply.md")
    s.add_argument("--note", required=True)
    s.set_defaults(fn=cmd_approve_reply)

    s = sub.add_parser("reply", help="post an approved reply on the item's PR (idempotent)")
    s.add_argument("item")
    s.add_argument("--file", default="reply.md")
    s.add_argument("--force", action="store_true", help="override closed/merged PR or changed/missing recorded head checks")
    s.set_defaults(fn=cmd_reply)

    s = sub.add_parser("submit", help="fork, push, open the PR")
    s.add_argument("item")
    s.add_argument("--dry-run", action="store_true", help="no push or PR/issue writes; read-only GitHub calls and fetch may run and refresh item caches (gate.json, slop.json, policy.json, qualify.json); may restore a released clone and remove its release record from item.json; no other item or ledger changes")
    s.add_argument("--draft", action="store_true")
    messages.answers_option(s)
    s.set_defaults(fn=cmd_submit)

    s = sub.add_parser("retro", help="phase retrospective numbers for our PRs since a date")
    s.add_argument("--since", required=True, help="YYYY-MM-DD, first creation date counted")
    s.set_defaults(fn=cmd_retro)

    from factory.oss import watch

    s = sub.add_parser("watch", help="read-only delta scan for opportunities in watched repos", description=watch.HELP)
    s.add_argument("--repo", action="append", help="limit to this watched repo (repeatable)")
    s.add_argument("--since", help="override the cursor with an ISO timestamp including timezone")
    s.add_argument("--dry-run", action="store_true", help="write the report without advancing cursors")
    s.set_defaults(fn=cmd_watch)

    s = sub.add_parser("followup", help="CI, reviews and comments on open PRs")
    s.add_argument("--notify", action="store_true")
    s.set_defaults(fn=cmd_followup)

    s = sub.add_parser("clean", help="drop dependency and build output; idle clones use clone release --idle",
                       description="Drop dependency and build output; idle clones are handled by bin/factory clone release --idle.")
    s.add_argument("--prune", action="store_true", help="remove worktrees and clones with no live item and nothing unpushed")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_clean)

    sub.add_parser("ledger", help="render and print the PR ledger").set_defaults(fn=cmd_ledger)

    s = sub.add_parser("recorded", help="mark merged PRs as handled (Private notebook, Teach, queue) so follow-up stops reporting them")
    s.add_argument("urls", nargs="+")
    s.set_defaults(fn=cmd_recorded)

    s = sub.add_parser("lesson", help="record a lesson")
    s.add_argument("action", choices=["add"])
    s.add_argument("--title", required=True)
    s.add_argument("--rule", required=True)
    s.add_argument("--scope", default="global")
    s.add_argument("--source")
    s.add_argument("--enforced-by", default="manual")
    s.add_argument("--status", default="active", choices=["candidate", "active", "disputed", "retired"])
    s.add_argument("--pr")
    s.set_defaults(fn=cmd_lesson)

    sub.add_parser("status", help="items and PRs by status").set_defaults(fn=cmd_status)

    s = sub.add_parser("notify", help="desktop notification; with --owner-step also a line in the next mail to the owner")
    s.add_argument("message")
    s.add_argument("--owner-step", help="the one thing only the owner can do about it (sign, log in, approve, decide what blocks work), with its link; never a report or an optional question")
    s.add_argument("--another-step", action="store_true", help="this step differs from the one the owner was asked for under the same link")
    s.set_defaults(fn=cmd_notify)

    sub.add_parser("stop-check", help="Claude Code Stop hook").set_defaults(fn=cmd_stop_check)

    # loop-v2: plan-influence
    sub.add_parser("plan", help="read-only shift plan: items ready to gate, fix rounds, stale reviews, repo slots").set_defaults(fn=cmd_plan)
    s = sub.add_parser("influence", help="stars, merged count and contributor rank in each repo that merged our work, plus followers")
    s.add_argument("--record", action="store_true", help="append this reading to ledger/influence.jsonl")
    s.set_defaults(fn=cmd_influence)
    # end loop-v2: plan-influence
    # loop-v2: profile-check
    s = sub.add_parser("profile-check", help="read-only: is the GitHub profile README behind the ledger's merges, and is it free of private data")
    s.add_argument("--readme", help="check this local file instead of fetching <github_user>/<github_user> README.md")
    s.set_defaults(fn=cmd_profile_check)
    # end loop-v2: profile-check
    # loop-v2: commit-lock
    s = sub.add_parser("commit", help="commit selected factory records (all tracked changes if omitted; never rules), check size and gitleaks, push")
    s.add_argument("-m", "--message", required=True)
    s.add_argument("--path", action="append", help="commit only these paths inside the factory; what others staged stays staged (repeatable)")
    s.add_argument("--no-push", action="store_true")
    s.set_defaults(fn=cmd_commit)

    s = sub.add_parser("lock", help="shift lock so two sessions never run a shift at the same time")
    s.add_argument("action", choices=["acquire", "renew", "release", "status"])
    s.add_argument("--owner")
    s.add_argument("--generation", help="lock generation returned by acquire")
    s.add_argument("--ttl-hours", type=float, default=4)
    s.add_argument("--force", action="store_true", help="release a lock someone else holds")
    s.set_defaults(fn=cmd_lock)
    # end loop-v2: commit-lock
    # loop-v2: ship
    s = sub.add_parser("ship", help="send one reviewed item: automation disclosure, issue first, gate, standing approval, submit, verify, clean")
    s.add_argument("item", help="path to an item directory under runs/ (from the cwd or the factory root), or the exact name of one")
    s.add_argument("--dry-run", action="store_true", help="no push, PR/issue writes or approvals; read-only GitHub calls and fetch may run and refresh item caches (gate.json, slop.json, policy.json, qualify.json); may restore a released clone and remove its release record from item.json; no other item or ledger changes")
    messages.answers_option(s)
    s.set_defaults(fn=cmd_ship)
    # end loop-v2: ship
    # loop-v2: followup-threads
    s = sub.add_parser("thread-reply", help="post an approved reply inside an inline review thread of the item's PR (idempotent)")
    s.add_argument("item")
    s.add_argument("--comment-id", type=int, required=True, help="id of the thread's first comment (BOT FINDING lines print it)")
    s.add_argument("--file", required=True)
    s.add_argument("--force", action="store_true", help="override closed/merged PR or changed/missing recorded head checks")
    s.set_defaults(fn=cmd_thread_reply)
    # end loop-v2: followup-threads
    # loop-v2: clone-heal
    s = sub.add_parser("clone-heal", help="rebuild a clone missing objects as a blobless clone and carry its contrib/* branches over (L-064)")
    s.add_argument("clone")
    s.add_argument("--dry-run", action="store_true", help="run the checks and report what would happen")
    s.set_defaults(fn=cmd_clone_heal)
    # end loop-v2: clone-heal
    # loop-v3: repo-rename
    s = sub.add_parser("repo-renames", help="print the repo_renames map (old -> current owner/name); --check compares it with GitHub (read-only)")
    s.add_argument("--check", action="store_true", help="ask GitHub for the current name of every ledger repo and report any rename the map lacks; never edits the config")
    s.set_defaults(fn=cmd_repo_renames)
    # end loop-v3: repo-rename

    from factory import extensions

    extensions.register(sub)

    s = sub.add_parser("park", help="park or block an item with its evidence-backed reason")
    s.add_argument("item")
    s.add_argument("--reason", required=True, help="what was found and what would reopen the item")
    s.add_argument("--blocked", action="store_true",
                   help="record status blocked: the item waits on something outside the factory")
    s.add_argument("--reopen-when")
    s.add_argument("--waits-for", choices=("owner", "maintainer", "upstream", "defect"), help="needed once the change is finished")
    s.set_defaults(fn=cmd_park)

    clones.register(sub)
    from factory.core import mailbus, metrics, outcomes, ownerops, prereview, public

    ownerops.register(sub)
    metrics.register(sub)
    public.register(sub)
    mailbus.register(sub)
    prereview.register(sub)
    outcomes.register(sub)
    from factory.oss import census, radar, seen, slo

    census.register(sub)
    messages.register(sub)
    radar.register(sub)
    seen.register(sub)
    slo.register(sub)

    a = p.parse_args(argv)
    if os.environ.get("FACTORY_REVIEW_SESSION"):
        from factory.core import reviewrun

        if a.cmd not in reviewrun.COMMANDS:
            print(f"error: a reviewer session reads and proves; `{a.cmd}` belongs to the coordinator", file=sys.stderr)
            return 3
    try:
        return a.fn(a) or 0
    except CommandError as e:
        print(f"error: {e}", file=sys.stderr)
        return 3

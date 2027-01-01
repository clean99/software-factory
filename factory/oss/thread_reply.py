"""Answer on the item's PR: inside an inline review thread, or in the conversation. A thread is named by its first
comment's id, never by line, because a push moves lines (L-059). The reply file is read once: the approval, the hygiene scan,
the publication guard and the post all see that one snapshot, so a later edit to the file is never published."""
import hashlib
import sys

from factory.core import privacy, publication
from factory.oss import messages
from factory.util import CONFIG, GH_READ_TIMEOUT, GITHUB_URL, gh_json, gh_paginate, iso, read_json, run as execute, split_ref


def approved_text(item, name):
    reply = item.file(name)
    approval = read_json(item.file(f"approval-{reply.stem}.json")) or {}
    try:
        data = publication.read_file(reply)
        text = data.decode("utf-8")
    except (OSError, ValueError):
        data = text = None
    if data is None or approval.get("sha256") != hashlib.sha256(data).hexdigest():
        raise SystemExit(f"{reply.name} not approved in its current form; show it to the user and run approve-reply --file {reply.name}")
    return reply.name, text


def live_pr(repo, number):
    """State and head of the PR through REST: GraphQL has its own quota, and a finished reply waited half an hour for it."""
    pull = gh_json("api", f"repos/{repo}/pulls/{number}", timeout=GH_READ_TIMEOUT)
    return {"state": "MERGED" if pull.get("merged_at") else pull["state"].upper(), "headRefOid": pull["head"]["sha"],
            "mergedAt": pull.get("merged_at")}


def pr_changes(meta, pr):
    changes = []
    if pr["state"] != "OPEN":
        changes.append(f"PR is {pr['state']} (expected OPEN)")
    expected = meta.get("pushed_head") or meta.get("head_sha")
    if not expected:
        changes.append("item has no recorded pushed_head or head_sha")
    elif pr["headRefOid"] != expected:
        changes.append(f"head changed from {expected} to {pr['headRefOid']}; someone else may have pushed")
    return changes


def open_pr(item, force):
    """(repo, number) of the item's PR once it is open at the recorded head, or with force. On a PR that is merged or closed
    a person who waits for us there gets an answer all the same."""
    if not item.meta.get("pr_url"):
        raise SystemExit("item has no pr_url; replies go on a PR")
    repo, number = split_ref(item.meta["pr_url"])
    pr = live_pr(repo, number)
    if pr["state"] != "OPEN" and messages.on_thread(item.meta["pr_url"]):
        return repo, number
    changes = pr_changes(item.meta, pr)
    if changes:
        message = "; ".join(changes)
        if not force:
            raise SystemExit(f"reply refused: {message}. Re-read the PR before using --force")
        print(f"warning: --force overrides reply check: {message}", file=sys.stderr)
    return repo, number


def text_sha256(text):
    return hashlib.sha256(text.strip().encode()).hexdigest()


def record(item, field, name, body, url, **where):
    """The receipt names the text too: a reply file reused for a later question is not answered by the earlier post."""
    item.meta.setdefault(field, []).append({"file": name, **where, "url": url, "at": iso(), "text_sha256": text_sha256(body)})
    item.save()
    messages.answered(url, where.get("comment_id"))
    return url


def comment(item, name, body, force=False):
    """Post body in the PR conversation, unless the identical comment is there already."""
    return post(item, "replies", name, body, *open_pr(item, force))


def spoken_in(item, url):
    """(repo, number) of an issue or discussion that this item opened or commented on, else None."""
    from factory.oss import followup

    match = GITHUB_URL.match(url)
    where = (match[1], int(match[2])) if match else ("", 0)
    ours = set(followup.posted_comments(item.meta))
    if own := GITHUB_URL.match(item.meta.get("tracking_issue") or ""):
        ours.add((own[1], int(own[2])))
    return where if (where[0].lower(), where[1]) in {(repo.lower(), number) for repo, number in ours} else None


def on_issue(item, name, body, url):
    """Post the owner's own words in an issue thread where the item already spoke."""
    where = spoken_in(item, url)
    if not where or "/discussions/" in url:
        raise SystemExit(f"{url} is not an issue with a comment of this item; the owner answers there on the web page")
    return post(item, "issue_comments", name, body, *where)


def post(item, field, name, body, repo, number):
    """Post body in an issue or PR conversation unless the identical comment is there, and record it under field."""
    endpoint = f"repos/{repo}/issues/{number}/comments"
    me = CONFIG["github_user"].lower()
    url = next((c["html_url"] for c in gh_paginate(f"{endpoint}?per_page=100")
                if ((c.get("user") or {}).get("login") or "").lower() == me and c["body"] == body), None)
    if not url:
        args = ["api", "-X", "POST", endpoint, "-f", f"body={body}", "--jq", ".html_url"]
        found = publication.check_gh(args, item.dir, item.dir)
        if found:
            raise SystemExit("reply not posted: " + "; ".join(privacy.redact(f) for f in found))
        url = execute(["gh", *args]).stdout.strip()
    return record(item, field, name, body, url)


def thread_replies(repo, number, comment_id):
    comments = gh_paginate(f"repos/{repo}/pulls/{number}/comments?per_page=100")
    root = next((c for c in comments if c.get("id") == comment_id), None)
    if root is None:
        raise SystemExit(f"comment {comment_id} is not an inline review comment on {repo}#{number}")
    if root.get("in_reply_to_id"):
        raise SystemExit(f"comment {comment_id} is itself a reply; pass the thread's first comment, --comment-id {root['in_reply_to_id']}")
    return [c for c in comments if c.get("in_reply_to_id") == comment_id]


def own_reply(replies, body):
    me = CONFIG["github_user"].lower()
    return next((c.get("html_url") for c in replies
                 if ((c.get("user") or {}).get("login") or "").lower() == me and (c.get("body") or "").strip() == body), None)


def run(item, name, body, comment_id, force=False):
    """Post body in the inline thread, unless the identical reply is there already."""
    repo, number = open_pr(item, force)
    url = own_reply(thread_replies(repo, number, comment_id), body)
    if not url:
        endpoint = f"repos/{repo}/pulls/{number}/comments/{comment_id}/replies"
        code = publication.run("gh", ["api", "-X", "POST", endpoint, "-f", f"body={body}", "--silent"], item.dir, item.dir)
        if code:
            raise SystemExit(f"thread reply not posted (exit {code}); nothing recorded")
        url = own_reply(thread_replies(repo, number, comment_id), body)
        if not url:
            raise SystemExit(f"reply sent to thread {comment_id} but not found in it; re-read the PR before running this again")
    return record(item, "thread_replies", name, body, url, comment_id=comment_id)

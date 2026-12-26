"""Render the profile README's card and top-projects table, and check them and the page's privacy."""
import base64
import binascii
import collections
import datetime as dt
import html
import json
import pathlib
import re
from urllib.parse import quote

from factory.core import ledger, privacy
from factory.core.repos import canonical
from factory.util import CONFIG, ROOT, GH_READ_TIMEOUT, CommandError, gh_json, path_from_config, public_destinations

PULL_LINK = re.compile(r"(?<![\w./:@-])(?:https?://)?(?:www\.)?github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)"
                       r"(?=$|[/?#\s)\]\"'<>]|[.,;](?=\s|$))", re.I)

REPO = re.compile(r"[\w.-]+/[\w.-]+")
LABEL = re.compile(r"[\w.-]+(?: [\w.-]+)*")  # goes into a Markdown table as it is

START = "<!-- factory:merged:start -->"
END = "<!-- factory:merged:end -->"
PORTFOLIO_START = "<!-- factory:portfolio:start -->"
PORTFOLIO_END = "<!-- factory:portfolio:end -->"


def block(text, start=START, end=END):
    if start not in text and end not in text:
        return None
    if text.count(start) != 1 or text.count(end) != 1 or text.index(start) >= text.index(end):
        raise ValueError(f"keep exactly one ordered pair of {start} and {end}")
    return text.split(start, 1)[1].split(end, 1)[0]


def replace_block(text, content, start=START, end=END):
    if block(text, start, end) is None:
        raise ValueError(f"add {start} and {end} around the generated section")
    before, rest = text.split(start, 1)
    _, after = rest.split(end, 1)
    return before + start + "\n" + content.rstrip("\n") + "\n" + end + after


def merged_url(repo, user):
    query = "is%3Apr+author%3A" + quote(user, safe="") + "+is%3Amerged"
    return f"https://github.com/{repo}/pulls?q={query}"


def pull_mentioned(text, repo, number):
    repo = canonical(repo).lower()
    for match in PULL_LINK.finditer(text):
        if canonical(match[1]).lower() == repo and int(match[2]) == number:
            return True
    return False


def load_settings():
    path = ROOT / "lines/oss/profile-highlights.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"cannot read lines/oss/profile-highlights.json; restore a valid file: {error}") from None
    if not isinstance(data, dict) or type(data.get("top")) is not int or data["top"] < 1:
        raise ValueError("profile-highlights.json needs a positive top")
    labels = data.get("labels", {})
    if not isinstance(labels, dict) or any(not REPO.fullmatch(repo) or canonical(repo).lower() != repo
                                           or not isinstance(label, str) or not LABEL.fullmatch(label) for repo, label in labels.items()):
        raise ValueError("profile-highlights.json labels must map canonical lower-case repositories to plain one-line labels")
    return {"top": data["top"], "labels": labels}


def ordinal(number):
    suffix = "th" if 10 <= number % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


def profile_date(value):
    try:
        date = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (date.astimezone(dt.timezone.utc) if date.tzinfo else date).date().isoformat()
    except (AttributeError, OverflowError, ValueError):
        return None


def load_influence():
    path = path_from_config("ledger_file").with_name("influence.jsonl")
    try:
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        data = json.loads(lines[-1]) if lines else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise ValueError(f"cannot read latest influence reading: {error}") from None
    if not isinstance(data, dict) or not isinstance(data.get("repos", []), list):
        raise ValueError("latest influence reading must contain a repos list")
    return data


def card():
    """The status card. Its numbers live in the images, so the README changes only when the table does."""
    _, dashboard = public_destinations(CONFIG)
    site = html.escape(dashboard, quote=True)
    return (f'<a href="{site}"><picture>'
            f'<source media="(max-width: 600px) and (prefers-color-scheme: dark)" srcset="{site}profile-dark-compact.svg">'
            f'<source media="(max-width: 600px)" srcset="{site}profile-light-compact.svg">'
            f'<source media="(prefers-color-scheme: dark)" srcset="{site}profile-dark.svg">'
            f'<img src="{site}profile-light.svg" width="880" alt="Software Factory: merged pull requests, merge rate and the share merged without rework. '
            'The status board lists the same numbers as text."></picture></a>\n')


def contributor_ranks():
    """The date of the last influence reading and, per repository, a rank such as "8th of 391"."""
    influence = load_influence()
    date = profile_date(influence.get("at"))
    ranks = {}
    for entry in influence.get("repos", []) if date else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("repo"), str):
            continue
        position, seen = entry.get("rank"), entry.get("contributors_seen")
        if type(position) is int and type(seen) is int and 0 < position <= seen:
            ranks[canonical(entry["repo"]).lower()] = f"{ordinal(position)} of {seen}"
    return date, ranks


def top_projects(rows, user):
    """The projects with the most merged pull requests, each linked to the list of them on GitHub."""
    settings = load_settings()
    projects = []
    for key, entry in merged_by_repo(rows).items():
        if key.split("/")[0] != user.lower():
            projects.append({"repo": entry["repo"], "label": settings["labels"].get(key, entry["repo"].split("/")[1]),
                             "merged": len(entry["numbers"])})
    projects.sort(key=lambda project: (-project["merged"], project["label"].lower()))
    projects = projects[:settings["top"]]
    if not projects:
        return ""

    date, ranks = contributor_ranks()
    ranked = any(project["repo"].lower() in ranks for project in projects)
    table = [["Project", "Pull requests", "Contributor rank"], ["---", "---", "---"]]
    for project in projects:
        repo = project["repo"]
        table.append([f"[**{project['label']}**](https://github.com/{repo})",
                      f"[{project['merged']} merged]({merged_url(repo, user)})", ranks.get(repo.lower(), "")])
    if not ranked:
        table = [cells[:2] for cells in table]
    source, dashboard = public_destinations(CONFIG)
    everything = f"https://github.com/search?type=pullrequests&q=author%3A{quote(user, safe='')}+is%3Apr+is%3Amerged"
    parts = [f"### Top {len(projects)} projects I contribute to", "\n".join(f"| {' | '.join(cells)} |" for cells in table)]
    if ranked:
        parts.append(f"<sub>Rank by commits in GitHub's contributor list, {date}.</sub>")
    parts.append(f"[All merged pull requests]({everything}) · [Status board]({dashboard}board.html) · [Factory source](https://github.com/{source})")
    return "\n\n".join(parts) + "\n"


def render_readme(text, rows=None, user=None):
    """Replace the two generated sections; everything around them is the owner's."""
    user = user or CONFIG["github_user"]
    rows = ledger_rows(user) if rows is None else rows
    return replace_block(replace_block(text, card(), PORTFOLIO_START, PORTFOLIO_END), top_projects(rows, user))


def fetch(user):
    try:
        data = gh_json("api", f"repos/{user}/{user}/contents/README.md", timeout=GH_READ_TIMEOUT)
    except (CommandError, ValueError) as error:
        raise ValueError(f"could not fetch {user}/{user} README.md: {error}") from None
    if not isinstance(data, dict) or data.get("encoding") != "base64" or not data.get("content"):
        raise ValueError(f"{user}/{user} README.md came back without base64 content")
    try:
        return base64.b64decode(data["content"]).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError) as error:
        raise ValueError(f"{user}/{user} README.md is not valid base64 UTF-8: {error}") from None


def read(path):
    try:
        return pathlib.Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError(f"cannot read --readme {path}: {error}") from None


def ledger_rows(user):
    path = path_from_config("ledger_file")
    if not path.exists():
        raise ValueError(f"ledger {path} not found; nothing to compare the README with")
    rows = [r for r in ledger.load() if canonical(r["repo"]).split("/")[0].lower() != user.lower()]
    for r in rows:
        if r["status"] == "merged" and not isinstance(r.get("number"), int):
            raise ValueError(f"merged ledger row without a PR number: {r.get('url')}")
        if r["status"] == "merged" and not REPO.fullmatch(r["repo"]):
            raise ValueError(f"merged ledger row without an owner/name repository: {r.get('url')}")
    return rows


def merged_by_repo(rows):
    merged = collections.defaultdict(lambda: {"repo": None, "numbers": set()})
    for r in rows:
        if r["status"] == "merged":
            name = canonical(r["repo"])
            entry = merged[name.lower()]
            entry["repo"] = name
            entry["numbers"].add(r["number"])
    return merged


def privacy_findings(text):
    found = privacy.findings("README.md", text, prose=True)
    for address in CONFIG["git_email_previous"]:
        for m in re.finditer(re.escape(address), text, re.I):
            line = text.count("\n", 0, m.start()) + 1
            found.append(f"README.md:{line}: previous git email: {privacy.masked(address, 'previous git email')}")
    return list(dict.fromkeys(found))


def check(text, user):
    missing = [key for key in ("private_terms", "git_email_previous") if key not in CONFIG]
    if missing:
        raise ValueError(f"{', '.join(missing)} not configured (.factory.local.json); the privacy check cannot run")
    outdated = render_readme(text, user=user) != text
    result = {"outdated": ["run factory sync profile --readme PATH --write"] if outdated else [],
              "privacy_findings": privacy_findings(text)}
    return {"ok": not any(result.values()), **result}


def run(readme=None):
    user = CONFIG["github_user"]
    return check(read(readme) if readme else fetch(user), user)

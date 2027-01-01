"""Extract per-role execution identities from workflow transcripts."""
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import shlex

from factory.core import timeline, transcripts, verdicts
from factory.core.checks import check
from factory.core.slop import parse_pr_md
from factory.core.transcripts import text as _text
from factory.util import CONFIG, ROOT, CommandError, Item, git, iso, parse_iso, read_json, write_json

COMMITS = re.compile(r"\bgit\b[^\n]*\b(?:commit|rebase|cherry-pick|merge|am)\b")
REWORK = ("have a session of the named model rework the change and its text, then run bin/factory provenance with its transcripts; a repair by the "
          "owner's session is shown by bin/factory provenance --item <item> --session <transcript>")
UNKNOWN = "provenance.json names no author of the last change; run bin/factory provenance with the transcripts of that session"
AUTHORS = ("implement", "fix", "follow", "takeover")  # the roles that change code or public text


def _item_path(value):
    path = pathlib.Path(value).expanduser()
    if not path.is_absolute():
        path = ROOT / path
    # Preserve real names ending in punctuation; tolerate punctuation copied from prose only when absent.
    if not path.exists():
        trimmed = path.with_name(path.name.rstrip(".,;:")) if path.name.rstrip(".,;:") else path
        if trimmed.exists():
            path = trimmed
    return path


def _same_item(value, item):
    try:
        path = _item_path(value)
        return path.resolve() in (item.dir, item.dir / "item.json")
    except (OSError, ValueError, RuntimeError):
        return False


def _words(prompt):
    """Shell words of a prompt; a stray quote in one line (prose, a harness preamble) spoils only that line."""
    text = prompt.replace("`", " ")
    try:
        return shlex.split(text)
    except ValueError:
        pass
    words = []
    for line in text.splitlines():
        try:
            words += shlex.split(line)
        except ValueError:
            words += [word.strip("'\"") for word in line.split()]
    return words


def _names_item(prompt, item):
    words = _words(prompt)
    values = []
    for i, word in enumerate(words):
        value = words[i + 1] if word == "--item" and i + 1 < len(words) else None
        if word.startswith("--item="):
            value = word.partition("=")[2]
        if value:
            values.append(value)
    # Structured prose allows unquoted spaces in the path; a following clause is not its value.
    values.extend(match[1].strip().strip("'\"") for match in
                  re.finditer(r"(?<![\w-])item\s*[:=]\s*([^\n;]+)", prompt))
    if values:
        return all(_same_item(value, item) for value in values)
    names = {str(item.dir), str(item.dir / "item.json")}
    for base in (ROOT.resolve(), pathlib.Path.home()):
        try:
            relative = item.dir.relative_to(base)
        except ValueError:
            continue
        names.add(("~/" if base == pathlib.Path.home() else "") + str(relative))
    return any(re.search(r"(?<![\w./-])" + re.escape(name) + r"(?=$|[\s'\"`),;:\]}]|/|\.(?=\s|$))", prompt)
               for name in names)


def _role(prompt):
    from factory.core.briefs import ROLES
    words = _words(prompt)
    for i, word in enumerate(words[:-1]):
        if word == "brief" and words[i + 1] in ROLES:
            return words[i + 1]
    match = re.search(r"\brole\s*[:=]\s*([a-z-]+)", prompt, re.I)
    return match[1].lower() if match and match[1].lower() in ROLES else "unclassified"


def _bare_item(prompt):
    # The documented task form is role=review Review <path>, not role=scout Compare with <path>.
    match = re.search(r"\b(?:role\s*[:=]\s*|brief\s+)[a-z-]+\s+"
                      r"(?:(?:review|implement|fix|follow|record|takeover|scout)\s+)?"
                      r"(['\"]?(?:/|~/|runs/)[^\n;]+)", prompt, re.I)
    return match[1].strip().strip("'\"") if match else None


def _has_item(prompt):
    return bool(re.search(r"--item(?:[=\s]|$)|\bitem\s*[:=]", prompt) or _bare_item(prompt))


def _brief_target(prompt):
    if _role(prompt) == "unclassified":
        return None
    words = _words(prompt)
    for i, word in enumerate(words):
        for flag in ("--repo", "--pr"):
            if word == flag and i + 1 < len(words):
                return flag, words[i + 1]
            if word.startswith(flag + "="):
                return flag, word.partition("=")[2]
    return None


def _task_text(prompt):
    # Harness context can quote other items and briefs; it is not this worker's assignment.
    return re.sub(r"<(system-reminder|task-notification)\b[^>]*>.*?</\1>", "", prompt, flags=re.S)


def _target_matches(target, item):
    if target is None:
        return True
    flag, value = target
    if flag == "--repo":
        return value.lower() == item.meta.get("repo", "").lower()
    return value == item.meta.get("pr_url")


def _assignment_text(prompt):
    """A role line and adjacent assignment fields, not unrelated paths in the task's context."""
    lines = prompt.replace("\\\n", " ").splitlines()
    field = re.compile(r"^\s*(?:item\s*[:=]|--(?:item|repo|pr)(?:[=\s]|$))")
    for index, line in enumerate(lines):
        if _role(line) == "unclassified":
            continue
        start, end = index, index + 1
        while start > 0 and field.match(lines[start - 1]):
            start -= 1
        while end < len(lines) and field.match(lines[end]):
            end += 1
        return "\n".join(lines[start:end])
    return ""


def _assigned_item(prompt, item):
    scope = _assignment_text(prompt)
    if not scope or not _target_matches(_brief_target(scope), item):
        return False
    if re.search(r"--item(?:[=\s]|$)|\bitem\s*[:=]", scope):
        return _names_item(scope, item)
    value = _bare_item(scope)
    return value is not None and _same_item(value, item)


def _brief_call(block):
    if block.get("name", "").rsplit(".", 1)[-1] != "Bash":
        return ""
    data = block.get("input") or {}
    command = data.get("command") if isinstance(data, dict) else None
    if not isinstance(command, str):
        return ""
    # Accept one literal invocation. Do not borrow arguments from another shell command.
    command = command.replace("\\\n", " ").strip()
    if any(char in command for char in ";\n&|<>()`$"):
        return ""
    try:
        words = shlex.split(command, comments=True)
    except ValueError:
        return ""
    if len(words) >= 3 and pathlib.PurePosixPath(words[0]).name == "factory" and words[1] == "brief":
        return shlex.join(words)
    return ""


def _item_file_call(block, item):
    if block.get("name", "").rsplit(".", 1)[-1] not in {"Write", "Edit"}:
        return False
    data = block.get("input") or {}
    value = data.get("file_path") if isinstance(data, dict) else None
    if not isinstance(value, str):
        return False
    try:
        path = _item_path(value).resolve()
        return path.is_relative_to(item.dir) and path != item.dir and path.name != "item.json"
    except (OSError, ValueError, RuntimeError):
        return False


def _new_call(block):
    data = block.get("input")
    command = data.get("command") if isinstance(data, dict) else None
    if not isinstance(command, str):
        return False
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    return any(pathlib.PurePosixPath(word).name == "factory" and words[i + 1] == "new"
               for i, word in enumerate(words[:-1]))


def _created_item(block, item, new_calls):
    if block.get("is_error"):
        return False
    call = block.get("tool_use_id") or block.get("tool_call_id")
    if call and call not in new_calls:
        return False
    # Older transcripts retain the creation output but omit tool-call identifiers.
    for match in re.finditer(r"^item: (.+)$", _text(block.get("content")), re.M):
        if _same_item(match[1].strip(), item):
            return True
    return False


def collect(item, transcripts, diagnostics=None):
    if not isinstance(item, Item):
        item = Item(item)
    directory = pathlib.Path(transcripts).expanduser()
    if not directory.is_dir():
        raise ValueError(f"Transcript directory {directory} does not exist; pass the workflow run's transcript directory")
    paths = sorted(directory.rglob("*.jsonl"))
    entries = sorted(p.name + ("/" if p.is_dir() else "") for p in directory.iterdir())
    found = {"directory": str(directory), "entries": entries[:20], "entries_total": len(entries),
             "jsonl_files": len(paths), "jsonl_paths": [str(p.relative_to(directory)) for p in paths[:20]],
             "message_rows": 0, "malformed_rows": 0, "assistant_model_rows": 0, "item_segments": 0}
    if diagnostics is not None:
        diagnostics.update(layout=("**/*.jsonl with JSON rows containing message.role (or row.type), message.content and assistant message.model; "
                                   "a role line with its item path or adjacent --item/item= fields must match the item's repository; "
                                   "simple factory brief invocations and item-output Write/Edit calls also count; "
                                   "harness reminders, reference reads and loose mentions are excluded; scouts may return a successful factory new result"), found=found)
    result = []
    rejected = []
    if diagnostics is not None:
        diagnostics["rejected"] = rejected
    seen = set()
    for path in paths:
        assigned = False
        scout = False
        started = False
        target = None
        role = "unclassified"
        models = []
        new_calls = set()
        explicit_other = False
        at = since = None
        identity = str(path.relative_to(directory).with_suffix(""))

        def finish():
            if not assigned or role == "unclassified" or not models:
                if role == "unclassified":
                    reason = "no recognized role"
                elif not _target_matches(target, item):
                    reason = "repository or PR target differs from the item"
                elif explicit_other:
                    reason = "assigned to a different item"
                elif not assigned:
                    reason = "no item-scoped assignment or tool call; mentions alone are not work evidence"
                else:
                    reason = "no assistant model in the matching segment"
                rejected.append({"transcript": str(path.relative_to(directory)), "agent": identity,
                                 "role": role, "reason": reason})
                return
            found["item_segments"] += 1
            for model, effort in models:
                key = (role, identity, model, effort)
                if key in seen:
                    continue
                seen.add(key)
                entry = {"role": role, "agent": identity, "model": model}
                if at:
                    entry["at"] = at
                if since:
                    entry["since"] = since
                if effort:
                    entry["effort"] = effort
                result.append(entry)

        with path.open(errors="replace") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except (ValueError, TypeError):
                    found["malformed_rows"] += 1
                    continue
                if not isinstance(row, dict):
                    continue
                message = row.get("message")
                if not isinstance(message, dict):
                    continue
                found["message_rows"] += 1
                kind = message.get("role") or row.get("type")
                content = message.get("content")
                blocks = content if isinstance(content, list) else []
                if kind == "user":
                    prompt = content if isinstance(content, str) else "\n".join(
                        _text(block.get("text")) for block in blocks
                        if isinstance(block, dict) and block.get("type") == "text")
                    prompt = _task_text(prompt)
                    scope = _assignment_text(prompt)
                    next_role = _role(scope)
                    next_target = _brief_target(scope)
                    same_item = _assigned_item(scope, item) or (assigned and not scope and _names_item(prompt, item))
                    names_item = same_item or _has_item(scope)
                    changed_item = names_item and not (assigned and same_item)
                    changed_target = next_target is not None and next_target != target
                    changed_role = next_role != "unclassified" and next_role != role
                    if prompt.strip() and (not started or changed_item or changed_target or changed_role):
                        if started:
                            finish()
                        models = []
                        new_calls = set()
                        if names_item or changed_target:
                            assigned = same_item and _target_matches(next_target, item)
                            explicit_other = names_item and not same_item
                        if next_role != "unclassified" or changed_item or changed_target:
                            role = next_role
                        scout = role == "scout" and not assigned and not names_item
                        target = next_target
                        started, since = True, row.get("timestamp")
                        identity = str(row.get("agentId") or row.get("agent_id") or identity)
                if kind == "assistant":
                    model = message.get("model")
                    if isinstance(model, str) and model:
                        found["assistant_model_rows"] += 1
                    for block in blocks:
                        if not isinstance(block, dict) or block.get("type") != "tool_use":
                            continue
                        command = _brief_call(block)
                        if command:
                            next_role = _role(command)
                            next_target = _brief_target(command)
                            same_item = _assigned_item(command, item)
                            if next_role != role or next_target != target or same_item != assigned:
                                if started and role != "unclassified":
                                    finish()
                                    models = []
                                assigned = same_item
                                role, target = next_role, next_target
                                explicit_other = _has_item(command) and not same_item
                                scout = role == "scout" and not explicit_other and not assigned
                                new_calls = set()
                                started, since = True, row.get("timestamp")
                        elif role != "unclassified" and not explicit_other and _target_matches(target, item) and _item_file_call(block, item):
                            assigned = True
                        if _new_call(block):
                            new_calls.add(block.get("id"))
                    if isinstance(model, str) and model and not model.startswith("<"):
                        at = row.get("timestamp") or at
                        effort = row.get("effort")
                        models.append((model, effort.strip() if isinstance(effort, str) else ""))
                if scout and _target_matches(target, item):
                    if kind == "tool":
                        outputs = [message]
                    elif kind == "user":
                        outputs = [block for block in blocks
                                   if isinstance(block, dict) and block.get("type") == "tool_result"]
                    else:
                        outputs = []
                    if any(_created_item(block, item, new_calls) for block in outputs):
                        assigned = True
        finish()
    return result


def rows(item):
    """The usable rows of provenance.json, oldest first; none without the file."""
    try:
        saved = read_json(item.file("provenance.json"), [])
    except (OSError, ValueError):
        return []
    return [{**row, "model": row["model"].strip()} for row in (saved if isinstance(saved, list) else [])
            if isinstance(row, dict) and isinstance(row.get("role"), str) and isinstance(row.get("model"), str) and row["model"].strip()
            and not row["model"].startswith("<")]  # <synthetic> is the program's own notice, not a model


def models(item):
    """Model per role as the transcripts show it (the last agent of each role); empty without provenance.json."""
    return {row["role"]: row["model"] for row in rows(item)}


def state(item):
    """The commit, the public text with its replies, and pr.md alone, byte for byte, as hashes, so that two moments can be compared."""
    from factory.core import reviewrun

    try:
        head = item.head_sha()
    except (CommandError, OSError, KeyError):
        head = None
    return {"head": head, "text": hashlib.sha256(reviewrun.public_text(item).encode()).hexdigest(), "pr": verdicts.pr_sha256(item)}


def handover(item, row):
    """What the session of a row found and what it left, by the starts that `brief` and `review run` note: the next start of
    any role saw what this session left. Without a start of its own, the last one before it saw the same as it did."""
    since, at = (parse_iso(row[key]) if row.get(key) else None for key in ("since", "at"))
    starts = [(parse_iso(event["at"]), event) for event in timeline.events(item) if str(event.get("event")).endswith("-started") and event.get("text")]
    if not since or not at:
        return {}
    own = [event for when, event in starts if since - dt.timedelta(seconds=2) <= when <= at and event["event"] == f"{row['role']}-started"]
    found = next(iter(own or [event for when, event in reversed(starts) if when < since]), None)
    left = next((event for when, event in starts if when > at), None) or state(item)
    if not found:
        return {}
    known = [part for part in ("head", "text", "pr") if part in found and part in left]  # starts of before 27 December do not tell pr.md apart
    return {"found": {part: found[part] for part in known}, "left": {part: left[part] for part in known}}


def add(item, found):
    """Join new rows to those saved. An item passes through several waves, and each collection used to replace what the
    earlier ones knew: the record of KnifeLemon/Filee #2605 lost its implementer that way (2026-12-27)."""
    def key(row):
        return row.get("role"), row.get("agent"), row.get("model")

    found = [{**row, **handover(item, row)} if row.get("role") in AUTHORS else row for row in found]
    new = {key(row) for row in found}
    write_json(item.file("provenance.json"), [row for row in rows(item) if key(row) not in new] + found)


def keep_published(item):
    """Note which text is public before a new approval hides it: until then the approval it was published with tells."""
    before = (read_json(item.file("approval.json"), None) or {}).get("pr_sha256")
    if item.meta.get("pr_url") and before:
        item.meta.setdefault("published_text", {"sha256": before})


def text_published(item, body):
    """Note that the description of the pull request is now that of pr.md, when `body` shows it."""
    reviewed = parse_pr_md(item.file("pr.md").read_text())[1].strip()
    if reviewed and reviewed in body:
        item.meta["published_text"] = {"sha256": verdicts.pr_sha256(item), "at": iso()}
        item.save()


def new_text(item):
    """Whether pr.md says something else than the open pull request. Where the owner writes the description, pr.md is not public."""
    from factory.oss import lanes

    if not item.meta.get("pr_url") or item.meta.get("prose_by_owner") or lanes.prose_mode(item.meta.get("repo") or "") == "email-hitl":
        return False
    public = (item.meta.get("published_text") or read_json(item.file("approval.json"), None) or {})
    known = public.get("sha256") or public.get("pr_sha256")
    return bool(known) and known != verdicts.pr_sha256(item)


def _changed(row, part=None):
    """Whether the session of a row changed something, or this part: `text` with the replies, or `pr` for pr.md alone."""
    found, left = row.get("found"), row.get("left") or {}
    if not found:
        return True
    if part == "pr" and "pr" not in found:
        part = "text"
    return found.get(part) != left.get(part) if part else found != left


def _wrote(item, moments, part=None):
    """The rows of the sessions that changed something (or this part of it) since the last of these moments."""
    wrote = [row for row in rows(item) if row["role"] in AUTHORS and _changed(row, part)]
    published = [parse_iso(at) for at in moments if item.meta.get("pr_url") and at]
    return [row for row in wrote if row.get("at") and parse_iso(row["at"]) > max(published)] if published else wrote


def text_authors(item):
    """Whoever wrote the pr.md that is not public yet; nobody when the last edit of them did not leave it as it is, or its record
    does not say so. A push does not publish it, so its own moment counts. A session that had written only a reply passed as the
    author of what another put into pr.md (2026-12-27)."""
    if not new_text(item):
        return []
    public = item.meta.get("published_text") or {}
    wrote = _wrote(item, [public.get("at") or item.meta.get("submitted_at")], "pr")
    left = _latest(wrote).get("left") or {}
    return wrote if left.get("pr") == verdicts.pr_sha256(item) else []


def authors(item, reply=False):
    """The rows of whoever wrote what is new: since the last publication, or since the item began. A session that left the
    commit and the text as it found them wrote nothing: an Opus follow-up without a change made DeepSeek's work pass
    (2026-12-27). Rows from before that day have no time; on a published item they are history. A `reply` goes out after the
    push of its round, so for it only the text counts, and every session since the pull request was opened."""
    if reply:
        return _wrote(item, [item.meta.get("submitted_at")], "text")
    found = _wrote(item, [item.meta.get("submitted_at"), item.meta.get("pushed_at")])
    return found + [row for row in text_authors(item) if row not in found]


def unknown(item):
    """Why nobody knows who wrote this update, or "". Who wrote what is published already stops nothing; a text that differs from the
    public one needs its author as a new commit does, or it passed as "the published one" (KnifeLemon/Filee #2605, 2026-12-27)."""
    pushed = item.meta.get("pushed_head")
    published = item.meta.get("pr_url") and (not pushed or pushed == state(item)["head"])
    return UNKNOWN if not (published or authors(item)) or new_text(item) and not text_authors(item) else ""


def _latest(wrote):
    """The last of these rows; one without a time is older than one with it."""
    return wrote[max(range(len(wrote)), key=lambda index: (str(wrote[index].get("at") or ""), index))] if wrote else {}


def _last(wrote):
    """All rows of the session that last changed something."""
    last = _latest(wrote)
    return [row for row in wrote if (row["role"], row.get("agent")) == (last["role"], last.get("agent"))]


def last_author(item):
    return _last(authors(item))


def not_ours(item, reply=False):
    """Why the last author of the change or of its text may not write for us, or "". DeepSeek wrote 44 pull requests in a day and 30 of
    them needed a correction (owner, 2026-12-27). A session on a fallback model can still coordinate; what it wrote waits."""
    allowed = tuple(CONFIG.get("author_models") or ())
    for wrote in map(_last, (authors(item, reply), [] if reply else text_authors(item))):
        if not all(row["model"].startswith(allowed) for row in wrote):
            return f"{', '.join(sorted({row['model'] for row in wrote}))} ({wrote[-1]['role']}) wrote last, and only {', '.join(allowed)} may write"
    return "" if reply else unknown(item)


def reply_refusal(item, name):
    """not_ours for a drafted reply, which is new text also where the code is the published one. While the allowance of Opus is
    used up, the session itself runs on another model: code waits for Opus, plain replies go out (owner, 2026-12-27)."""
    from factory.core import findings

    running = os.environ.get("ANTHROPIC_MODEL") or ""
    if running and not running.startswith(tuple(CONFIG.get("author_models") or ())):
        return ""
    if authors(item, reply=True):
        return not_ours(item, reply=True)
    return UNKNOWN if name in [file for file, _ in findings.replies(item)] else ""


@check("author-model", "The last author is a model the owner lets write", modes=("release",), schema_min=1)
def author_model(item, rep):
    why = not_ours(item)
    if not why and not authors(item):
        return rep.warn("author model", "nobody is named since the last publication, and the commit and the text are the published ones")
    rep.add("author model", not why, why or "the last author may write", REWORK)


def by_session(item, path):
    """The row of a session that repaired several items at once, whose task names no single one: it edited public text of the item or
    a file of its clone, or a commit of the item's branch was made while it ran git. The repairs of 27 December wrote through the shell only."""
    from factory.core import clones

    entries = transcripts.rows(path)
    clones.ensure(item)
    clone, texts = item.clone.resolve(), {item.file("pr.md").resolve(), *(path.resolve() for path in item.dir.glob("reply*.md"))}
    made = [line.split() for line in git(item.clone, "log", "--reverse", "--first-parent", "--format=%h %ct", f"{item.merge_base()}..{item.head_sha()}").splitlines()]
    # A transcript may repeat a call in a row without a time.
    wrote = [row for row, _, _, target in transcripts.written(entries) if row.get("timestamp") and (target in texts or target.is_relative_to(clone))]
    built = False
    for row, tool, given, shown in transcripts.answered(entries):
        if tool != "Bash" or not COMMITS.search(str(given.get("command"))) or not row.get("timestamp"):
            continue
        start = int(parse_iso(row["timestamp"]).timestamp())
        near = [commit for commit, at in made if 0 <= int(at) - start <= 600]
        if near:
            wrote.append(row)
            first = made[0][0]
            built = built or (first in near and first[:7] in shown)
    wrote.sort(key=lambda row: row["timestamp"])
    if not wrote:
        raise SystemExit(f"the session in {path} edited no public text of {item.dir} and no file in {item.clone}, and made no commit of its branch")
    name = transcripts.session_of(wrote[-1]) or pathlib.Path(path).stem
    # The first commit of the branch is the change itself; the session that shows it built the item, unless somebody is named for that.
    built = built and not any(row["role"] in ("implement", "takeover") for row in rows(item))
    return [{"role": "implement" if built else "fix", "agent": name, "model": model, "at": wrote[-1]["timestamp"], "left": state(item)} for model in transcripts.models(entries)]


def cmd_provenance(args):
    item = Item(_item_path(args.item))
    if args.session:
        found = by_session(item, args.session)
        add(item, found)
        print(json.dumps({"path": str(item.file("provenance.json")), "written": True, "rows": found}, ensure_ascii=False))
        return
    diagnostics = {}
    try:
        found = collect(item, args.transcripts, diagnostics)
    except (ValueError, OSError) as exc:
        raise SystemExit(str(exc)) from exc
    path = item.file("provenance.json")
    result = {"path": str(path), "agents": len(found), "written": bool(found), **diagnostics}
    if found:
        add(item, found)
    else:
        result["reason"] = ("No matching sessions; existing provenance left untouched. Supply the original session transcripts, "
                            "not summary.json or command logs; see docs/repairs.md#execution-provenance for coordinator work.")
    print(json.dumps(result, ensure_ascii=False))


def register(sub):
    parser = sub.add_parser("provenance", help="Record execution identities from workflow transcripts")
    parser.add_argument("--item", required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--transcripts", help="directory with the transcripts of a wave")
    source.add_argument("--session", help="transcript of one session of the owner that changed this item among others; its last edit in the item or its "
                                          "clone, or its last commit of the item's branch, makes it the author")
    parser.set_defaults(fn=cmd_provenance)

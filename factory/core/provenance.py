"""Extract per-role execution identities from workflow transcripts."""
import json
import pathlib
import re
import shlex

from factory.core import transcripts, verdicts
from factory.core.checks import check
from factory.core.slop import parse_pr_md
from factory.core.transcripts import text as _text
from factory.util import CONFIG, ROOT, CommandError, Item, git, iso, parse_iso, read_json, write_json

COMMITS = re.compile(r"""\bgit(?:\s+-[cC]\s+(?:'[^']*'|"[^"]*"|[^\s'"])+|\s+--?[\w-]+)*\s+(?:commit|rebase|cherry-pick|merge|am|revert)(?![-\w])""")
SHOWN = "A commit is shown by the git command that made it, when the same session prints its hash, then or later (git log -1 --oneline)"
REWORK = ("run bin/factory provenance --item <item> with --transcripts <dir of the wave> or --session <transcript> of whoever made the commit; when that shows "
          "nothing, or another model, have a session of a named model rework the commit and name that one. " + SHOWN)
UNKNOWN = "provenance.json names no author of the last change: no transcript shows who made the commit"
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
        at = None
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
                if role in AUTHORS and (wrote := shown(item, path).get(model)):
                    entry["wrote"] = wrote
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
                        started = True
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
                                started = True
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


def head_of(item):
    try:
        return item.head_sha()
    except (CommandError, OSError, KeyError):
        return None


def shown(item, path):
    """{model: commits of the branch}, as far as this transcript shows who made them: a git command of the session ran at that time,
    and the session printed the hash, then or later. A later command in the same call may have failed."""
    from factory.core import clones

    if not item.meta.get("branch"):
        return {}
    clones.ensure(item)
    made, wrote = [line.split() for line in git(item.clone, "log", "--format=%H %ct", f"{item.merge_base()}..{item.head_sha()}").splitlines()], {}
    calls = list(transcripts.answered(transcripts.rows(path), failed=True))
    for number, (row, tool, given, _, ended) in enumerate(calls):
        if tool != "Bash" or not COMMITS.search(str(given.get("command"))) or not row.get("timestamp") or not ended:
            continue  # a transcript may repeat a call in a row without a time
        start, end = parse_iso(row["timestamp"]).timestamp() - 1, parse_iso(ended).timestamp()  # git keeps whole seconds
        marks = [sha for sha, at in made if start <= int(at) <= end and any(sha[:7] in result for *_, result, _ in calls[number:])]
        if marks:
            wrote.setdefault(row["message"].get("model"), []).extend(marks)
    return wrote


def add(item, found):
    """Join new rows to those saved. An item passes through several waves, and each collection used to replace what the
    earlier ones knew: the record of KnifeLemon/Filee #2605 lost its implementer that way (2026-12-27)."""
    def key(row):
        return row.get("role"), row.get("agent"), row.get("model")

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


def published(item):
    return bool(item.meta.get("pr_url")) and item.meta.get("pushed_head") in (None, head_of(item))


def writers(item):
    """The rows of the sessions whose transcript shows that they made the last commit. What else a session did, and when, certifies
    nothing: the last session, or an edit of something else, had passed for the author (2026-12-27, 2027-01-02)."""
    head = head_of(item)
    return [row for row in rows(item) if row["role"] in AUTHORS and head in (row.get("wrote") or ())]


def authors(item):
    """Everybody who worked as an author since the last publication, shown or not: the reviewer must be of another family."""
    published = [parse_iso(item.meta[key]) for key in ("submitted_at", "pushed_at") if item.meta.get("pr_url") and item.meta.get(key)]
    return [row for row in rows(item) if row["role"] in AUTHORS and (not published or row.get("at") and parse_iso(row["at"]) > max(published))]


def unknown(item):
    """Why nobody knows who made the commit that goes out, or ""."""
    return "" if published(item) or writers(item) else UNKNOWN


def not_ours(item):
    """Why the writer of the commit that goes out may not write for us, or "". DeepSeek wrote 44 pull requests in a day and 30 of
    them needed a correction (owner, 2026-12-27). A session on a fallback model can still coordinate; the code it wrote waits."""
    allowed = tuple(name.removesuffix("[1m]") for name in CONFIG.get("author_models") or ())  # a transcript leaves out the window
    others = [] if published(item) else sorted({f"{row['model']} ({row['role']})" for row in writers(item) if not row["model"].startswith(allowed)})
    if others:
        return f"{', '.join(others)} wrote last, and only {', '.join(allowed)} may write"
    return unknown(item)


@check("author-model", "The last author is a model the owner lets write", modes=("release",), schema_min=1)
def author_model(item, rep):
    why = not_ours(item)
    if not why and published(item):
        return rep.warn("author model", "the commit is the published one")
    rep.add("author model", not why, why or "the last author may write", REWORK)


def by_session(item, path):
    """The rows of a session that repaired several items at once, whose task names no single one."""
    wrote = shown(item, path)
    if not wrote:
        raise SystemExit(f"the session in {path} does not show that it made a commit of {item.dir}; the authors stay as they are. {SHOWN}")
    entries = [row for row in transcripts.rows(path) if row.get("timestamp")]
    name = next(filter(None, map(transcripts.session_of, entries)), None) or pathlib.Path(path).stem
    # Who made the first commit of the branch built the item, unless somebody is named for that.
    first = git(item.clone, "rev-list", "--reverse", f"{item.merge_base()}..{item.head_sha()}").split()[:1]
    known = any(row["role"] in ("implement", "takeover") for row in rows(item))
    return [{"role": "implement" if not known and set(first) & set(marks) else "fix", "agent": name, "model": model, "at": entries[-1]["timestamp"], "wrote": marks}
            for model, marks in wrote.items()]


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
    source.add_argument("--session", help="transcript of one session of the owner that changed this item among others; a commit of the item's branch "
                                          "that it made and whose hash it printed makes it the author")
    parser.set_defaults(fn=cmd_provenance)

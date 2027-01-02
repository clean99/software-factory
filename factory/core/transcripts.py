"""What one saved session did, read from its own transcript and not from what it says about itself."""
import json
import pathlib


def rows(path):
    """The JSON rows of a transcript; the program's own notices between them are left out."""
    try:
        lines = pathlib.Path(path).expanduser().read_text(errors="replace").splitlines()
    except OSError:
        return []
    found = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            found.append(row)
    return found


def session_of(row):
    return row.get("session_id") or row.get("sessionId")


def models(entries):
    """The models that answered, without the program's own placeholders such as <synthetic>."""
    named = [(row.get("message") or {}).get("model") for row in entries if row.get("type") == "assistant" and isinstance(row.get("message"), dict)]
    return list(dict.fromkeys(name for name in named if isinstance(name, str) and name and not name.startswith("<")))


def error(path):
    """The program's own last words when no model answered, such as the router's refusal."""
    said = [text((row.get("message") or {}).get("content")) for row in rows(path) if row.get("type") == "assistant" and isinstance(row.get("message"), dict)]
    return next((line for line in reversed(said) if "API Error" in line), "")


def text(content):
    """All the words of a message, an input or a result, however they are nested."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        content = list(content.values())
    return "\n".join(map(text, content)) if isinstance(content, list) else ""


def answered(entries, failed=False):
    """(row, tool, input, result, when it ended) of every tool call that succeeded, or of every one, in order."""
    waiting = {}
    for row in entries:
        content = (row.get("message") or {}).get("content") if isinstance(row.get("message"), dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and isinstance(block.get("input"), dict):
                known = waiting.get(block.get("id"))
                if known and known[0].get("timestamp"):
                    continue  # repeated, in a row that has no time
                waiting[block.get("id")] = row, block.get("name"), block["input"]
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in waiting:
                call = waiting.pop(block["tool_use_id"])
                if failed or block.get("is_error") is not True:
                    yield *call, text(block.get("content")), row.get("timestamp")


def calls(entries):
    """(row, tool, input) of every tool call that succeeded, in order."""
    return (call[:3] for call in answered(entries))


def written(entries):
    """(row, tool, input, path) of every file that a Write or Edit changed."""
    for row, tool, given in calls(entries):
        if tool in ("Write", "Edit") and given.get("file_path"):
            yield row, tool, given, pathlib.Path(given["file_path"]).expanduser().resolve()

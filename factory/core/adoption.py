"""`bin/factory review adopt`: a review that the reviewer model made in a session the owner's session started by hand.

On 27 December 2026 seven pull requests waited for their next push with such a review: GPT-6.2 Sol had made it, but no
`review run` had recorded it, so the gate called it the work of nobody (owner). The transcript shows the model and that this
session wrote the review.json that stands now, for the head and the text that stand now. Nothing else makes a typed review count.
"""
import contextlib
import json
import os
import pathlib
import re
import shutil

from factory.core import findings, review, transcripts, verdicts
from factory.util import Item, read_json


def _edited(text, given):
    """The text after an Edit."""
    return text.replace(str(given.get("old_string")), str(given.get("new_string")), -1 if given.get("replace_all") else 1)


def _replayed(item, entries):
    """(text, row) of review.json after the session's own writes, or (None, None) when it made none."""
    text = last = None
    for row, tool, given, path in transcripts.written(entries):
        if path != item.file("review.json").resolve():
            continue
        if tool == "Write":
            text, last = str(given.get("content")), row
        elif text is not None:
            text, last = _edited(text, given), row
    return text, last


def written_by(item, entries):
    """The row that shows that this session wrote the review as it stands, or None. A stamp shows only that a command ran."""
    from factory.core import reviewrun

    text, row = _replayed(item, entries)
    with contextlib.suppress(ValueError):
        if text is not None and reviewrun.judgement(json.loads(text)) == reviewrun.judgement(read_json(item.file("review.json"))):
            return row
    return None


def _shown(entries):
    """Every input and result of the tool calls that succeeded."""
    return [part for _, _, given, result, _ in transcripts.answered(entries) for part in (transcripts.text(given), result)]


def _known(entries):
    """Each file as the session last saw it whole: by a Read of all its lines, or by its own Write and the Edits after either. A
    later Read of a part, or an Edit of words that were not there, leaves open what else changed. The words alone prove nothing:
    advice whose warning was taken out later stands in the earlier text too."""
    known = {}
    for _, tool, given, result, _ in transcripts.answered(entries):
        if tool not in ("Read", "Write", "Edit") or not given.get("file_path"):
            continue
        path = pathlib.Path(given["file_path"]).expanduser().resolve()
        if tool == "Write":
            known[path] = str(given.get("content"))
        elif tool == "Read" and not (given.get("offset") or given.get("limit")):
            known[path] = "\n".join(re.findall(r"^ *\d+[\t→](.*)$", result, re.M))
        elif tool == "Edit" and str(given.get("old_string")) in known.get(path, ""):
            known[path] = _edited(known[path], given)
        else:
            known.pop(path, None)
    return known


def unseen(item, entries):
    """What of the current head and public text the session did not know, or "". A stamp of the owner renews the binding of review.json,
    so an older judgement was signed for a text its session never saw (2026-12-27). The stamp that names the head follows the
    judgement; the text has to be read or written before it."""
    head, (review_text, last) = item.head_sha(), _replayed(item, entries)
    wrote = review._object(json.loads(review_text))
    if not (wrote.get("head") and review._bound(item, head, wrote["head"])
            or any(head.startswith(sha) for part in _shown(entries) for sha in re.findall(r"\b[0-9a-f]{7,40}\b", part))):
        return "the session never named the current head"
    known = _known(entries[:entries.index(last)])
    needed = [name for name, _ in findings.replies(item)]
    if needed:
        needed.append("follow.json")  # it says where each reply goes
    if wrote.get("pr_sha256") != verdicts.pr_text_sha256(item):
        needed.append("pr.md")
    missing = []
    for name in needed:
        current = verdicts.markdown_text(item.file(name)) or ""
        if known.get(item.file(name).resolve(), "").rstrip("\n") != current.rstrip("\n"):
            missing.append(name)
    return f"the session shows neither that it read (whole, with Read) nor that it wrote the current {', '.join(missing)} before its judgement" if missing else ""


def refusal(item, entries, path):
    """Why the transcript does not make the review count, or ""."""
    from factory.core import reviewrun

    models = transcripts.models(entries)
    if {reviewrun.bare(model) for model in models} != {reviewrun.bare(reviewrun.review_model())}:
        return f"{path} is not a transcript of {reviewrun.review_model()}: it names {', '.join(models) or 'no model'}"
    data = review._object(read_json(item.file("review.json"), {}))
    if data.get("verdict") not in verdicts.VERDICTS or data.get("complete") is False:
        return "review.json is no finished review"
    if not review._bound(item, item.head_sha(), data.get("head")) or data.get("pr_sha256") != verdicts.pr_text_sha256(item):
        return "review.json does not cover the current head and text; have the item reviewed with bin/factory review run"
    if written_by(item, entries) is None:
        return "this session did not write the review.json that stands now"
    why = unseen(item, entries)
    return why and why + "; have the item reviewed with bin/factory review run"


def cmd_adopt(args):
    from factory.core import reviewrun

    if os.environ.get("FACTORY_AUTOMATED_SHIFT") or os.environ.get("FACTORY_REVIEW_SESSION"):
        raise SystemExit("only the owner's session adopts a review; have the item reviewed with bin/factory review run")
    item, entries = Item(args.item), transcripts.rows(args.transcript)
    if verdicts.schema(item) < 2:
        raise SystemExit("legacy items keep their Markdown review")
    why = refusal(item, entries, args.transcript)
    if why:
        raise SystemExit("not adopted: " + why)
    name = transcripts.session_of(written_by(item, entries))
    log = item.file("artifacts") / f"review-adopted-{name}.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(os.path.expanduser(args.transcript), log)
    reviewrun.record(item, "review", "adopted", transcripts.models(entries), name, log, adopted=True)
    print(json.dumps({**reviewrun._shown(item, "review"), "kind": "adopted"}, ensure_ascii=False))


def register(actions):
    parser = actions.add_parser("adopt", help="record a review that the reviewer model made in a session which the owner's session started by hand; "
                                              "the transcript must show the model, that this session wrote the review.json that stands now, and that it saw the current head and text")
    parser.add_argument("--item", required=True)
    parser.add_argument("--transcript", required=True, help="stream-json transcript of that session")
    parser.set_defaults(fn=cmd_adopt)

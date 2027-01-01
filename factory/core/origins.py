"""Where work comes from, in one set of words for the checked leads of a search and for items.

fastfetch #2905 and laravel-debugbar #2137 repaired what only our own probe reached, and nothing in the lead said so; FreshRSS
#9994 called itself "self-found" although a merged pull request had named the defect (2026-12-27).
"""
import argparse
import re

# A user's report, a maintainer who asked for it, a problem we met while using the program, or only our reading of its code.
KINDS = ("report", "maintainer", "use", "code-reading")
ASKED = {"report", "maintainer"}  # a person wants it, which takes a link to what the person wrote
PERSONS_WORDS = re.compile(r"https?://github\.com/[^/\s]+/[^/\s]+/(?:(?:issues|discussions)/\d+|pull/\d+#(?:issuecomment|discussion_r|pullrequestreview))")


def read(record):
    """{"kind", "url"} of a lead or of item.json. A claim without the link it needs, or one that the search's second reader took
    back, counts as our own reading."""
    claim = record.get("origin")
    kind, url = (claim.get("kind"), str(claim.get("url") or "")) if isinstance(claim, dict) else (None, "")
    if kind not in KINDS or kind in ASKED and not PERSONS_WORDS.match(url) or (record.get("checked") or {}).get("origin") == "code-reading":
        return {"kind": "code-reading", "url": None}
    return {"kind": kind, "url": url or None}


def asked(record):
    return read(record)["kind"] in ASKED


def argument(text):
    """The value of --origin: a kind, and after = the link to what the person wrote."""
    kind, _, url = text.partition("=")
    found = read({"origin": {"kind": kind, "url": url}})
    if found["kind"] != kind:
        raise argparse.ArgumentTypeError(f"{text!r}: choose report=<link>, maintainer=<link>, use or code-reading; the link leads to the issue, "
                                         "discussion or comment in which the person wrote it")
    return found

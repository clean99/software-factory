"""Deterministic disclosure for PR bodies; never changes replies.

Since 2026-11-27 (owner) the factory adds its own disclosure line only where an upstream rule
requires disclosure; a repository without such a rule gets the reviewed draft unchanged.
"""
import datetime as dt
import re

from factory.oss import policy
from factory.util import CONFIG, now, parse_iso, public_destinations


GENERIC_USE = re.compile(
    r"(?:I|we) (?:used|have used) (?:AI|LLM)(?: assistance| tools?)?"
    r"(?: (?:for|to prepare) (?:this|the) (?:contribution|pull request|PR|change))?"
    r"|(?:this (?:contribution|pull request|PR|change) (?:was |is )?)?"
    r"(?:generated|prepared|assisted) (?:with|by) (?:AI|an? LLM)"
    r"|this (?:contribution|pull request|PR|change) (?:includes|contains) AI[- ](?:generated|assisted) (?:code|content|changes)"
    r"|AI (?:used|assisted)|AI[- ](?:generated|assisted)", re.I)


def generic_attestation(text):
    statement = re.sub(r"^[-*] \[[ xX]\] ", "", text).strip("_*. ")
    return bool(GENERIC_USE.fullmatch(statement))


def existing_pr_body(body, rules, created_at, *, provenance=None):
    """Use GitHub's creation time, not today's date or mutable item metadata."""
    try:
        at = parse_iso(created_at)
        if at.tzinfo is None:
            raise ValueError("missing timezone")
    except (AttributeError, TypeError, ValueError) as error:
        raise ValueError("PR creation date is required to preserve disclosure on body edits") from error
    return new_pr_body(body, rules, at=at, provenance=provenance)


def default_line():
    repo = "https://github.com/" + public_destinations(CONFIG)[0]
    return (f"Prepared by an automated contribution pipeline that I build and operate ({repo}); "
            "the tests and evidence above were produced by it.")


def without_default_line(body):
    """The body with each line that is exactly default_line() removed and the blank lines around it merged.

    Every other byte stays, including text other tools appended after the line."""
    line = default_line()
    lines = body.split("\n")
    if line not in lines:
        return body
    kept, skip = [], False
    for i, text in enumerate(lines):
        if skip:
            skip = False
            if text == "":
                continue
        if text != line:
            kept.append(text)
            continue
        after = lines[i + 1] if i + 1 < len(lines) else None
        # Drop one blank separator so the paragraphs on either side keep a single blank line between them.
        if kept and kept[-1] == "" and (after == "" or after is None):
            kept.pop()
        elif not kept:
            skip = True
    result = "\n".join(kept)
    if body.endswith("\n") and not result.endswith("\n"):
        result += "\n"
    return result


def models_line(provenance):
    """Use observed IDs verbatim, grouping distinct role/effort pairs without agent identities."""
    if not isinstance(provenance, list) or not provenance:
        raise ValueError("model disclosure requires provenance rows from transcripts")
    models = {}
    for row in provenance:
        if not isinstance(row, dict):
            raise ValueError("invalid model disclosure provenance row")
        model, role, effort = (row.get(key) for key in ("model", "role", "effort"))
        if any(not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value
               for value in (model, role)):
            raise ValueError("model disclosure provenance must record a model and role")
        if effort is not None and (not isinstance(effort, str) or "\n" in effort or "\r" in effort):
            raise ValueError("invalid reasoning effort in provenance")
        models.setdefault(model.strip(), set()).add((role.strip(), (effort or "").strip()))
    details = []
    for model, roles in sorted(models.items()):
        uses = "; ".join(f"{role}, " + (f"effort {effort}" if effort else "reasoning effort not recorded")
                         for role, effort in sorted(roles))
        details.append(f"{model} ({uses})")
    repo = "https://github.com/" + public_destinations(CONFIG)[0]
    return f"AI disclosure: prepared by an automated contribution pipeline ({repo}); models: {', '.join(details)}."


def new_pr_body(body, rules, *, at=None, provenance=None):
    """Add the disclosure an upstream rule requires, after review, without rewriting the approved draft.

    Explicit upstream formats take precedence; a generic requirement without a format gets
    default_line(); no requirement adds nothing. Unrecognized instructions to use a format
    block shipping rather than silently substituting our own wording, and policy blockers
    still refuse.
    """
    if (at or now()).astimezone(dt.timezone.utc).date().isoformat() < CONFIG["public"]["disclosure_since"]:
        return body
    blocked = policy.blockers(rules)
    if blocked:
        raise ValueError("automation policy blocks submission: " + "; ".join(blocked))
    formats = rules.get("disclosure_formats", [])
    flags = rules.get("flags", {})
    resolved = {spec.get("rule") for spec in formats}
    unresolved = [rule for rule in flags.get("ai_disclosure_format", []) if rule not in resolved]
    if unresolved:
        raise ValueError("unsupported disclosure format; read the quoted rule: " + "; ".join(unresolved))
    if not formats:
        if not policy.disclosure_required(rules):
            return without_default_line(body)
        line = default_line()
        return body if line in body.splitlines() else body.rstrip() + "\n\n" + line + "\n"

    if any(re.search(r"\bhuman\b|\bpersonally\b|\bmanually\b", spec["text"], re.I) for spec in formats):
        raise ValueError("disclosure format requires a human attestation: " +
                         "; ".join(spec["text"] for spec in formats))
    for spec in formats:
        if spec["kind"] in {"checkbox", "literal"} and not generic_attestation(spec["text"]):
            raise ValueError("unsupported disclosure attestation; provenance cannot establish this statement: " + spec["text"])
        if spec["kind"] == "section" and not policy.SECTION.fullmatch(spec["text"]):
            raise ValueError("unsupported disclosure format: " + spec["text"])
    literals = {spec["text"] for spec in formats if spec["kind"] == "literal"}
    if len(literals) > 1:
        raise ValueError("conflicting disclosure footer formats: " + "; ".join(sorted(literals)))
    # Literal footers must remain last when a template also has a section.
    formats = sorted(formats, key=lambda spec: {"models": 1, "literal": 2}.get(spec["kind"], 0))
    for spec in formats:
        kind, text = spec["kind"], spec["text"]
        if kind == "checkbox":
            checked = re.sub(r"\[[ xX]\]", "[x]", text, count=1)
            pattern = re.escape(text).replace(r"\[\ \]", r"\[[ xX]\]")
            body, count = re.subn("(?m)^" + pattern + "$", lambda _: checked, body)
            if not count and checked not in body.splitlines():
                body = body.rstrip() + "\n\n" + checked + "\n"
        elif kind == "section":
            heading = re.escape(text)
            match = re.search("(?m)^" + heading + r"\s*$", body)
            if match:
                following = body[match.end():]
                end = re.search(r"(?m)^#{1,6} ", following)
                section = following[:end.start()] if end else following
                if default_line() not in section:
                    body = body[:match.end()] + "\n\n" + default_line() + "\n" + following
            else:
                body = body.rstrip() + "\n\n" + text + "\n\n" + default_line() + "\n"
        elif kind == "models":
            line = models_line(provenance)
            if line not in body.splitlines():
                body = body.rstrip() + "\n\n" + line + "\n"
        elif kind == "literal":
            # A prescribed final line stays final, including on a second render.
            body = "\n".join(line for line in body.splitlines() if line != text).rstrip()
            body += "\n\n" + text + "\n"
        else:
            raise ValueError(f"unsupported disclosure format: {kind}")
    return body

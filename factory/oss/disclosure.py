"""Deterministic disclosure for PR bodies; never changes replies.

Since 2026-11-27 (owner) the factory adds its own disclosure line only where an upstream rule
requires disclosure; a repository without such a rule gets the reviewed draft unchanged.
"""
import datetime as dt
import re

from factory.core import slop
from factory.oss import policy
from factory.util import CONFIG, now, parse_iso, public_destinations


GENERIC_USE = re.compile(
    r"(?:I|we) (?:used|have used) (?:AI|LLM)(?: assistance| tools?)?"
    r"(?: (?:for|to prepare) (?:this|the) (?:contribution|pull request|PR|change))?"
    r"|(?:this (?:contribution|pull request|PR|change) (?:was |is )?)?"
    r"(?:generated|prepared|assisted) (?:with|by) (?:AI|an? LLM)"
    r"|this (?:contribution|pull request|PR|change) (?:includes|contains) AI[- ](?:generated|assisted) (?:code|content|changes)"
    r"|(?:LLM/AI|AI/LLM|AI|LLM)(?: coding)? (?:assistants?|tools?) (?:were|was) involved in creating"
    r" (?:the )?(?:(?:C|C\+\+|C#|Go|Rust|Python|Java|JavaScript|TypeScript|Ruby|PHP|Lua|Perl|shell|source) )?code"
    r"(?: or other (?:included )?content)?"
    r"|AI (?:used|assisted)|AI[- ](?:generated|assisted)", re.I)
CHOICE = re.compile(r"[-*] \[[ xX]\] (Yes|No), (.+)")
TASK = re.compile(r"\s*(?:>\s*)*(?:(?:[-*+]|\d+[.)])\s*)?\[([ xX])\]\s*(.*)")


def plain(text):
    """Lowercase words without HTML, emphasis marks, leading punctuation, a final period or repeated spaces."""
    text = re.sub(r"<!--.*?-->|<[^>]*>", " ", text)
    text = re.sub(r"[*_~`]", "", text)
    return " ".join(text.split()).lower().lstrip("([{'\"-–—: ").rstrip(". ")


NEGATION = re.compile(r"\b(?:not|none|never|no|nope|without|zero|n/a)\b|n't\b|-free\b")


def keeps_negative_answer_unticked(body, statement, yes):
    """Whether the body keeps the template's "No, <statement>" line unticked and ticks no No answer.

    The choice block is the run of task items around that unticked line: there, any ticked item
    other than "Yes, <yes>" refuses. Anywhere else a ticked item refuses when it repeats the
    No statement or negates AI use."""
    answer, statement, yes = plain("No, " + statement), plain(statement), plain("Yes, " + yes)
    blocks, block = [], []
    for line in body.splitlines() + [""]:
        match = TASK.fullmatch(line)
        if match:
            block.append((match[1] != " ", plain(match[2])))
        elif block:
            blocks.append(block)
            block = []
    kept = False
    for block in blocks:
        choice = (False, answer) in block
        kept = kept or choice
        for ticked, item in block:
            if not ticked:
                continue
            if (choice and item != yes) or statement in item or (
                    re.search(r"\b(?:ai|llm)\b", item) and NEGATION.search(item)):
                return False
    return kept


def generic_attestation(text):
    statement = re.sub(r"^[-*] \[[ xX]\] ", "", text).strip("_*. ")
    return bool(GENERIC_USE.fullmatch(statement))


def pr_formats(formats):
    """The formats that govern a PR body, and the checkbox lines it must leave unticked.

    Issue and discussion forms do not govern PR bodies. Adjacent template lines
    "Yes, <generic AI use>" and "No, ... not ..." are one choice: the Yes line is
    ticked, its statement without "Yes, " is what gets attested, and the No line
    must stay unticked; both still face the human-attestation check. A negative
    checkbox outside such a pair stays, so it still refuses."""
    formats = [spec for spec in formats if not policy.FORM_SOURCE.search(spec.get("source", ""))]

    def choice(spec):
        path, _, line = spec.get("source", "").rpartition(":")
        match = CHOICE.fullmatch(spec["text"]) if spec["kind"] == "checkbox" and line.isdigit() else None
        return (match[1].lower(), match[2].strip("_*. "), path, int(line)) if match else None

    kept, unticked, paired = list(formats), [], set()
    for no in formats:
        answer = choice(no)
        if not answer:
            continue
        word, no_statement, path, line = answer
        # Only a plain denial of AI involvement or use; a No about review or testing is a different question.
        if (word != "no" or not re.search(r"\bnot (?:involved|used)\b", no_statement, re.I)
                or re.search(r"review|test|verif|check", no_statement, re.I)):
            continue
        for index, yes in enumerate(kept):
            other = choice(yes)
            if not other:
                continue
            other_word, yes_statement, other_path, other_line = other
            if (other_word == "yes" and other_path == path and abs(other_line - line) == 1
                    and (other_path, other_line) not in paired and GENERIC_USE.fullmatch(yes_statement)):
                paired.add((other_path, other_line))
                kept[index] = dict(yes, statement=yes_statement)
                kept.remove(no)
                unticked.append(dict(no, statement=no_statement, yes=yes_statement))
                break
    return kept, unticked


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


CLAUDE_MODEL = re.compile(r"claude-(opus|sonnet|haiku|fable)-(\d+)(?:[-.](\d{1,2}))?(?:-\d{8})?")
ROUTED_MODEL = re.compile(r"(?:claude-)?(gpt|deepseek)-v?(\d+)(?:[-.](\d{1,2}))?((?:-[a-z]+)*?)(?:-\d{4,8})?(?:-ap)?(?:-(?:low|medium|high|xhigh|max))?")


def public_model(name):
    """The name that the maker of the model uses. A transcript shows the name of our route to it, which says "claude" for every maker."""
    name = name.strip().removesuffix("[1m]")
    claude = CLAUDE_MODEL.fullmatch(name)
    if claude:
        return f"Claude {claude[1].title()} " + ".".join(filter(None, claude.group(2, 3)))
    routed = ROUTED_MODEL.fullmatch(name)
    if routed:
        maker = {"gpt": "GPT-", "deepseek": "DeepSeek V"}[routed[1]]
        return maker + ".".join(filter(None, routed.group(2, 3))) + routed[4].replace("-", " ").title()
    if slop.MODEL_ROUTE.search(name):
        raise ValueError(f"{name} is a route of ours; teach disclosure.public_model the public name of this model")
    return name


def models_line(provenance):
    """Name the observed models, grouping distinct role/effort pairs without agent identities."""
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
        models.setdefault(public_model(model), set()).add((role.strip(), (effort or "").strip()))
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
    flags = rules.get("flags", {})
    resolved = {rule for spec in rules.get("disclosure_formats", [])
                for rule in ([spec["rule"]] if spec.get("rule") else []) + list(spec.get("rules", []))}
    unresolved = [rule for rule in flags.get("ai_disclosure_format", []) if rule not in resolved]
    if unresolved:
        raise ValueError("unsupported disclosure format; read the quoted rule: " + "; ".join(unresolved))
    formats, unticked = pr_formats(rules.get("disclosure_formats", []))
    for spec in unticked:
        # A ticked No is a claim we cannot make; refuse rather than judge its wording.
        if not keeps_negative_answer_unticked(body, spec["statement"], spec["yes"]):
            raise ValueError("the PR text must keep the template's negative answer unticked, tick only the matching "
                             "Yes in its choice and claim no other absence of AI: " + spec["text"])
    if not formats:
        if not policy.disclosure_required(rules):
            return without_default_line(body)
        line = default_line()
        return body if line in body.splitlines() else body.rstrip() + "\n\n" + line + "\n"

    if any(re.search(r"\bhuman\b|\bpersonally\b|\bmanually\b", spec["text"], re.I) for spec in formats + unticked):
        raise ValueError("disclosure format requires a human attestation: " +
                         "; ".join(spec["text"] for spec in formats + unticked))
    for spec in formats:
        if spec["kind"] in {"checkbox", "literal"} and not generic_attestation(spec.get("statement", spec["text"])):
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

"""Read a repo's contribution rules and surface the ones that change what we may do.

Heuristic by design: it prints the matching lines with their file so a person or agent reads
the actual rule. The gate verifies issue preconditions against GitHub rather than trusting flags in item.json.
"""
import base64
import datetime as dt
import pathlib
import re

from factory.oss import community, records
from factory.util import CONFIG, ROOT, CommandError, gh_json, iso, parse_iso, read_json, write_json

VERSION = 21

FILES = [
    "CONTRIBUTING.md", ".github/CONTRIBUTING.md", "docs/CONTRIBUTING.md", "CONTRIBUTING.rst",
    "contributing.md", ".github/contributing.md", "docs/contributing.md", ".github/commit-convention.md",
    "AGENTS.md", "CLAUDE.md", ".github/copilot-instructions.md", "AI_POLICY.md", ".github/AI_POLICY.md",
    "AI-POLICY.md", "docs/AI_POLICY.md", "AI.md", ".github/AI.md", "docs/AI.md", "AI_POLICY.rst", ".github/pull_request_template.md", ".github/PULL_REQUEST_TEMPLATE.md",
    "PULL_REQUEST_TEMPLATE.md", "docs/pull_request_template.md", "CODE_OF_CONDUCT.md",
    ".github/CODE_OF_CONDUCT.md", "docs/CODE_OF_CONDUCT.md",
]

WORKFLOW_RULES = {
    "linked_issue_enforced": re.compile(
        r"closed automatically|closing keyword|(?:does ?n[o']t|not) link(?:ed)? to (?:any |an )?(?:existing )?issue|not assigned to you",
        re.I,
    ),
}

# A workflow that closes the pull requests of accounts it takes for automated is a ban: vuejs/core says so nowhere else
# (2026-12-25). The scan alone is not: FreshRSS only sets labels (2026-12-26). The action closes nothing unless auto-close is
# set; vuejs/core lets it report and closes in a step of its own.
ACCOUNT_SCAN = re.compile(r"\buses[\"']?:\s*[\"']?[^\s\"']*agentscan[^\s\"']*@", re.I)
SCAN_CLOSES = re.compile(r"\bauto-close[\"']?\s*:\s*(?![\"']?(?:false|no|off)\b)\S|\bstate[\"']?\s*[:=]\s*[\"']?closed\b"
                         r"|\bgh (?:pr|issue) close\b|\buses[\"']?:\s*\S*\bclose-(?:pull|pr|issue)", re.I)
SAYS_AUTOMATED = re.compile(r"\baccount looks automated\b|\bwithout a human behind it\b", re.I)

ISSUE_REQUIREMENTS = {
    "linked_issue_closing_keyword": re.compile(r"\bclosing[- ]keywords?\b", re.I),
    "linked_issue_assignment": re.compile(r"\bassign(?:ed|ment|ees?)?\b", re.I),
}

NO_AI_ATTRIBUTION = re.compile(r"\b(do not|don't|never|no)\b[^.\n]{0,40}\b(include|add|use)?\b[^.\n]{0,20}\bAI[- ]?(attribution|co-?author|footer|signature)", re.I)
# "(no AI assistance)" in an answer option ("By a user of FreshRSS (no AI assistance)", #9978 on 2026-12-26)
# states how a bug was found; it is not a ban on AI contributions.
ATTRIBUTION_LABEL = re.compile(r"\(\s*no\s+AI(?:\s+assistance)?\s*\)", re.I)
# A checkbox option saying who found a bug (FreshRSS PR template) is bug provenance, not an AI-use disclosure
# for the contribution itself, so the factory neither checks it nor treats it as an unsupported attestation.
BUG_ORIGIN_OPTION = re.compile(r"^\s*(?:not\s+)?by\s+a\s+(?:user|human|contributor|maintainer)\b", re.I)
# SECURITY.md governs vulnerability reports, not pull request descriptions; its disclosure request is not a PR format.
SECURITY_POLICY = re.compile(r"(?:^|/)SECURITY\.md$", re.I)

REPRO_FIELD = re.compile(r"reproduc|\brepro\b|stackblitz|codesandbox|minimal example", re.I)

RULES = {
    "collaborators_only": re.compile(
        r"(pull requests|PRs)[^.\n]{0,40}\b(limited|restricted)\s+to[^.\n]{0,40}\b(collaborators|maintainers|team members|core team)"
        r"|(do not|don't|won't|will not|no longer)\s+accept\w*\s+(pull requests|PRs|code contributions)\s+from\s+(non-collaborators|outside|external|the community)"
        r"|not accepting\s+(external|outside|community)\s+(pull requests|PRs|contributions)"
        r"|disabled\s+(pull requests|PRs)[^\n]{0,200}?\bfor\s+(outside|external)\s+contributors"
        r"|\bnot\s+accepting\s+(\*\*)?(contributions|pull requests|PRs)\b"
        r"|\b(pull requests|PRs)\s+are\s+(turned off|disabled|closed)\s+for\s+this\s+repo",
        re.I,
    ),
    "ai_disclosure": re.compile(
        r"\b(disclos|declar|indicat|mention|state|note|label)\w*[^.\n]{0,80}\b(ai|llm|copilot|chatgpt|claude|cursor|codex|generated|tool)\b"
        r"|From <Tool|Assisted-by|Generated-by|AI[- ]assist|automated agent|ai usage",
        re.I,
    ),
    "claim_first": re.compile(
        r"\b(assign|claim|approv|discuss|open an issue)\w*[^.\n]{0,80}\b(before|first|prior to)\b"
        r"|\bbefore (you )?(start|open|submit)\w*[^.\n]{0,60}\b(issue|discuss|assign)",
        re.I,
    ),
    "human_prose": re.compile(
        r"\b(descriptions?|comments?|prose|communications?|issues?|pull requests?)\b[^.\n]{0,80}\b(must|should|prefer)\b[^.\n]{0,40}\b(human[- ](?:written|authored)|written by (?:a )?human|yourself|your own words|by you)\b"
        r"|\b(do not|don't|never)\s+use\s+(ai|llms?)\s+to\s+write"
        r"|\bprefer\b[^.\n]{0,40}\b(descriptions?|comments?)\b[^.\n]{0,60}\byourself\b"
        r"|\bnever let an llm speak for you\b",
        re.I,
    ),
    "cla": re.compile(
        r"\bCLA\b|Contributor License Agreement|\bDCO\b|Developer Certificate of Origin|Signed-off-by"
        r"|\bsign[- ]?off\b[^.\n]{0,30}\bcommits?\b|\bcommits?\b[^.\n]{0,30}\bsigned[- ]off\b|git commit -s\b",
        re.I,
    ),
    "changeset": re.compile(r"\bchangesets?\b|pnpm changeset|npx changeset", re.I),
    "tests_required": re.compile(r"\b(add|include|write)\w*[^.\n]{0,40}\btests?\b", re.I),
    # mobx CONTRIBUTING.md:32, "less than 20 lines of code changed" (2026-12-26).
    "size_rule": re.compile(r"\b(?:(?:less|fewer|smaller|more) than|under|below|at most|up to|max(?:imum)?(?: of)?|exceed\w*)\s+~?\d+\s+(?:\w+\s+){0,2}(?:lines|LOC)\b", re.I),
    "screenshots": re.compile(r"\b(screenshot|screen recording|gif|video|demo)\w*", re.I),
    "no_trivial": re.compile(r"\b(typo|cosmetic|trivial|drive-by)\w*[^.\n]{0,80}\b(not|won't|will not|reject|close)", re.I),
}


AI = r"(?:(?<![A-Za-z0-9])AI(?![A-Za-z0-9])|\bLLMs?\b|artificial intelligence|large language models?|\b(?:ChatGPT|Copilot|Claude|Codex|Cursor)\b(?![-*])|automated (?:agents?|contributions?|pull requests?)|autonomous (?:AI )?agents?)"
AI_BAN = re.compile(
    rf"\b(?:do not|don't|won't|will not|never|not)\s+(?:accept|allow|merge|review|submit|use)\b[^.\n]{{0,140}}{AI}"
    rf"|\b(?:do not|don't|never)\s+(?:open|send|create|file|raise)\s+(?:a\s+|any\s+)?(?:pull requests?|PRs?)\b[^.\n]{{0,140}}{AI}"
    rf"|\bno\s+(?:{AI}|(?:part|portion|use|usage|contributions?|code)\b[^.\n]{{0,140}}{AI})"
    rf"|\b(?:ban\w*|prohibit\w*|forbid\w*|reject\w*|declin\w*|refus\w*|refrain from)\b[^.\n]{{0,140}}{AI}"
    rf"|{AI}[^.\n]{{0,140}}\b(?:not (?:currently )?(?:accepted|allowed|permitted|welcome|used)|do not accept|don't accept|banned|prohibited|forbidden|will be closed|rejected|declined)\b"
    rf"|\b(?:have not|did not|haven't|didn't|does not|do not|not|never)\s+(?:used?|generated|written|contain|include)[^.\n]{{0,80}}{AI}", re.I)
AI_RESTRICTION = re.compile(
    rf"{AI}[^.\n]{{0,180}}\b(?:discouraged|restricted|prior (?:approval|permission)|explicit (?:approval|permission)|only (?:for|to|if|when|be used|used)|must (?:obtain|get|seek|be approved)|human (?:oversight|review)|reviewed by (?:a )?human)\b"
    rf"|\b(?:discourage\w*|restrict\w*|prior approval|explicit permission|human review)[^.\n]{{0,140}}{AI}"
    rf"|{AI}[^.\n]{{0,100}}\b(?:requires?|needs?)[^.\n]{{0,40}}\b(?:approval|permission)\b", re.I)
FORMAT = re.compile(r"last line|final line|checkbox|section|following format|exact(?:ly)? (?:text|wording)|trailer|footer|`|\b(?:models?|versions?|prompts?|tools?|extent|scope|reasoning effort)\b", re.I)
# Cues that prescribe how to write the disclosure. A clause that only names "tools" asks for content,
# not a format: a PR template's AI section collects it, so it is not an unsupported format by itself.
FORMAT_CUES = re.compile(r"<[^>]+>|\{[^}]+\}|\b(?:models?|versions?|prompts?|extent|scope|reasoning effort)\b"
                         r"|last line|final line|checkbox|section|following format|exact(?:ly)? (?:text|wording)"
                         r"|trailer|footer|`|[\"“]", re.I)
MODEL_FIELDS = {"model": r"\bmodels?\b", "version": r"\bversions?\b", "effort": r"\breasoning effort\b"}
MODEL_EXTRA_FORMAT = re.compile(
    r"<[^>]+>|\{[^}]+\}|[`\"“]|\b(?:last line|final line|checkbox|section|format|exact(?:ly)? (?:text|wording)"
    r"|trailer|footer|prompts?|extent|scope)\b", re.I)
DISCLOSE = re.compile(
    r"^(?:[-*] )?(?:please )?(?:disclos\w*|declar\w*|indicat\w*|mention|state|include|write|use|add|label|specify|list)\b"
    r"|\b(?:must|should|required to)\s+(?:be |clearly )?(?:disclos\w*|declar\w*|indicat\w*|mention|state|include|write|use|add|label|specify|list)\b"
    r"|\b(?:last|final) line[^.]*\bmust\b", re.I)
# Outside an AI section, only a clause that itself concerns AI use is a disclosure instruction.
ABOUT_AI_USE = re.compile(rf"{AI}|\b(?:disclos|declar|indicat|mention|label|attribut)\w*|\b(?:assist|generat)\w*|co-authored|\b(?:trailer|footer)\b", re.I)
# An inclusive qualifier ("including any code generated with AI") is conditional scope, not a claim that AI was used.
INCLUSIVE_AI = re.compile(rf"\b(?:including|if any)\b[^.;\n]{{0,80}}{AI}", re.I)
# A tool's name inside a link target or a dot-directory path (`.claude/skills/x.md`) names a file, not AI use.
TOOL_PATH = re.compile(r"\]\([^)\s]*\)|(?<![\w/])(?:[\w.-]+/)*\.[\w-]+/[\w./-]*")
# "Ideas about how to make AI SDK better" is about the project of that name (vercel/ai CONTRIBUTING.md, 2026-12-25).
AI_PRODUCT = re.compile(r"\bAI (?:SDK|Gateway|Elements)\b")
# A file path or URL in a code span (`media/header_ai.png`) is not an AI term, and a rule cannot sit wholly inside one name (`ai-rejected`).
CODE_PATH = re.compile(r"`[^`\s]*(?:/[^`\s]*|\.\w{1,5})`|https?://[^\s)`]+")
# "use `https://open-sandbox.ai` only as a public site entry point" is about that site (OpenSandbox AGENTS.md, 2026-12-25).
WEB_ADDRESS = re.compile(r"https?://[^\s)`]+")
CODE_NAME = re.compile(r"`[^`\s]+`")
# A tool's file name in a heading (`# CLAUDE.md`) names that file; it does not open an AI section.
FILE_NAME = re.compile(r"(?<![\w/.-])[\w.-]+\.(?:md|mdc|txt|ya?ml|json)\b", re.I)
SECTION = re.compile(r"#{1,6}\s+(?:AI|LLM|automation)(?:[- ]assistance)?\s+(?:usage|use|disclosure|declaration)|#{1,6}\s+AI assistance", re.I)

# An instruction to disclose AI use: a disclose, declare, indicate, mention or label verb and an AI term in one clause, not negated.
DISCLOSURE_REQUIRED = re.compile(rf"\b(?:disclos|declar|indicat|mention|label(?!:))\w*\b[^.\n]{{0,80}}{AI}|{AI}[^.\n]{{0,80}}\b(?:disclos|declar|indicat|mention|label(?!:))\w*", re.I)
NOT_REQUIRED = re.compile(r"\b(?:do not|don't|doesn't|does not|no need|not (?:required|necessary|needed)|never|optional)\b", re.I)


FORM_SOURCE = re.compile(r"/(?:ISSUE|DISCUSSION)_TEMPLATE/")


def disclosure_required(rules):
    """Quoted upstream lines that ask contributors to disclose AI use without prescribing a format.

    Read from the scan's saved ai_disclosure lines, so it needs no new scan. A line counts only when a
    disclosure verb and an AI term share one clause and the clause does not negate it."""
    found = []
    for quote in rules.get("flags", {}).get("ai_disclosure", []):
        source, _, text = quote.partition(": ")
        if FORM_SOURCE.search(source):
            continue  # issue and discussion forms do not govern PR bodies
        if any(DISCLOSURE_REQUIRED.search(clause) and not NOT_REQUIRED.search(clause)
               for clause in re.split(r";|(?<=[.!?])\s+", text)):
            found.append(quote)
    return found


def restrictive_text(text):
    """Remove explicit permissions, not adjacent restrictions in the same rule."""
    text = text.replace("’", "'")
    text = re.sub(r"\bno restrictions? (?:on|for)\b", "permit", text, flags=re.I)
    text = re.sub(r"\b(?:(?:do|does|did|will|must|should) not|don't|doesn't|won't|never)\s+"
                  r"(?:ban\w*|prohibit\w*|forbid\w*|reject\w*|declin\w*|refus\w*|discourag\w*|restrict\w*)\b",
                  "permit", text, flags=re.I)
    text = re.sub(r"\bnot\s+(?:banned|prohibited|forbidden|rejected|declined|discouraged|restricted)\b",
                  "permitted", text, flags=re.I)
    text = re.sub(r"\b(?:(?:do|does) not|don't|doesn't|never)\s+(?:require|need)\s+"
                  r"(?:(?:any|prior|explicit|human|maintainer)\s+)*(?:approval|permission|review)\b",
                  "permit", text, flags=re.I)
    text = re.sub(r"\b(?:require\w*|need\w*)\s+no\s+(?:prior\s+)?(?:approval|permission)\b"
                  r"|\bno\s+(?:prior\s+)?(?:approval|permission)\s+is\s+required\b",
                  "permit", text, flags=re.I)
    # Understanding, testing and disclosure are contributor responsibilities, not
    # limits on which tasks automation may perform. Other conditions stay blocked.
    neutral = set("you your their its the this a an all every any code changes contribution contributions "
                  "contributor contributors they it use usage is are be was have has been and or must should "
                  "understand understood review reviewed test tested tests testing take responsibility for "
                  "disclose disclosed declare declared clearly fully in pr pull request description".split())

    def condition(match):
        words = set(re.findall(r"[a-z]+", match[1].lower()))
        if words <= neutral and words & {"understand", "review", "test", "tested", "disclosed", "disclose", "declared"}:
            return ""
        return match[0]

    return re.sub(r"\bonly (?:if|when)\s+([^.;\n]+)", condition, text, flags=re.I)


def states_rule(pattern, clause):
    """Whether the pattern matches somewhere other than wholly inside one code-span name."""
    names = [name.span() for name in CODE_NAME.finditer(clause)]
    for hit in pattern.finditer(clause):
        if not any(start <= hit.start() and hit.end() <= end for start, end in names):
            return True
    return False


def automation_rules(texts):
    """Quote restrictions and bind each supported format to its own instruction.

    Generic declarations and recorded model details are renderable. A heading or
    checkbox never satisfies a separate instruction to supply other details.
    """
    flags, formats, generic_tool_rules = {}, [], []
    for path, text in texts.items():
        heading = ""
        for match in re.finditer(r"(?m)^#{1,6} [^\n]*|^[ \t]*[-*] \[[ xX]\][^\n]*|"
                                 r"[^\n]+(?:\n(?!\s*\n|#{1,6} |[ \t]*[-*] \[)[^\n]+)*", text):
            paragraph = match[0]
            n = text.count("\n", 0, match.start()) + 1
            flat = " ".join(paragraph.split())
            if re.match(r"#{1,6} ", flat):
                heading = flat
            # A parenthetical names the harnesses a skill serves, not the section's subject.
            heading_subject = re.sub(r"\([^)]*\)", " ", FILE_NAME.sub(" ", heading))
            context = (heading + ": " if re.search(AI, heading_subject, re.I) and heading != flat else "") + flat
            quote, source = f"{path}:{n}: {context}", f"{path}:{n}"
            if NO_AI_ATTRIBUTION.search(context):
                flags.setdefault("no_ai_attribution", []).append(quote)
            candidate = restrictive_text(context)
            for key, pattern in (("ai_ban", AI_BAN), ("ai_restriction", AI_RESTRICTION)):
                clause = NO_AI_ATTRIBUTION.sub("", candidate) if key == "ai_ban" else candidate
                if key == "ai_ban":
                    clause = ATTRIBUTION_LABEL.sub("", clause)
                if states_rule(pattern, CODE_PATH.sub(" ", clause)):
                    flags.setdefault(key, []).append(quote)
            if SECURITY_POLICY.search(path) or not re.search(AI, TOOL_PATH.sub(" ", context), re.I):
                continue
            if re.match(r"[-*] \[[ xX]\] ", flat):
                option = re.sub(r"^[-*] \[[ xX]\]\s*", "", flat)
                if not BUG_ORIGIN_OPTION.match(option) and re.search(AI, TOOL_PATH.sub(" ", INCLUSIVE_AI.sub(" ", flat)), re.I):
                    formats.append({"kind": "checkbox", "text": flat, "source": source})
                continue
            if "pull_request_template" in path.lower() and SECTION.fullmatch(flat):
                formats.append({"kind": "section", "text": flat, "source": source})
                continue
            for clause in re.split(r";|(?<=[.!?])\s+", re.sub(r"([.!?])[*_]+(?=\s|$)", r"\1", flat)):
                if not FORMAT.search(clause) or not DISCLOSE.search(clause.strip().replace("**", "")):
                    continue
                if context == flat and not ABOUT_AI_USE.search(AI_PRODUCT.sub(" ", TOOL_PATH.sub(" ", WEB_ADDRESS.sub(" ", clause)))):
                    continue
                # Quoted forbidden examples are not affirmative instructions.
                if re.search(r"\b(?:do not|don't|never)\b", clause, re.I):
                    continue
                rule = f"{source}: {clause}"
                flags.setdefault("ai_disclosure_format", []).append(rule)
                fields = [field for field, pattern in MODEL_FIELDS.items() if re.search(pattern, clause, re.I)]
                if fields and not MODEL_EXTRA_FORMAT.search(clause):
                    formats.append({"kind": "models", "text": clause, "source": source, "rule": rule, "fields": fields})
                    continue
                if re.search(r"<[^>]+>|\{[^}]+\}|\b(?:models?|versions?|prompts?|tools?)\b", clause, re.I):
                    if re.search(r"\btools?\b", clause, re.I) and not FORMAT_CUES.search(clause):
                        generic_tool_rules.append(rule)
                    continue
                for literal in re.findall(r"`([^`\n]+)`|[\"“]([^\"”\n]+)[\"”]", clause):
                    value = next(v for v in literal if v)
                    if re.search(AI, value, re.I):
                        formats.append({"kind": "section" if value.startswith("#") else "literal",
                                        "text": value, "source": source, "rule": rule})
    # Keep distinct source-rule bindings, including repeated identical wording; for wording an issue
    # or discussion form shares with a PR template, keep the PR template's row, which governs PR bodies.
    unique = {}
    for row in formats:
        key = (row["kind"], row["text"], row.get("rule"))
        if key in unique and FORM_SOURCE.search(row["source"]) and not FORM_SOURCE.search(unique[key]["source"]):
            continue
        unique[key] = row
    if generic_tool_rules:
        section = next((row for row in unique.values() if row["kind"] == "section"
                        and not FORM_SOURCE.search(row.get("source", ""))), None)
        if section is not None:
            section["rule"] = generic_tool_rules[0]
            if len(generic_tool_rules) > 1:
                section["rules"] = generic_tool_rules[1:]
    return flags, list(unique.values())


ENDORSEMENTS = "lines/oss/ai-endorsements.json"
_AI_WORK = r"(?:all\s+)?AI-(?:assisted|generated)\s+(?:contributions|code|changes|issues or PRs|PRs|pull requests)"
# The complete sentences the owner's endorsement covers, matched whole after markdown is stripped. This
# is an allowlist: a policy worded any other way stays blocked until a reviewed change adds its wording
# here with a test.
COVERED = [re.compile(r"^" + pattern + r"\.?$", re.I) for pattern in (
    # disclosure, which the factory gives wherever a repository asks for it
    r"(?:please\s+)?(?:(?:contributors|you)\s+must\s+)?disclose\s+(?:AI usage|AI use|the use of AI(?: tools)?|when AI tools were used)"
    r"(?:\s+and\s+include\s+the\s+model(?: name)?,\s+version,\s+and\s+reasoning effort(?: level)?\s+in\s+issues and PRs)?"
    r"(?:\s+to\s+reduce\s+maintainer\s+fatigue)?",
    r"if\s+the\s+exact\s+model\s+or\s+reasoning\s+effort(?: level)?\s+is\s+unavailable,\s+state\s+that\s+rather\s+than\s+guessing",
    # a person's responsibility and review
    r"(?:you are|the (?:human )?contributor is|contributors are)\s+(?:fully\s+)?responsible\s+for\s+" + _AI_WORK
    + r"\s+(?:you|they)\s+submit",
    r"(?:" + _AI_WORK + r"\s+)?must\s+be\s+reviewed\s+by\s+(?:a\s+human|you)(?:\s+who\s+understands\s+(?:them|it))?",
    # closing low-quality or unreviewed AI work, and banning repeated slop
    r"(?:low-quality or unreviewed|unreviewed or low-quality|low-quality|unreviewed)\s+AI(?:-generated)?\s+"
    r"(?:content|PRs|pull requests|contributions|code)\s+will\s+be\s+closed(?:\s+immediately)?",
    r"contributors\s+who\s+submit\s+repeated\s+low-quality\s+(?:\(\"slop\"\)\s+)?(?:PRs|pull requests|contributions)\s+will\s+be\s+"
    r"banned(?:\s+without\s+prior\s+warning)?",
    r"bans\s+may\s+be\s+lifted\s+if\s+you\s+commit\s+to\s+contributing(?:\s+to\s+\w+)?\s+in\s+accordance\s+with\s+"
    r"(?:this|the)\s+policy(?:\s+above)?",
    r"you\s+may\s+request\s+an\s+unban\s+via\s+our\s+\w+",
)]
# Section headings and bold labels allowed around covered sentences, also matched whole.
TITLES = re.compile(r"^(?:#+\s*)?(?:AI|AI (?:usage )?polic(?:y|ies)(?: for contributors)?|AI contributions|AI assistance|AI usage|"
                    r"(?:please )?disclose AI usage|full responsibility|quality standards|ban policy):?$", re.I)


def hard_blockers(rules):
    """Rules no endorsement covers: human-written prose and a ban on AI attribution outside commits."""
    flags = rules.get("flags", {})
    found = list(flags.get("human_prose", []))
    for quote in flags.get("no_ai_attribution", []):
        text = re.split(r":\d+: ", quote, maxsplit=1)[-1]
        commit_only = re.search(r"\bcommits?\b", text, re.I) and not re.search(
            r"\bPRs?\b|pull requests?|descriptions?|issues?|comments?|docs|release notes", text, re.I)
        if not commit_only:
            found.append(quote)
    return list(dict.fromkeys(found))


def ai_rules(rules):
    flags = rules.get("flags", {})
    return list(dict.fromkeys(quote for key in ("ai_ban", "ai_restriction") for quote in flags.get(key, [])))


def endorsements(root=None):
    return read_json(pathlib.Path(root or ROOT) / ENDORSEMENTS) or {}


def endorsed(rules, root=None):
    """AI-policy quotes of this repository that the owner's recorded endorsement covers, by exact text."""
    from factory.core.repos import canonical

    data = endorsements(root)
    if not data.get("owner", {}).get("quote") or not rules.get("repo"):
        return []
    entry = data.get("repos", {}).get(canonical(rules["repo"]).lower(), {})
    recorded = set(entry.get("quotes", []))
    return [quote for quote in ai_rules(rules) if quote in recorded]


def blockers(rules, root=None):
    from factory.oss import lanes

    covered = set(endorsed(rules, root))
    hard = hard_blockers(rules)
    repo = rules.get("repo")
    if repo:
        try:
            mode = lanes.prose_mode(repo)
        except (OSError, ValueError):
            mode = None
        if mode == "email-hitl":
            human_prose_quotes = set((rules.get("flags") or {}).get("human_prose") or [])
            hard = [quote for quote in hard if quote not in human_prose_quotes]
    found = [quote for quote in ai_rules(rules) if quote not in covered] + hard
    return list(dict.fromkeys(found))


def _plain(part):
    """The text of a fragment with markdown links, emphasis and code marks removed and spaces collapsed."""
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", part)
    for mark in ("**", "__", "`"):
        text = text.replace(mark, "")
    return " ".join(text.split())


def unendorsable(quote):
    """The parts of an AI-policy quote that the owner's endorsement does not cover.

    Every sentence or bullet must be one of the COVERED sentences in full; the heading and any bold
    label must be one of the TITLES. At least one covered sentence must be present. Anything else is
    returned, so it stays blocked.
    """
    body = re.split(r":\d+: ", quote, maxsplit=1)[-1].replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')
    heading, rest = "", body
    if body.startswith("#") and ": " in body:
        heading, rest = body.split(": ", 1)
    beyond = [heading] if heading and not TITLES.match(heading.strip()) else []
    covered = False
    for part in re.split(r"(?<=[.;])\s+|(?<=[.;]\*\*)\s+|\s+[-*]\s+(?=\S)", rest):
        part = re.sub(r"^[-*]\s+", "", part.strip())
        if not part:
            continue
        text = _plain(part)
        if any(rule.match(text) for rule in COVERED):
            covered = True
        elif not (re.fullmatch(r"\*\*[^*]+\*\*:?", part) and TITLES.match(text)):
            beyond.append(part)
    if not covered and not beyond:
        beyond.append(body)
    return beyond


def with_endorsements(before, after):
    """The saved endorsements `before` with those of `after` that stay within the owner's wording. The coordinator adds them
    under the standing endorsement of 2026-11-22; anything else in this file changes by a release."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return before
    repos = dict(before.get("repos") or {})
    for repo, entry in (after.get("repos") or {}).items():
        quotes = entry.get("quotes") if isinstance(entry, dict) else None
        if isinstance(quotes, list) and quotes and all(isinstance(quote, str) and not unendorsable(quote) for quote in quotes):
            repos[repo] = entry
    return {**before, **({"repos": repos} if repos or "repos" in before else {})}


def endorse(rules, note, root=None):
    """Record that the owner's standing endorsement covers this repository's current AI-policy quotes."""
    from factory.core.repos import canonical

    root = pathlib.Path(root or ROOT)
    data = endorsements(root)
    if not data.get("owner", {}).get("quote"):
        raise ValueError(f"{ENDORSEMENTS} has no owner endorsement to apply")
    note = " ".join((note or "").split())
    if len(note) < 20:
        raise ValueError("give the reason as a sentence: which rules ask a person to take responsibility for or review AI work")
    hard = hard_blockers(rules)
    if hard:
        raise ValueError("the owner's endorsement does not cover human-written prose or a ban on AI attribution: " + "; ".join(hard))
    quotes = ai_rules(rules)
    if not quotes:
        raise ValueError(f"{rules.get('repo')} has no AI-policy rule to endorse")
    beyond = [part for quote in quotes for part in unendorsable(quote)]
    if beyond:
        raise ValueError("these rules do more than ask a person to take responsibility for or review AI work, "
                         "so the owner's endorsement does not cover them: " + "; ".join(beyond))
    key = canonical(rules["repo"]).lower()
    data.setdefault("repos", {})[key] = {"quotes": quotes, "note": note, "at": iso(), "policy_at": rules.get("at")}
    write_json(root / ENDORSEMENTS, data)
    return data["repos"][key]


def cached(read):
    """A lookup that reads each GitHub path at most once, so one policy run and community.resolve share their reads."""
    seen = {}

    def lookup(*args):
        if args not in seen:
            try:
                seen[args] = (True, read(*args))
            except CommandError as error:
                seen[args] = (False, error)
        ok, value = seen[args]
        if not ok:
            raise value
        return value
    return lookup


# The contents API returns at most this many entries per directory; a full listing may be missing files.
LISTING_LIMIT = 1000


def present(repo, lookup):
    """The files and directories of the root, .github and docs, from at most three listings instead of one probe per
    name in FILES (the 2026-11-22 audit counted about 30 core requests per policy run). None when a listing is missing
    or may be truncated (GitHub lists at most LISTING_LIMIT entries), so the caller probes every name as before."""
    def entries(folder):
        try:
            data = lookup("api", f"repos/{repo}/contents/{folder}")
        except CommandError as error:
            if not re.search(r"\b404\b", str(error)):
                raise
            return None
        return data if isinstance(data, list) else None

    root = entries("")
    if root is None or len(root) >= LISTING_LIMIT:
        return None
    files, dirs = set(), set()

    def add(listing):
        for entry in listing or []:
            if isinstance(entry, dict) and entry.get("path"):
                (dirs if entry.get("type") == "dir" else files).add(entry["path"])

    add(root)
    for folder in (".github", "docs"):
        if folder in dirs:
            listing = entries(folder)
            if listing is not None and len(listing) >= LISTING_LIMIT:
                return None
            add(listing)
    return {"files": files, "dirs": dirs}


def fetch(repo, path, lookup=None):
    try:
        data = (lookup or gh_json)("api", f"repos/{repo}/contents/{path}")
    except CommandError as error:
        if re.search(r"\b404\b", str(error)):
            return None
        raise
    if not isinstance(data, dict) or data.get("encoding") != "base64":
        return None
    return base64.b64decode(data["content"]).decode("utf-8", "replace")


def required_repro(text):
    """Labels of issue-form fields that ask for a reproduction and cannot be left empty."""
    labels = []
    for block in re.split(r"(?m)^\s*-\s*type:", text)[1:]:
        names = re.findall(r"(?m)^\s*(?:label|id):\s*(.+)$", block)
        if any(REPRO_FIELD.search(n) for n in names) and re.search(r"(?m)^\s*required:\s*true\b", block):
            labels.append(names[-1].strip().strip("'\""))
    return labels


DOCS_ONLY_CASE = re.compile(r"^\s*((?:['\"]?[\w.*/-]+['\"]?\|)*['\"]?[\w.*/-]*(?:docs|\.md)[\w.*/-]*['\"]?(?:\|['\"]?[\w.*/-]+['\"]?)*)\)\s*;;", re.M)


def assignment_author_exemption(text):
    """Recognize the shell guard's issue-author condition, not comments about exemptions."""
    if not re.search(r"(?m)^\s*ISSUE_AUTHOR=\$\([^\n]*jq\s+-r\s+['\"]\.user\.login['\"]\)", text):
        return None
    clause = re.search(
        r'(?m)^(?P<indent>[ \t]*)if \[ "\$PR_AUTHOR" != "\$ISSUE_AUTHOR" \]'
        r'(?:\s*&&\s*\[\[ "\$PR_AUTHOR" != \*"\[bot\]" \]\])?; then\n'
        r'(?P<body>.*?)^(?P=indent)fi\b', text, re.S,
    )
    assignments = list(re.finditer(r"\.assignees\b", text))
    if clause and assignments and all(clause.start("body") <= m.start() < clause.end("body") for m in assignments):
        if re.search(r'gh\s+pr\s+close\b', clause["body"]):
            return text.count("\n", 0, clause.start()) + 1, clause[0].splitlines()[0].strip()
    return None


def closes_automated_accounts(text):
    """(line number, line) where a workflow closes the pull requests of accounts it takes for automated, or None."""
    lines = [(n, re.sub(r"(?:^|\s)#.*", "", line)) for n, line in enumerate(text.splitlines(), 1)]
    scans = any(ACCOUNT_SCAN.search(line) for _, line in lines)
    return next(((n, line.strip()) for n, line in lines
                 if SAYS_AUTOMATED.search(line) or (scans and SCAN_CLOSES.search(line))), None)


def run(repo):
    found, flags = {}, {k: [] for k in RULES}
    lookup = cached(gh_json)
    tree = present(repo, lookup)

    def has_dir(path):
        return tree is None or path in tree["dirs"]

    templates = []
    if has_dir(".github/PULL_REQUEST_TEMPLATE"):
        try:
            listing = lookup("api", f"repos/{repo}/contents/.github/PULL_REQUEST_TEMPLATE") or []
            templates = [f".github/PULL_REQUEST_TEMPLATE/{f['name']}" for f in listing if f.get("type") == "file"]
        except CommandError:
            pass
    names = FILES if tree is None else [path for path in FILES if path in tree["files"]]
    texts = {path: text for path in names + templates if (text := fetch(repo, path, lookup)) is not None}
    texts.update(community.resolve(repo, lookup))
    automation, formats = automation_rules(texts)
    flags.update(automation)
    for path, text in texts.items():
        if "/ISSUE_TEMPLATE/" in path and path.endswith((".yml", ".yaml")):
            for label in required_repro(text):
                flags.setdefault("repro_required", []).append(f"{path}: required field '{label}'")
        found[path] = len(text.splitlines())
        for n, line in enumerate(text.splitlines(), 1):
            for key, rx in RULES.items():
                if rx.search(line):
                    if key == "ai_disclosure" and NO_AI_ATTRIBUTION.search(line):
                        key = "no_ai_attribution"
                    flags.setdefault(key, []).append(f"{path}:{n}: {line.strip()[:200]}")
    workflows = []
    if has_dir(".github/workflows"):
        try:
            workflows = [w["path"] for w in lookup("api", f"repos/{repo}/contents/.github/workflows") or []
                         if w.get("type") == "file" and w["name"].endswith((".yml", ".yaml"))]
        except CommandError:
            pass
    assignment_without_exemption = False
    for path in workflows:
        text = fetch(repo, path, lookup)
        if text is None:
            continue
        if closing := closes_automated_accounts(text):
            flags.setdefault("ai_ban", []).append(f"{path}:{closing[0]}: {closing[1][:200]}")
        rules = dict(WORKFLOW_RULES)
        if WORKFLOW_RULES["linked_issue_enforced"].search(text):
            rules.update(ISSUE_REQUIREMENTS)
            docs = DOCS_ONLY_CASE.search(text)
            if docs and re.search(r"docs[_-]only", text, re.I):
                globs = [g.strip("'\"") for g in docs.group(1).split("|")]
                flags.setdefault("linked_issue_docs_exempt", []).append(f"{path}: docs-only globs={','.join(globs)}")
            if ISSUE_REQUIREMENTS["linked_issue_assignment"].search(text):
                exemption = assignment_author_exemption(text)
                if exemption:
                    n, clause = exemption
                    flags.setdefault("linked_issue_assignment_author_exempt", []).append(f"{path}:{n}: {clause}")
                else:
                    assignment_without_exemption = True
        for n, line in enumerate(text.splitlines(), 1):
            for key, rx in rules.items():
                if rx.search(line):
                    flags.setdefault(key, []).append(f"{path}:{n}: {line.strip()[:200]}")
    if assignment_without_exemption:
        flags.pop("linked_issue_assignment_author_exempt", None)
    forms = []
    if has_dir(".github/ISSUE_TEMPLATE"):
        try:
            forms = [f["path"] for f in lookup("api", f"repos/{repo}/contents/.github/ISSUE_TEMPLATE") or []
                     if f.get("type") == "file" and f["name"].endswith((".yml", ".yaml")) and f["name"] != "config.yml"]
        except CommandError:
            pass
    for path in forms:
        if path in texts:
            continue
        text = fetch(repo, path, lookup)
        for label in required_repro(text or ""):
            flags.setdefault("repro_required", []).append(f"{path}: required field '{label}'")
    meta = lookup("api", f"repos/{repo}")
    return {
        "repo": repo, "version": VERSION, "at": iso(), "files": found, "default_branch": meta["default_branch"],
        "stars": meta["stargazers_count"], "archived": meta["archived"], "license": (meta.get("license") or {}).get("spdx_id"),
        "flags": {k: list(dict.fromkeys(v)) for k, v in flags.items() if v},
        "disclosure_formats": formats,
    }


def current(repo, max_age_hours=None):
    """The repository's policy scan from its record when it is younger than max_age_hours (default
    policy_record_max_age_hours) and made by this scanner version; otherwise a new scan, saved to the record."""
    hours = CONFIG["limits"].get("policy_record_max_age_hours", 168) if max_age_hours is None else max_age_hours
    saved = records.load(repo, "policy")
    if records.fresh(saved, dt.timedelta(hours=hours), version=VERSION):
        return saved
    return refresh(repo)


def refresh(repo):
    """A new policy scan, saved to the repository record so later qualification and scouting reuse it."""
    return records.save(repo, "policy", run(repo), version=VERSION)


def for_item(saved, repo):
    """The scan release should use and whether it differs from the item's saved one. The newest reading younger than
    qualify_max_age_hours from this scanner wins, whether the item's or the repository record's, so a newer upstream
    rule found by another worker is never hidden; with neither, the policy is read again. A scan without a time is
    treated as stale."""
    window = dt.timedelta(hours=CONFIG["limits"]["qualify_max_age_hours"])
    usable = [scan for scan in (saved, records.load(repo, "policy"))
              if records.fresh(scan, window, version=VERSION)]
    if not usable:
        return refresh(repo), True
    best = max(usable, key=lambda scan: parse_iso(scan["at"]))
    return best, best is not saved

"""What must become of a reviewer's finding before a change may go out.

Of the 30 serious problems in the 44 pull requests of 26 and 27 December 2026 at least 15 stood in our own records before
publication, as "nit" or "pre-existing" under the verdict "ship", and nobody had to act. So the reviewer says what a
program can check (what got worse for ordinary use, where an expected value comes from, which published sentence is
false), and the coordinator records an outcome for every finding and for every line that says something was not run.
"""
import re

from factory.core import receipts, review, slop, verdicts, words
from factory.util import ROOT, CommandError, git, now, read_json, run

PROTOCOL = 2  # written by `review stamp`; an archived round without it is older than these rules
# How a finding relates to the change: made by it; the same cause left in place; another cause a reader would take for the
# same problem; something else.
RELATIONS = ("ours", "same-cause", "same-symptom", "other")
SEVERITIES = ("blocking", "should-fix", "nit", "pre-existing", "style")
OUTCOMES = ("fixed", "told", "filed", "rejected", "declined")
EXPECTED_FROM = ("documentation", "sibling", "reporter", "maintainer", "standard")
ORDINARY_USES = 3

# ImageMagick #9265: "readback G=128 instead of base 0" made a regression of correct values, and two rounds demanded zeros.
OWN_OUTPUT = re.compile(
    r"\b(?:the (?:program|code)|base|head|main|(?:old|new|previous|current) (?:binary|program|version|code|output|build))\b[^.;]{0,30}"
    r"\b(?:prints?|printed|returns?|returned|gives?|gave|reads?|writes?|wrote|shows?|showed|outputs?)\b"
    r"|\b(?:base|head|main)(?:'s)? (?:value|output|result|\d)|\b(?:printed|returned|gave|wrote|showed)\b[^.;]{0,20}\bbefore\b", re.I)
NOT_RUN = re.compile(
    r"\b(?:not|never|couldn't|cannot|can't|wasn't|weren't|didn't)\b(?: (?:be|been|yet|re-?|actually|live|here|locally|by hand)){0,2} "
    r"(?:re-?run|run|reproduced|tested|verified|exercised|tried)\b|\bno (?:live|real|manual) (?:run|test)\b|\bun(?:tested|verified)\b", re.I)
NOTHING = re.compile(r"\W*(?:none|nothing|n/a)?\W*", re.I)
# What a repository's own rules may ask for beside its CI: how its texts say so, and how a line of ours names it.
EVIDENCE = {
    "live run": (re.compile(r"\blive[- ]run\b|\brun (?:it|the app|your change) live\b", re.I), re.compile(r"\blive\b", re.I)),
    "visual evidence": (re.compile(r"\bscreenshots?\b|\bscreen recordings?\b|\bvisual evidence\b", re.I),
                        re.compile(r"\bscreenshots?\b|\brecordings?\b|\bvisual evidence\b", re.I)),
}
KNOWN_PROBLEMS = r"known (?:problems|issues|limitations)"
WOULD_FAIL = re.compile(r"\bfail|\bbreaks?\b|\bnot pass\b|\bwon't pass\b|\bwould be red\b|\bshould pass\b", re.I)
LEAST_WORDS = 4


def plain(text):
    """Text as a reader sees it, for comparing sentences: no markup, comment signs or line breaks."""
    text = re.sub(r"^[ \t]*(?://+|#+|\*+|/\*+|--|>)[ \t]?", "", str(text or ""), flags=re.M)
    return re.sub(r"\s+", " ", re.sub(r"[`*_\"“”]", "", text)).strip().rstrip(".").lower()


def claimed(text):
    """Public text without the boxes of a checklist that are not ticked: such a line claims nothing (DeepTutor #4018, 2026-12-27)."""
    return re.sub(r"^[ \t]*[-*+] \[ \].*$", "", text or "", flags=re.M)


def says(value):
    return len(plain(value).split()) >= LEAST_WORDS


def changed_paths(item, head):
    return [path for path in git(item.clone, "diff", "--name-only", f"{item.merge_base()}..{head}").splitlines() if path]


def runs_nothing_new(item, head):
    """Whether the change touches only documentation and tests, so no use of the program can get worse."""
    from factory.core import redgreen

    try:
        paths = changed_paths(item, head)
    except (OSError, CommandError, KeyError):
        return False
    return bool(paths) and all(slop.TEST_PATH.search(path) or slop.SNAPSHOT_PATH.search(path) or redgreen.documentation(path)
                               for path in paths)


# What the reviewer records

def source_of(item, value, head):
    """Whether a source can be opened: a URL, a file of the item, or a file of the repository at the reviewed commit."""
    if review._source(item, value):
        return True
    path = re.sub(r":[\d,-]+$", "", str(value or "").strip())
    if not path or path.startswith(("/", "~", "-")) or "://" in path or ".." in path.split("/"):
        return False
    try:
        return run(["git", "-C", str(item.clone), "cat-file", "-e", f"{head}:{path}"], check=False).returncode == 0
    except (OSError, CommandError):
        return False


def expected_value(item, value, head, name, problems):
    """An expected value comes from somebody who knows, never from what the program itself printed."""
    value = review._object(value)
    if value.get("from") not in EXPECTED_FROM:
        problems.append(f"Add {name}.from as {', '.join(EXPECTED_FROM)}: who says what is right. What the program printed "
                        "before or prints now is no source.")
    written = value.get("source")
    compared = value.get("from") == "sibling" and receipts.valid(receipts.get(item, written) if review._text(written) else None)
    if not compared and not source_of(item, written, head):
        problems.append(f"Add {name}.source as a URL, a file of the repository or the item (for a sibling also a receipt of its run).")
    if not review._text(value.get("says")):
        problems.append(f"Add {name}.says: the value or the words found there.")
    elif OWN_OUTPUT.search(value["says"]):
        problems.append(f"{name}.says takes the program's own output as the truth; name the value its source gives.")


def same_command(one, other):
    def normal(receipt):
        return [str(arg).replace(str(receipt.get("cwd")), ".") for arg in receipt.get("argv") or []]
    return normal(one) == normal(other)


def ordinary_uses(item, data, problems):
    """Three things people do near the changed code, run on both revisions. The probe of fluentd #5834 printed an
    unreadable dump for valid EUC-JP lines and passed, because it only asked whether the result is valid JSON."""
    rows = review._list(data, "ordinary_uses", "review", problems)
    try:
        base = item.merge_base()
    except (OSError, CommandError, KeyError) as error:
        problems.append(f"Restore the item's clone so review.ordinary_uses can be compared with its base: {error}")
        return
    if len({plain(review._object(row).get("use")) for row in rows} - {""}) < ORDINARY_USES:
        problems.append(f"Add at least {ORDINARY_USES} different review.ordinary_uses near the changed code that work on the base.")
    cited = [row.get(key) for row in map(review._object, rows) for key in ("base", "head") if review._text(row.get(key))]
    if len(set(cited)) < len(cited):
        problems.append("Each of review.ordinary_uses needs a pair of receipts of its own; one receipt is named twice.")
    for index, row in enumerate(rows, 1):
        row, name = review._object(row), f"review.ordinary_uses[{index}]"
        review._required(row, ("use",), name, problems)
        before = review._receipt(item, row.get("base"), base, f"{name}.base", problems)
        after = review._receipt(item, row.get("head"), data.get("head"), f"{name}.head", problems)
        if type(row.get("differs")) is not bool:
            problems.append(f"Add {name}.differs as true or false.")
        if before is None or after is None:
            continue
        if before.get("exit") != 0:
            problems.append(f"{name} does not work on the base (exit {before.get('exit')}); choose a use that does.")
        if not same_command(before, after):
            problems.append(f"Run {name} with the same command on both revisions; use paths relative to the checkout.")
        same_exit = before.get("exit") == after.get("exit")
        if not same_exit and row.get("differs") is False:
            problems.append(f"{name}.differs is false, but the exit codes are {before.get('exit')} and {after.get('exit')}.")
        same = same_exit and before.get("log_sha256") == after.get("log_sha256")
        if (row.get("differs") is True or not same) and not review._text(row.get("change")):
            problems.append(f"The outputs of {name} are not the same: write in change what differs, input by input.")
        if not same and row.get("differs") is False and not says(row.get("harmless")):
            problems.append(f"The outputs of {name} are not the same, but differs is false: say in harmless why this is no change of behaviour.")
        if row.get("differs") is True and data.get("verdict") == "ship":
            asked = review._object(row.get("asked_by"))
            if "://" not in str(asked.get("source")) or not review._source(item, asked.get("source")) or not review._text(asked.get("quote")):
                problems.append(f"{name}: a difference nobody asked for blocks. Add asked_by {{source, quote}} with the link and the words "
                                "of the issue or a maintainer, or choose fix-needed.")


def required_evidence(item):
    """Which of EVIDENCE the repository's own texts mention, each with the line that does."""
    found = {}
    places = [item.clone / name for name in ("CONTRIBUTING.md", ".github/CONTRIBUTING.md", "docs/CONTRIBUTING.md", "AGENTS.md")]
    places += sorted((item.clone / ".github").glob("*pull_request_template*")) + sorted((item.clone / ".github").glob("*PULL_REQUEST_TEMPLATE*"))
    for path in places:
        files = sorted(path.glob("*.md")) if path.is_dir() else [path] if path.is_file() else []
        for file in files:
            for line in file.read_text(errors="replace").splitlines():
                for name, (rule, _) in EVIDENCE.items():
                    if rule.search(line):
                        found.setdefault(name, f"{file.relative_to(item.clone)}: {line.strip()[:160]}")
    return found


def lines_of(item, *names):
    """The written lines of the item's Markdown files, without code blocks and comments."""
    for name in names:
        text = verdicts.markdown_text(item.file(name)) or ""
        text = re.sub(r"^[ \t]*(```+|~~~+)[^\n]*\n.*?^[ \t]*\1[^\n]*$|<!--.*?-->", "", text, flags=re.S | re.M)
        yield from (line.strip() for line in text.splitlines() if line.strip())


def repository_checks(item, data, problems):
    """openchamber #9667 went out eight minutes before the two-hour limit without the live run that its repository
    requires; the review had graded that a nit."""
    rows = [review._object(row) for row in review._list(data, "repository_checks", "review", problems)]
    for name, rule in required_evidence(item).items():
        if not any(row.get("check") == name for row in rows):
            problems.append(f"Add review.repository_checks for \"{name}\": {{check, rule, applies, why, proof}}; the repository says ({rule}).")
    for index, row in enumerate(rows, 1):
        name = f"review.repository_checks[{index}]"
        review._required(row, ("check", "rule", "why"), name, problems)
        if type(row.get("applies")) is not bool:
            problems.append(f"Add {name}.applies as true or false.")
        proof = row.get("proof")
        proven = review._text(proof) and (receipts.valid(receipts.get(item, proof)) or review._source(item, proof))
        if row.get("applies") is True and not proven and data.get("verdict") == "ship":
            problems.append(f"{name}: the repository requires \"{row.get('check')}\" and it was not done. Do it and add its receipt or file "
                            "as proof, or choose fix-needed; a time limit is no reason.")
        named = EVIDENCE.get(row.get("check"))
        if row.get("applies") is False and named:
            missing = next((line for line in lines_of(item, "pr.md", "validation.md") if NOT_RUN.search(line) and named[1].search(line)), None)
            if missing:
                problems.append(f"{name}.applies is false, but our own text says it is missing: \"{missing[:120]}\".")


def reviewer_part(item, data, problems):
    """What a review must record beside its obligations and findings."""
    head = data.get("head") or ""
    for row in data.get("obligations") if isinstance(data.get("obligations"), list) else []:
        row = review._object(row)
        if row.get("applies") is True:
            expected_value(item, row.get("expected"), head, f"review.obligations.{row.get('class')}.expected", problems)
    if not runs_nothing_new(item, head):
        if not item.meta.get("no_test_reason"):
            expected_value(item, data.get("regression_expected"), head, "review.regression_expected", problems)
        ordinary_uses(item, data, problems)
    repository_checks(item, data, problems)


def findings_part(data, problems):
    """What a program needs to know of each finding."""
    for index, finding in enumerate(data.get("findings") if isinstance(data.get("findings"), list) else [], 1):
        finding, name = review._object(finding), f"review.findings[{index}]"
        if not isinstance(finding.get("false_sentence"), str):
            problems.append(f"Add {name}.false_sentence: the published sentence it proves false, word for word, or \"\".")
        if finding.get("severity") != "style" and finding.get("relation") not in RELATIONS:
            problems.append(f"Add {name}.relation as {', '.join(RELATIONS)}.")


# What the coordinator records

def rounds(item, data):
    """(prefix, review) for every review whose findings are owed an outcome: the current one and the archived rounds, so
    that archiving a review does not lose what it found."""
    yield "", data
    for path in sorted(item.dir.glob("review-round*.json"), key=lambda path: int(re.sub(r"\D", "", path.stem) or 0)):
        try:
            old = read_json(path)
        except (OSError, ValueError):
            continue
        if isinstance(old, dict) and old.get("protocol") == PROTOCOL:
            yield f"round{re.sub(r'[^0-9]', '', path.stem)}:", old


def all_findings(item, data):
    """{id: (finding, reviewed head)}; an id is the number in review.json, or round<N>:<number>."""
    return {f"{prefix}{index}": (review._object(finding), record.get("head"))
            for prefix, record in rounds(item, data)
            for index, finding in enumerate(record.get("findings") or [], 1)}


def open_findings(item, data):
    """Those that are owed an outcome; nobody can change a text that is posted (2027-01-02)."""
    return {name: row for name, row in all_findings(item, data).items() if not words.on_posted_reply(item, row[0])}


def destinations(follow):
    """(file, id of the inline thread or None) of each reply that follow.json names, in its order: where it is posted and what its review
    is bound to. The queue read `destination` and the review only `reply_to`, so a reviewed answer could move elsewhere (2026-12-27)."""
    listed = follow.get("replies")
    rows = [{"destination": "inline", **review._object(row)} for row in listed] if isinstance(listed, list) else [{**follow, "file": follow.get("reply_file")}]
    return [(row.get("file") or "", row.get("reply_to") if row.get("destination") == "inline" else None) for row in rows]


def replies(item):
    """(file, destination in words) of each reply that has a file."""
    found = destinations(review._object(read_json(item.file("follow.json"), {})))
    return [(name, str(thread or "conversation")) for name, thread in found if review._text(name)]


def reply_text(item, places=False):
    """The texts of the drafted replies, which are read in public like the PR body; with places, each below its destination."""
    paths = [(item.dir / name, f"To {place}:\n" if places else "") for name, place in replies(item)]
    return "\n".join(place + path.read_text() for path, place in paths if path.resolve().is_relative_to(item.dir) and path.is_file())


def published(item, head):
    """Everything of ours that will go out: the PR text, the drafted replies and the lines the diff adds."""
    added = "\n".join(line[1:] for line in git(item.clone, "diff", f"{item.merge_base()}..{head}", check=False).splitlines()
                      if line.startswith("+") and not line.startswith("+++"))
    return plain(claimed(words.open_text(item)) + "\n" + added)


def told(item, sentence, *records):
    """Whether the sentence stands, for everybody to see, in the description, in a reply or in one of these records of the item."""
    return says(sentence) and any(plain(sentence) in plain(re.sub(r"<!--.*?(?:-->|\Z)", "", text, flags=re.S)) for text in (
        reply_text(item), *(verdicts.markdown_text(item.file(name)) or "" for name in ("pr.md", *records))))


def repaired_after(item, commit, reviewed, head):
    """Whether this commit came after the reviewed one, on the way to head. Without the checkout nobody can say: a finished review
    was offered again for that, and woke a session each time (2026-12-28). `ship` restores the checkout and asks again."""
    from factory.core import clones

    if clones.released(item) is not None:
        return True
    return (review.ancestor(item, commit, head) and review.ancestor(item, reviewed, commit)
            and not review.ancestor(item, commit, reviewed))


def fixed(item, row, finding, reviewed, head):
    """What shows that a finding is repaired, or "" and the reason."""
    if finding.get("false_sentence"):
        if plain(finding["false_sentence"]) in published(item, head):
            return f"the false sentence still stands in public text: \"{finding['false_sentence'][:100]}\""
        return ""
    if finding.get("settled_by_text_review") is True:
        return ""
    commit = row.get("commit")
    if commit:
        if re.fullmatch(r"[0-9a-f]{7,40}", str(commit)) and reviewed and repaired_after(item, commit, reviewed, head):
            return ""
        return f"commit {commit} is not a commit of this branch after the reviewed head {str(reviewed)[:12]}"
    found = []
    receipt = review._receipt(item, row.get("receipt"), head, "a fixed finding", found)
    if receipt is None:
        return "add the commit made after the reviewed head, or a new receipt at this head that shows it"
    return "" if row["receipt"] != finding.get("receipt") else "its receipt is the one that shows the problem"


def filed(item, row, archived):
    """Whether other work holds the finding: an item, or a lead that `review stamp` saved for the scouts."""
    if review._text(row.get("item")):
        path = (ROOT / row["item"]).resolve()
        return path != item.dir and (path / "item.json").is_file()
    lead = review._object(row.get("lead"))
    return all(review._text(lead.get(key)) for key in ("title", "defect", "where")) and (archived or review._text(lead.get("saved_at")))


def outcome_problem(item, row, finding, reviewed, head, archived=False):
    """Why this outcome does not close the finding, or ""."""
    outcome = row.get("outcome")
    if outcome not in OUTCOMES:
        return "choose " + ", ".join(OUTCOMES)
    if finding.get("false_sentence") and outcome != "fixed":
        return "a public sentence that is false can only be fixed"
    if outcome == "fixed":
        return fixed(item, row, finding, reviewed, head)
    if outcome == "declined":
        if finding.get("severity") != "style":
            return "only a finding of severity style may be declined"
        return "" if says(row.get("why")) else "add why"
    if outcome == "rejected":
        shown = receipts.get(item, row.get("receipt")) if review._text(row.get("receipt")) else None
        shown = receipts.valid(shown) and review._bound(item, head, shown.get("cwd_head")) and row.get("receipt") != finding.get("receipt")
        if not shown and not source_of(item, row.get("source"), head):
            return "add a new receipt at this head or a source that shows the reviewer is wrong"
        return "" if says(row.get("why")) else "add why"
    if outcome == "filed":
        if finding.get("relation") not in ("same-symptom", "other"):
            return "it belongs to this change or has the same cause: fix it or tell the reader"
        if not filed(item, row, archived):
            return "add item, or lead {title, defect, where}, which review stamp saves"
        if finding.get("relation") == "other":
            return ""
    if not told(item, row.get("sentence"), *(() if finding.get("severity") in words.SERIOUS else ("validation.md",))):
        return ("add sentence, word for word: a limit that the maintainer has to know replaces another sentence of pr.md or stands in a reply, "
                "a small one stands in validation.md")
    return ""


def outcomes(item, data, record, problems):
    """Every finding has one outcome that holds."""
    head = data.get("head") or ""
    known, owed = all_findings(item, record), open_findings(item, record)
    rows = {}
    for row in review._list(data, "outcomes", "coordinator-review", problems):
        row = review._object(row)
        name = str(row.get("finding"))
        if name not in known or name in rows:
            problems.append(f"coordinator-review.outcomes names finding {name}, which is unknown or already answered.")
        rows.setdefault(name, row)
    for name, (finding, reviewed) in owed.items():
        why = "it has none" if name not in rows else outcome_problem(item, rows[name], finding, reviewed, head, archived=":" in name)
        if why:
            problems.append(f"Outcome of finding {name} ({str(finding.get('summary'))[:80]}): {why}.")
    return {name for name, row in rows.items() if name in owed and row.get("outcome") != "fixed"
            and owed[name][0].get("severity") != "style" and owed[name][0].get("relation") != "other"}


def not_run(item, data, problems):
    """Every line of validation.md that says something was not run, or stands under a heading that says so, has a reason or ends in
    the PR text (openchamber #9655)."""
    rows = [review._object(row) for row in review._list(data, "not_run", "coordinator-review", problems)]
    under_heading = False
    for line in lines_of(item, "validation.md"):
        if line.startswith("#"):
            under_heading = bool(NOT_RUN.search(line))
            continue
        said = plain(line)
        if not (NOT_RUN.search(line) or under_heading) or NOTHING.fullmatch(said):
            continue
        least = min(15, len(said))
        row = next((row for row in rows if len(plain(row.get("line"))) >= least and plain(row["line"]) in said), None)
        if row is None:
            problems.append(f"Add coordinator-review.not_run for the line of validation.md \"{line[:140]}\": {{line, outcome: told|no-reader, sentence|why}}.")
        elif row.get("outcome") == "told":
            if not told(item, row.get("sentence")):
                problems.append(f"The sentence told for \"{line[:80]}\" does not stand in pr.md or in a reply.")
        elif row.get("outcome") != "no-reader" or not says(row.get("why")):
            problems.append(f"Say for \"{line[:80]}\" why no reader needs it (outcome no-reader, why); only when the maintainer has to know it, "
                            "let it replace a sentence of pr.md (outcome told, sentence).")


def no_known_problems(item, data, problems):
    """openchamber #9655 said "Known problems: None" while our own validation.md named the turn nobody had tried."""
    known = slop.labelled(verdicts.markdown_text(item.file("pr.md")) or "", KNOWN_PROBLEMS) or ""
    rows = [review._object(row) for key in ("outcomes", "not_run") for row in data.get(key) or [] if isinstance(data.get(key), list)]
    if re.match(r"\W*(?:none|no|n/?a)\b[^\n]{0,12}$", known, re.I) and any(row.get("outcome") in ("told", "filed") for row in rows):
        problems.append("pr.md says there are no known problems, but one is told or filed; name it there.")


def aim(data, record, unfixed, problems):
    """The counterexample attacks what is still open. For KnifeLemon/Filee #2598 the coordinator thought of an 80 ms gap and
    dropped it: "it will fail ... Better choose inputs that should pass"."""
    target = str(review._object(data.get("counterexample")).get("attacks") or "")
    classes = {row.get("class") for row in record.get("obligations") or [] if isinstance(row, dict)}
    if unfixed:
        allowed = {f"finding:{name}" for name in unfixed}
        if target not in allowed:
            problems.append(f"Add coordinator-review.counterexample.attacks as one of {', '.join(sorted(allowed))}: these findings are open.")
    elif not (target.startswith("obligation:") and target.partition(":")[2] in classes
              or re.fullmatch(r"use:[1-9]\d*", target) and int(target[4:]) <= len(record.get("ordinary_uses") or [])):
        problems.append("Add coordinator-review.counterexample.attacks as obligation:<class> or use:<number>, the weakest answer of the review.")
    for row in review._list(data, "probes_not_run", "coordinator-review", problems):
        row = review._object(row)
        review._required(row, ("what", "why"), "coordinator-review.probes_not_run", problems)
        if WOULD_FAIL.search(str(row.get("why"))):
            problems.append(f"The probe \"{str(row.get('what'))[:80]}\" was left out because it would fail: that is a finding. Run it, then choose fix-needed.")


def coordinator_part(item, data, record, problems):
    """What a coordinator review with the verdict ship must record beside its reruns; an adopted review is older than this."""
    from factory.core import closing, reviewrun

    if reviewrun.adopted(item):
        return
    aim(data, closing.closed(item, record), outcomes(item, data, record, problems), problems)
    not_run(item, data, problems)
    no_known_problems(item, data, problems)


def save_leads(item, data):
    """Hand the leads among the outcomes to the scouts, each once. A finding marked pre-existing used to create no task: the
    wrong style documentation found with fastfetch #2905 was in no list."""
    from factory.core import nextaction

    for row in data.get("outcomes") if isinstance(data.get("outcomes"), list) else []:
        row = review._object(row)
        lead = row.get("lead")
        if row.get("outcome") == "filed" and isinstance(lead, dict) and not lead.get("saved_at") \
                and all(review._text(lead.get(key)) for key in ("title", "defect", "where")):
            nextaction.add_leads(item.meta["repo"], [{"kind": "small", "origin": {"kind": "code-reading"}, "found_with": item.dir.name, **lead}], now())
            lead["saved_at"] = now().isoformat()

"""The review that ends the rounds: it judges the repairs and searches no further.

mobx #4832 took eight full reviews, fluentd #5834 seven and memos #6909 four. Each round searched the whole change again and
came back with something new, small or already told, and nobody could reject a finding: a proof did not count before another
full round had agreed (2026-12-27). After two full rounds the reviewer model therefore gets what was found, what became of
it and what changed since, and answers four questions. It may refuse; its record is signed and bound like any other.
"""
import hashlib
import json
import re

from factory.core import findings, receipts, review, verdicts, words
from factory.util import CommandError, git, read_json

ROUNDS = 2  # full reviews before the next one closes
DIFF_LIMIT = 20000
JUDGED = ("full", "text", "closing")  # a review adopted from another session is no ground to close on

TASK = """# Closing review

{rounds} of {item} came before this one (repository {repo}, checkout {clone}, head {head}). Do not search the change
again. Judge four things and nothing else:

1. Each finding below is settled: by the code, by a true sentence in pr.md or a reply, or by a reason that holds. Open the
   commit, receipt or source its outcome names; an outcome is a claim, not a proof. A small limit may stand in validation.md
   alone: ask for no further sentence in pr.md. What counts is that the defect is gone or
   told. Another repair than the finding proposed, or one without the further test it asked for, settles it too.
2. Each changed sentence below is true. Run or open what it names. A sentence is false when it misleads a reader who takes
   it as it is meant; a detail it leaves out is at most a nit.
3. Nothing found in any round harms a user who does what worked before, unless the text says so plainly.
4. The change since the reviewed head {reviewed} contains nothing but the repairs. Upstream's own commits in a merge or
   rebase are no change of ours.

If one of the four fails, the verdict is fix-needed, with a finding that says what is missing. Wave nothing through. A limit
that existed before and that the text does not claim to remove is at most a nit. What only publishing can change (the live text
or the live head is older) counts as settled. Rerun the regression test at this head: `bin/factory rerun --item {item} <id>`;
`bin/factory receipts --item {item}` lists the receipts, review-round*.json in the item holds the earlier reviews.
{posted}
{stands}
Write {item}/review.json: {{reviewer, complete, kind:"closing", settled:[{{finding, settled:true|false, how}}], sentences:[{{sentence,
true:true|false, how}}], harm:{{ok, why}}, only_repairs:{{ok, why}}, regression:<receipt id>, findings:[{{severity:blocking|should-fix|nit|style,
where, summary, receipt, relation:ours|same-cause|same-symptom|other, false_sentence}}], verdict:ship|fix-needed}}. settled has each
finding by the name it has below, sentences each changed sentence word for word; false_sentence is the sentence that is false, or "".
Check it with `bin/factory review check --item {item} review`.

## Findings and what became of them
{findings}

## Changed sentences of pr.md and the replies
{sentences}

## Sentences that are gone
{gone}

## The change since {reviewed}
{diff}
"""


# Which review comes next

def judged(item):
    """(review, record) of each review that a recorded session of the reviewer model made, the newest first."""
    from factory.core import reviewrun

    records = {row.get("judgement_sha256"): row for row in reviewrun.records(item, "review") if row.get("kind") in JUDGED and not row.get("adopted")}
    standing = review._object(read_json(item.file("review.json"), {}))
    current, *archived = findings.rounds(item, standing)
    return [(data, records[key]) for _, data in (current, *reversed(archived)) if data and (key := reviewrun.judgement(data)) in records]


def approach(item):
    """The changed approach that item.json names, if it names one."""
    text = item.meta.get("approach")
    return findings.plain(text) if findings.says(text) else ""


def full(item):
    """The records of the full reviews."""
    from factory.core import reviewrun

    return [row for row in reviewrun.records(item, "review") if row.get("kind") == "full"]


def due(item):
    """Whether two full reviews looked at this approach since the last publication. Another approach gets full reviews again
    once until the next publication, not each time a session names one (owner, 2026-12-27)."""
    pushed = item.meta.get("pushed_head")
    seen = [row.get("approach") for row in full(item) if not (pushed and review.ancestor(item, row.get("head"), pushed))]
    return seen.count(approach(item)) >= ROUNDS or len({*seen}) > 1 and approach(item) not in seen


def standing_review(item, reviews):
    """The review in review.json if a recorded session made it; what a session typed there owes and proves nothing."""
    data = review._object(read_json(item.file("review.json"), {}))
    return data if any(data == known for known, _ in reviews) else {}


def outcomes(item):
    return review._object(read_json(item.file("coordinator-review.json"), {})).get("outcomes") or []


def answers_sha256(item):
    """The outcomes that a closing review judges: those of the archived rounds. The findings it makes itself get theirs later."""
    rows = [row for row in map(review._object, outcomes(item)) if ":" in str(row.get("finding"))]
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


def refusal(item):
    """What a closing review still lacks."""
    reviews = judged(item)
    if not reviews or not full(item):
        return ["no recorded full review by the reviewer model stands behind it"]
    problems, last = [], reviews[0][1]
    findings.outcomes(item, {"outcomes": outcomes(item), "head": item.head_sha()}, standing_review(item, reviews), problems)
    unarchived = [row for row in map(review._object, outcomes(item)) if ":" not in str(row.get("finding"))]
    if last["kind"] == "closing" and last["head"] == item.head_sha() and last.get("answers_sha256") == answers_sha256(item) \
            and last["pr_sha256"] == verdicts.pr_text_sha256(item) and not unarchived:
        problems.append("a closing review has judged exactly this commit, text and set of outcomes")
    return problems


def ready(item):
    """Whether every finding of a refused, unchanged commit has an outcome that holds, a rejection with proof among them."""
    try:
        reviews = judged(item)
        return bool(reviews) and reviews[0][0].get("verdict") == "fix-needed" and review._bound(item, item.head_sha(), reviews[0][1]["head"]) \
            and not refusal(item)
    except (OSError, ValueError, CommandError, KeyError):
        return False


def reopened(item):
    """Whether the review that stands closed the rounds on outcomes that somebody has replaced since."""
    data = review._object(read_json(item.file("review.json"), {}))
    return data.get("kind") == "closing" and any(known == data and review._bound(item, item.head_sha(), row["head"])
                                                 and row.get("answers_sha256") != answers_sha256(item) for known, row in judged(item))


def kind(item):
    """The review that comes next. A correction of the text alone stays with the short text review."""
    from factory.core import reviewrun

    return "text" if reviewrun.text_only(item) else "closing" if due(item) or ready(item) or reopened(item) else "full"


def hold(item):
    """Why the next review cannot start, so that no session is sent to start it."""
    from factory.core import reviewrun

    if verdicts.schema(item) < 2 or reviewrun.recorded(item, "review"):
        return []
    if row := words.last(item):
        return [f"{words.LAST_SAID} {why}" for why in words.left(item, row)]
    if kind(item) != "closing":
        return []
    return [f"the next review closes the rounds and needs an outcome for every finding in coordinator-review.json: {why}" for why in refusal(item)]


def archive(item):
    """Move a signed review to its round before another replaces it; the outcomes follow it. A full review of a new head
    used to overwrite the one before, and what that had found was owed no more (2026-12-27)."""
    from factory.core import reviewrun

    decided = reviewrun.judgement(read_json(item.file("review.json"), None))
    if decided and any(row.get("judgement_sha256") == decided for row in reviewrun.records(item, "review")):
        review.record_round(item)


# What the session gets

def sentences(text):
    parts = re.split(r"\n+|(?<=[.!?])\s+", findings.claimed(text))
    return {findings.plain(part): part.strip() for part in parts if re.search(r"\w", part)}


def changed_sentences(item, record):
    """(new or changed, gone) sentences of the public text since the recorded review; what is posted is no longer judged."""
    from factory.core import reviewrun

    before, now = sentences(record.get("text") or ""), sentences(reviewrun.public_text(item))
    public = sentences(findings.reply_text(item)).keys() - sentences(words.open_text(item)).keys()
    return [text for key, text in now.items() if key not in before.keys() | public], [text for key, text in before.items() if key not in now]


def difference(item, reviewed):
    """The diff since the reviewed head in the files that our change touches at either commit."""
    base, head = item.merge_base(), item.head_sha()
    before = git(item.clone, "merge-base", base, reviewed, check=False) or base
    paths = sorted({path for start, end in ((before, reviewed), (base, head)) for path in git(item.clone, "diff", "--name-only", f"{start}..{end}").splitlines() if path})
    said = "" if before == base else f"Upstream's branch was taken in since (base {before[:12]}, now {base[:12]}); its own changes to these files show here too.\n"
    text = git(item.clone, "diff", f"{reviewed}..{head}", "--", *paths) if paths else ""
    if len(text) > DIFF_LIMIT:
        text = git(item.clone, "diff", "--stat", f"{reviewed}..{head}", "--", *paths) + f"\n(too long to print: git -C {item.clone} diff {reviewed}..{head})"
    return said + ("```diff\n" + text + "\n```" if text else "none")


def standing_answers(known):
    """What the closing review before this one answered with yes. The third one of DeepTutor #4018 found harm in what the second had
    judged harmless, though only a comment had changed since (2026-12-27); so the rounds never end."""
    if known.get("kind") != "closing":
        return ""
    rows = [f"- {row['finding']} is settled." for row in known["settled"] if row["settled"]]
    rows += [f"- harm: ok. {known['harm']['why']}"] * known["harm"]["ok"]
    return "\n".join(["\nThe closing review before this one answered these with yes. That stands, unless the change since then touches it; say so in how.",
                      *rows, ""]) if rows else ""


def prompt(item):
    reviews = judged(item)
    record, given = reviews[0][1], {str(row.get("finding")): row for row in map(review._object, outcomes(item))}
    shown = [json.dumps({"finding": name, **{key: value for key, value in finding.items() if value not in ("", None)}, "outcome":
                         {key: value for key, value in given.get(name, {}).items() if key != "finding"}}, ensure_ascii=False)
             for name, (finding, _) in findings.open_findings(item, {}).items()]
    changed, gone = changed_sentences(item, record)

    def listed(rows):
        return "\n".join(f"- {row}" for row in rows) or "none"

    count = len(full(item))
    return TASK.format(rounds=f"{count} full review{'s' * (count != 1)}", item=item.dir, repo=item.meta["repo"], clone=item.clone, head=item.head_sha(),
                       reviewed=record["head"], posted=words.told_posted(item), stands=standing_answers(reviews[0][0]), findings=listed(shown), sentences=listed(changed), gone=listed(gone),
                       diff=difference(item, record["head"]))


# What it must answer

def _answers(rows, key, verdict, owed, name, found):
    """Each owed thing is judged once, yes or no, with the way it was checked. Returns whether all are yes."""
    seen = {}
    for row in map(review._object, rows):
        seen.setdefault(findings.plain(row.get(key)), row)
    for text in owed:
        row = seen.get(findings.plain(text), {})
        if type(row.get(verdict)) is not bool or not review._text(row.get("how")):
            found.append(f"Judge \"{text[:100]}\" in {name}: {{{key}, {verdict}, how}}.")
    return all(row.get(verdict) is True for row in seen.values())


def problems(item, data):
    """What the answer lacks. Once a session's answer is recorded, a later text review may settle what it refused."""
    from factory.core import reviewrun

    found = []
    if not (findings.runs_nothing_new(item, data.get("head") or "") or item.meta.get("no_test_reason")):
        proof = review._receipt(item, data.get("regression"), data.get("head"), "review.regression", found)
        if proof and proof.get("exit") != 0 and data.get("verdict") == "ship":
            found.append("review.regression did not pass at this head; choose fix-needed.")
    if data.get("verdict") == "drop":
        found.append("A closing review says ship or fix-needed.")
    earlier = [row for row in judged(item) if row[0] != data]
    if reviewrun.recorded(item, "review") or not earlier:
        return found
    holds = [_answers(review._list(data, "settled", "review", found), "finding", "settled", findings.open_findings(item, {}), "review.settled", found),
             _answers(review._list(data, "sentences", "review", found), "sentence", "true", changed_sentences(item, earlier[0][1])[0], "review.sentences", found)]
    for name in ("harm", "only_repairs"):
        answer = review._object(data.get(name))
        if type(answer.get("ok")) is not bool or not findings.says(answer.get("why")):
            found.append(f"Add review.{name} as {{ok: true or false, why}}.")
        elif not answer["ok"] and data.get("verdict") == "ship":
            found.append(f"review.{name} does not hold; choose fix-needed and name it as a finding.")
        holds.append(answer.get("ok") is True)
    if data.get("verdict") == "ship" and not all(holds[:2]):
        found.append("A finding is not settled or a sentence is not true; choose fix-needed.")
    serious = [row for row in map(review._object, data.get("findings") or []) if row.get("severity") in ("blocking", "should-fix")]
    if serious and data.get("verdict") == "ship":
        found.append("A finding that must be fixed means fix-needed.")
    if data.get("verdict") == "fix-needed" and not serious:
        found.append("The verdict fix-needed names no finding that must be fixed.")
    return found


def closed(item, data):
    """The full review that a closing one ends: its obligations and ordinary uses are what the counterexample attacks."""
    if data.get("kind") != "closing":
        return data
    return next((known for known, record in judged(item) if known.get("kind") != "closing"), data)

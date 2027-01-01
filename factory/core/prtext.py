"""What a PR text must tell beside the problem and the fix: who already named the defect, and what the change leaves out.

sveltejs/kit #18177 and #18179 and KnifeLemon/Filee #2598 (2026-12-26) had their best argument, a report or a maintainer's
wish, in demand.json and not in the text the maintainer reads. FreshRSS #9994 (2026-12-27) said "self-found" although the
merged #9972 had named the defect.
"""
import re

from factory.core import origins
from factory.util import read_json

THREAD = re.compile(r"https://github[.]com/([\w.-]+/[\w.-]+)/(?:issues|pull|discussions)/(\d+)", re.I)
NAMES_IT = re.compile(r"\b(?:fixe[sd]|left|leaves|names?|named|reports?|reported|documents?|asks?|asked)\b", re.I)
SELF_FOUND = re.compile(r"\bself[- ](?:found|discovered|identified)\b|\bnobody (?:has )?reported\b|\bno (?:user )?reports?\b", re.I)
MET_IN_USE = re.compile(r"\b(?:found|hit|seen|noticed|ran into|came across)(?: (?:this|it))? (?:in|on)\b", re.I)


def _object(value):
    return value if isinstance(value, dict) else {}


def named_by(item):
    """{what a reader can recognise in the text: URL} for everybody who named the defect before us, by demand.json and the
    lead: a report, a maintainer's request, a real occurrence or an earlier fix."""
    demand = _object(read_json(item.file("demand.json"), {}))
    who = _object(demand.get("who_hits_it"))
    sources = [who.get("source")] if who.get("kind") in ("external-report", "maintainer-request") and who.get("self_filed") is not True else []
    sources += [demand.get("real_occurrence"), demand.get("earlier_fix")]
    if not item.meta.get("issue") and origins.asked(item.meta):
        sources.append(origins.read(item.meta)["url"])
    # FreshRSS #9994: only the claim said "Merged PR #9972 fixed the identical defect ... and explicitly left get=A".
    for sentence in re.split(r"(?<=[.;]) ", str(demand.get("claim") or "")):
        if NAMES_IT.search(sentence):
            sources += [f"https://github.com/{item.meta.get('repo')}/pull/{number}" for number in re.findall(r"(?<![\w/&])#(\d+)\b", sentence)]
    found = {}
    for source in sources:
        thread = THREAD.match(str(source or ""))
        if thread:
            found.setdefault(f"{thread[1].lower()}#{thread[2]}", thread[0])
        elif str(source or "").startswith("https://") and "/blob/" not in str(source):
            found.setdefault(str(source), str(source))
    return found


def linked(item, name, body):
    repo, _, number = name.rpartition("#")
    if name.startswith("https://"):
        return name in body
    own = repo == str(item.meta.get("repo")).lower()
    return bool(re.search(rf"github\.com/{re.escape(repo)}/(?:issues|pull|discussions)/{number}\b|{re.escape(repo)}#{number}\b"
                          + (rf"|(?<![\w/&])#{number}\b" if own else ""), body, re.I))


def findings(item, body):
    """Why this body keeps from the maintainer what we know, as a list. `body` is the text without the repository's template."""
    found, named = [], named_by(item)
    missing = [url for name, url in named.items() if not linked(item, name, body)]
    if missing:
        found.append(f"pr.md does not link who named this defect before us: add a line **Context:** with {', '.join(missing)} and what it says")
    prose = re.sub(r"```.*?```|`[^`\n]*`", "", body, flags=re.S)
    said = SELF_FOUND.search(prose)
    if named and said:
        found.append(f"pr.md says \"{said[0]}\", but {', '.join(named.values())} named the defect; say that instead")
    said = MET_IN_USE.search(prose)
    if said and item.meta.get("origin") and origins.read(item.meta)["kind"] == "code-reading":
        found.append(f"pr.md says \"{said[0]}\", but the lead came from reading code; say so or leave it out")
    return found

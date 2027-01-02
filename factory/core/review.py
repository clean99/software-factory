"""Validate evidence-backed reviews, preserve fix rounds and render human-readable copies."""
import hashlib
import json
import math
import os
import pathlib
import re
import shlex
import time
from urllib.parse import parse_qsl, urlencode, urlsplit

from factory.core import receipts, redgreen, timeline, verdicts
from factory.core.checks import check, matches_required
from factory.util import CommandError, Item, ROOT, git, parse_iso, read_json, run, write_json

PARTS = {"demand": "demand.json", "value": "value-review.json",
         "review": "review.json", "coordinator": "coordinator-review.json"}
# An independent reviewer's finding that failed coordinator reruns do not come from the change (2026-12-01).
ADJUDICATION = "rerun-adjudication.json"
INDEPENDENT = "independent-of-change"
VALUE_ANSWERS = ("source_is_real", "input_is_reachable_by_users", "contract_supports_it",
                 "not_by_design", "benefit_exceeds_review_cost")
DEMAND_KINDS = ("external-report", "maintainer-request", "live-capture", "documented-contract")
NAMED_CASES = ("report", "maintainer", "public-use")
# Questions the risk classes no longer ask. Of 58 reviews of 26 and 27 December 2026 streamed-input applied to none, and
# server-accepts to three, without a finding; a review written before then may still answer them.
RETIRED = {"streamed-input", "server-accepts"}


def classes():
    return read_json(ROOT / "lines/oss/risk-classes.json")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _object(value):
    return value if isinstance(value, dict) else {}


def _load(item, name, problems):
    try:
        data = read_json(item.file(name))
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        problems.append(f"Add a valid JSON object in {name}.")
        return None
    return data


def _required(data, keys, name, problems):
    for key in keys:
        if not _text(data.get(key)):
            problems.append(f"Add non-empty {name}.{key}.")


def _source(item, value):
    if not _text(value) or ("://" in value and any(c.isspace() for c in value.strip())):
        return None
    value = value.strip()
    try:
        url = urlsplit(value)
        if url.scheme:
            if url.scheme.lower() not in ("http", "https") or not url.hostname or url.username:
                return None
            path = url.path.rstrip("/")
            ignored = {"ref", "ref_src", "source", "share", "notification_referrer_id", "view",
                       "fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid"}
            query = urlencode(sorted((key, value) for key, value in parse_qsl(url.query, keep_blank_values=True)
                                     if not key.lower().startswith("utm_") and key.lower() not in ignored))
            if url.hostname.lower() == "github.com":
                parts = path.split("/")
                if len(parts) >= 3:
                    parts[1:3] = [part.lower() for part in parts[1:3]]
                if len(parts) >= 5 and parts[3].lower() in ("issues", "pull", "discussions") and parts[4].isdigit():
                    space = "discussions" if parts[3].lower() == "discussions" else "issues"
                    return f"github.com/{parts[1]}/{parts[2]}/{space}/{int(parts[4])}"
                path = "/".join(parts)
            return url._replace(scheme=url.scheme.lower(), netloc=url.netloc.lower(), path=path, query=query, fragment="").geturl()
        path = pathlib.Path(value)
        if path.is_absolute():
            return None
        path = (item.dir / path).resolve()
        path.relative_to(item.dir.resolve())
        return str(path) if path.is_file() else None
    except (OSError, ValueError):
        return None


def validate_demand(item):
    problems = []
    data = _load(item, PARTS["demand"], problems)
    if data is None:
        return problems
    _required(data, ("claim", "workaround"), "demand", problems)
    who = _object(data.get("who_hits_it"))
    kind = who.get("kind")
    if kind not in DEMAND_KINDS:
        problems.append("Add demand.who_hits_it.kind as external-report, maintainer-request, live-capture or documented-contract.")
    source = _source(item, who.get("source"))
    if not source:
        problems.append("Add demand.who_hits_it.source as a URL or an existing item-relative evidence file.")
    _required(who, ("quote",), "demand.who_hits_it", problems)
    if type(who.get("self_filed")) is not bool:
        problems.append("Add demand.who_hits_it.self_filed as true or false.")
    contract = _object(data.get("contract"))
    contract_source = _source(item, contract.get("source"))
    if kind == "documented-contract" or contract.get("says") or contract.get("source"):
        _required(contract, ("says",), "demand.contract", problems)
        if not contract_source:
            problems.append("Add demand.contract.source as a URL or an existing item-relative evidence file.")
    if not isinstance(data.get("contract"), dict):
        problems.append("Add demand.contract with says and source fields, leaving them empty only when no contract is cited.")
    if type(data.get("error_path")) is not bool:
        problems.append("Add demand.error_path as true or false.")
    occurrence = _source(item, data.get("real_occurrence"))
    independent = bool(occurrence) and occurrence not in (source, contract_source)
    reported_occurrence = (bool(occurrence) and occurrence == source and who.get("self_filed") is False
                           and kind in ("external-report", "maintainer-request", "live-capture"))
    if data.get("error_path") is True or data.get("real_occurrence"):
        if not (independent or reported_occurrence):
            problems.append("Add demand.real_occurrence as a user report or live capture; a self-filed or documentation-only source needs a different corroborating resource, not provider documentation (L-066).")
    if who.get("self_filed") is True and not independent:
        problems.append("Add a second, external source in demand.real_occurrence, different from who_hits_it.source and contract.source; a self-filed issue alone is not demand.")
    if data.get("decision") not in verdicts.VALUE_VERDICTS:
        problems.append("Add demand.decision as build, propose or drop.")
    return problems


def _named_case(item, data, demand):
    """Why the build decision names nobody who meets the problem. For fruitcake/laravel-debugbar #2137 every question was
    answered ok from a documented contract and a merged sibling, and nobody is known to call it twice (2026-12-27)."""
    case, name = _object(data.get("named_case")), "value-review.named_case"
    found = []
    if case.get("kind") not in NAMED_CASES:
        found.append(f"Add {name}.kind as {', '.join(NAMED_CASES)}; a documented contract alone or a merged sibling is propose or drop.")
    _required(case, ("quote",), name, found)
    url = _source(item, case.get("url")) if "://" in str(case.get("url")) else None
    if not url:
        return [*found, f"Add {name}.url: the link to the report, the maintainer's words or the public code that meets the problem."]
    who = _object(demand.get("who_hits_it"))
    if url == _source(item, _object(demand.get("contract")).get("source")):
        found.append(f"{name}.url is the contract itself; name somebody who meets the problem, or choose propose or drop.")
    if case.get("kind") == "report" and who.get("self_filed") is True and url == _source(item, who.get("source")):
        found.append(f"{name}.url is our own report; name somebody else's.")
    if case.get("kind") == "public-use" and f"github.com/{item.meta.get('repo')}/".lower() in url.lower() + "/":
        found.append(f"{name}.url is in the repository itself; a public use is code of somebody who uses it.")
    return found


def validate_value(item):
    problems = []
    data = _load(item, PARTS["value"], problems)
    if data is None:
        return problems
    _required(data, ("reviewer",), "value-review", problems)
    sha = verdicts.demand_sha256(item)
    if not sha or data.get("demand_sha256") != sha:
        problems.append("value-review.json is stale or lacks demand_sha256 for the current demand.json; rerun the value review.")
    demand = _load(item, PARTS["demand"], problems)
    reviewer = str(data.get("reviewer") or "").strip().casefold()
    for label, author in (("item.json implementer", item.meta.get("implementer")),
                          ("demand.json author", (demand or {}).get("author"))):
        if _text(author) and reviewer == author.strip().casefold():
            problems.append(f"Add a value reviewer different from the {label}.")
    answers = _object(data.get("answers"))
    for key in VALUE_ANSWERS:
        answer = _object(answers.get(key))
        if type(answer.get("ok")) is not bool:
            problems.append(f"Add value-review.answers.{key}.ok as true or false.")
        _required(answer, ("note",), f"value-review.answers.{key}", problems)
        if answer.get("ok") is False and data.get("verdict") == "build":
            problems.append(f"Add a propose or drop verdict because value-review.answers.{key}.ok is false.")
    if data.get("verdict") not in verdicts.VALUE_VERDICTS:
        problems.append("Add value-review.verdict as build, propose or drop.")
    # What was decided before a PR went out stays decided: its follow-ups do not ask again whether to build it.
    if data.get("verdict") == "build" and not item.meta.get("pr_url"):
        problems.extend(_named_case(item, data, demand or {}))
        from factory.core import parsing

        problems.extend(parsing.plan_problems(item, data))
    return problems


def _bound(item, head, sha):
    if not all(isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{7,40}", value) for value in (head, sha)):
        return False
    if len(head) < len(sha):
        head, sha = sha, head
    try:
        return verdicts.bound(item, head.lower(), sha.lower())
    except (OSError, CommandError):
        return False


def _binding(item, data, name, problems):
    try:
        head = item.head_sha()
    except (OSError, CommandError, KeyError):
        head = ""
    if not _bound(item, head, data.get("head")):
        problems.append(f"Add {name}.head bound to the current item head (or an identical re-commit).")
    _pr_binding(item, data, name, problems)


def _pr_binding(item, data, name, problems):
    try:
        sha = verdicts.pr_text_sha256(item)
    except (OSError, ValueError):
        sha = None
    if not sha or data.get("pr_sha256") != sha:
        problems.append(f"Bind {name}.pr_sha256 to the current PR text with bin/factory review stamp --item DIR {name.removesuffix('-review')} --head SHA after reviewing it.")


def _complete(data, name, problems):
    if type(data.get("complete", True)) is not bool:
        problems.append(f"Add {name}.complete as true or false.")
    if data.get("complete") is False and data.get("verdict") == "ship":
        problems.append(f"Finish the incomplete {name} before choosing ship, or use fix-needed or drop.")


def _receipt(item, receipt_id, head, label, problems, require_clean=False):
    try:
        receipt = receipts.get(item, receipt_id) if _text(receipt_id) else None
    except (OSError, ValueError):
        receipt = None
    if not isinstance(receipt, dict) or not receipts.valid(receipt):
        problems.append(f"Add a valid receipt for {label} using factory run and cite its id.")
        return None
    if head is not None and not _bound(item, head, receipt.get("cwd_head")):
        problems.append(f"Add a receipt for {label} whose cwd_head matches the reviewed head (or an identical re-commit).")
        return None
    if (head is not None or require_clean) and not receipts.clean(receipt):
        problems.append(f"For {label}, commit or revert stray tracked changes and run again to capture a clean, unchanged head.")
        return None
    return receipt


def _list(data, key, name, problems):
    value = data.get(key)
    if not isinstance(value, list):
        problems.append(f"Add {name}.{key} as a list.")
        return []
    return value


def validate_review(item):
    from factory.core import closing, findings, reviewrun

    problems = []
    data = _load(item, PARTS["review"], problems)
    if data is None:
        return problems
    _required(data, ("reviewer",), "review", problems)
    _binding(item, data, "review", problems)
    _complete(data, "review", problems)
    closes = data.get("kind") == "closing"
    if closes:
        problems.extend(closing.problems(item, data))
    else:
        _obligations(item, data, problems)
    for index, finding in enumerate(_list(data, "findings", "review", problems), 1):
        finding = _object(finding)
        label = f"review.findings[{index}]"
        _required(finding, ("where", "summary"), label, problems)
        severity = finding.get("severity")
        if severity not in findings.SEVERITIES:
            problems.append(f"Add {label}.severity as {', '.join(findings.SEVERITIES)}.")
        if severity == "blocking" or finding.get("receipt"):
            _receipt(item, finding.get("receipt"), None, label, problems)
        if data.get("verdict") == "ship":
            if severity == "blocking" and finding.get("settled_by_text_review") is not True:
                problems.append("Add a fix-needed or drop verdict while a blocking finding remains.")
            elif severity == "should-fix" and not _text(finding.get("accepted")) and finding.get("settled_by_text_review") is not True:
                problems.append(f"Add {label}.accepted with a reason, or use fix-needed instead of ship.")
    if data.get("verdict") not in verdicts.VERDICTS:
        problems.append("Add review.verdict as ship, fix-needed or drop.")
    if not reviewrun.adopted(item):
        if not closes:
            findings.reviewer_part(item, data, problems)
        findings.findings_part(data, problems)
    return problems


def _obligations(item, data, problems):
    """One answer for every risk class, with proof where the class applies."""
    expected = {row["id"] for row in classes()}
    seen = set()
    for row in _list(data, "obligations", "review", problems):
        row = _object(row)
        class_id = row.get("class")
        if class_id in RETIRED:
            continue
        if not isinstance(class_id, str) or class_id not in expected:
            problems.append("Add an obligation with a class id from factory review classes.")
            continue
        if class_id in seen:
            problems.append(f"Add exactly one review obligation for {class_id}, merging duplicate entries.")
        seen.add(class_id)
        _required(row, ("why",), f"review.obligations.{class_id}", problems)
        if type(row.get("applies")) is not bool:
            problems.append(f"Add review.obligations.{class_id}.applies as true or false.")
        ids = _list(row, "receipts", f"review.obligations.{class_id}", problems)
        if row.get("applies") is True and not ids:
            problems.append(f"Add at least one receipt for the applying {class_id} obligation.")
        for receipt_id in ids:
            _receipt(item, receipt_id, data.get("head") if row.get("applies") is True else None,
                     class_id, problems, require_clean=True)
    for class_id in sorted(expected - seen):
        problems.append(f"Add a review obligation for {class_id}, with applies, why and receipts.")


def _argv(value):
    return isinstance(value, list) and bool(value) and all(_text(arg) for arg in value)


def _test_receipts(item, problems=None):
    problems = [] if problems is None else problems
    source = "redgreen.json cmd"
    try:
        command, expected_cwd = receipts.redgreen_command(item)
        head = item.head_sha()
    except (OSError, ValueError, CommandError) as error:
        problems.append(str(error))
        return [], source
    declared = item.meta.get("test_cmd")
    declared_cwd = item.meta.get("test_cwd", ".")
    if ((declared is not None and (not _text(declared) or receipts.scrub_home(declared.strip()) != receipts.scrub_home(command.strip())))
            or ((declared is not None or "test_cwd" in item.meta) and (not _text(declared_cwd)
                or receipts.command_cwd(item, declared_cwd) != expected_cwd))):
        problems.append("item.json test_cmd or test_cwd differs from redgreen.json; rerun bin/factory redgreen first, then capture and rerun that command.")
    try:
        available = [row for row in receipts.load(item) if isinstance(row, dict) and receipts.valid(row)]
    except (OSError, ValueError):
        available = []
    matches = [row for row in available if receipts.clean(row) and _bound(item, head, row.get("cwd_head"))
               and receipts.command_matches(row.get("argv"), command) and _text(row.get("cwd"))
               and receipts.command_cwd(item, row["cwd"]) == expected_cwd]
    return matches, source


def _review_ids(data):
    ids = [data["regression"]] if data.get("regression") else []
    for obligation in data.get("obligations", []):
        ids.extend(obligation.get("receipts", []))
    ids.extend(finding["receipt"] for finding in data.get("findings", []) if finding.get("receipt"))
    return ids


def _env_split(argv):
    """The variables an `env` prefix sets and the command it runs. An empty argument, such as a probe's omitted
    optional config, is still part of the command; only a missing command or a non-string argument is rejected."""
    if not (isinstance(argv, list) and argv and all(isinstance(arg, str) for arg in argv) and _text(argv[0])):
        return {}, []
    index = 1 if argv[0] == "env" else 0
    start = index
    while index and index < len(argv) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", argv[index], re.S):
        index += 1
    return dict(arg.split("=", 1) for arg in argv[start:index]), argv[index:]


def _isolated(receipt, like_argv, names):
    """Whether receipt ran like_argv's command with its variables kept and exactly the named ones added or changed."""
    env, command = _env_split(receipt.get("argv"))
    like_env, like_command = _env_split(like_argv)
    changed = {name for name, value in env.items() if like_env.get(name) != value}
    return bool(command) and command == like_command and set(like_env) <= set(env) and changed == set(names)


def _isolated_regression(receipt, command, names):
    """Whether receipt ran the redgreen.json command text with exactly the named variables set by an `env` prefix.
    The command may be recorded as its own argv or, like the test receipts, as `bash -c '<command>'`."""
    try:
        if _isolated(receipt, shlex.split(command), names):
            return True
    except ValueError:
        pass
    env, run = _env_split(receipt.get("argv"))
    return bool(run) and set(env) == set(names) and receipts.command_matches(run, command)


def ancestor(item, sha, head):
    """Whether sha is a commit before head in the item's clone."""
    try:
        return run(["git", "-C", str(item.clone), "merge-base", "--is-ancestor", sha, head], check=False,
                   env={**os.environ, "GIT_NO_LAZY_FETCH": "1"}).returncode == 0
    except (OSError, CommandError):
        return False


def _ids(value):
    """One receipt id or a non-empty list of them."""
    return value if isinstance(value, list) and value else [value]


def _passed(receipt):
    return type(receipt.get("exit")) is int and receipt["exit"] == 0


def _output(item, receipt):
    """A receipt's captured output: its log while the log still matches the signed hash, plus the signed tail."""
    tail = receipt.get("log_tail")
    tail = "\n".join(line for line in tail if isinstance(line, str)) if isinstance(tail, list) else ""
    try:
        log = item.file("receipts").joinpath(f"{receipt['id']}.log").read_bytes()
    except (OSError, KeyError, TypeError):
        return tail
    if hashlib.sha256(log).hexdigest() != receipt.get("log_sha256"):
        return tail
    return receipts.scrub_home(log.decode("utf-8", errors="replace")) + "\n" + tail


def _runs(receipt, test):
    """Whether a receipt's argv names the test."""
    argv = receipt.get("argv")
    return isinstance(argv, list) and any(isinstance(arg, str) and test in arg for arg in argv)


def _names(item, receipt, test):
    """Whether a receipt's argv or captured output names the test."""
    return _runs(receipt, test) or test in _output(item, receipt)


def _unchanged_pass(item, data, key, head, mismatched, name, found):
    """Each failed rerun's own command at its cwd passes on the clean, unchanged head."""
    passes = [_receipt(item, receipt_id, head, f"{name}.{key}", found) for receipt_id in _ids(data.get(key))]
    if all(passed is not None for passed in passes):
        for rerun in mismatched:
            if not any(_passed(passed) and passed.get("argv") == rerun.get("argv") and passed.get("cwd") == rerun.get("cwd")
                       for passed in passes):
                found.append(f"Add {name}.{key}: the unchanged command of {rerun['id']} at its cwd, exit 0 on the clean head.")


def _env_evidence(item, data, head, mismatched, name, found):
    """The same command passes at the head once the named variables remove the outside dependency; it fails at a
    commit before the change; and under the same variables the regression test still fails without the fix and
    passes with it, so the isolated run is able to catch a real regression."""
    names = data.get("isolation")
    if not (isinstance(names, list) and names and all(_text(value) for value in names)):
        found.append(f"Add {name}.isolation: the environment variables that remove the outside dependency.")
        names = []
    # One isolated pass per distinct failed command: a list when several different reruns failed.
    passes = [_receipt(item, pass_id, head, f"{name}.isolated_pass", found) for pass_id in _ids(data.get("isolated_pass"))]
    if all(passed is not None for passed in passes):
        for rerun in mismatched:
            if not any(passed.get("exit") == 0 and passed.get("cwd") == rerun.get("cwd")
                       and _isolated(passed, rerun.get("argv"), names) for passed in passes):
                found.append(f"Add {name}.isolated_pass: the command of {rerun['id']} at its cwd, exit 0, with only "
                             "the isolation variables added or changed.")
    failed = _receipt(item, data.get("base_failure"), None, f"{name}.base_failure", found)
    if failed is not None:
        sha = failed.get("cwd_head")
        exit_code = failed.get("exit")
        if (type(exit_code) is not int or exit_code <= 0 or not _text(sha) or _bound(item, head or "", sha)
                or not ancestor(item, sha, head or "")):
            found.append(f"Add {name}.base_failure: a failing receipt captured at a commit before the item's change.")
    red = _receipt(item, data.get("regression_red"), None, f"{name}.regression_red", found)
    green = _receipt(item, data.get("regression_green"), head, f"{name}.regression_green", found)
    if red is not None and green is not None:
        try:
            command, _ = receipts.redgreen_command(item)
            regression = receipts.scrub_home(command)
        except (OSError, ValueError, CommandError):
            regression = ""
        red_exit = red.get("exit")
        if (type(red_exit) is not int or red_exit <= 0 or green.get("exit") != 0 or red.get("argv") != green.get("argv")
                or red.get("cwd") != green.get("cwd") or not regression or not _isolated_regression(green, regression, names)):
            found.append(f"Add {name}.regression_red and regression_green: the redgreen.json command under the isolation "
                         "variables, failing without the fix and passing at the head.")


def _base_flaky_evidence(item, data, head, mismatched, name, found):
    """The named test is what failed; it fails the same way on the untouched base commit, passes alone at the head,
    and the failed command passes unchanged on the clean head."""
    test = data.get("test")
    if not _text(test):
        found.append(f"Add {name}.test: the identifier of the test that failed in the reruns.")
        return
    test = test.strip()
    # The test is one inside the failed command: a name its own argv contains (the runner, or the command itself)
    # would let the isolated pass be the failed command again.
    for rerun in mismatched:
        if _runs(rerun, test) or test not in _output(item, rerun):
            found.append(f"Add a {name}.test that the output of {rerun['id']} names and its command does not; "
                         "adjudicate the failure that happened.")
    try:
        base = item.merge_base()
    except (OSError, CommandError) as error:
        found.append(f"Restore the item's clone so {name}.base_failure can be compared with its base commit: {error}")
        base = ""
    failed = _receipt(item, data.get("base_failure"), None, f"{name}.base_failure", found, require_clean=True)
    if failed is not None:
        exit_code = failed.get("exit")
        if (type(exit_code) is not int or exit_code <= 0 or not base or not _text(failed.get("cwd_head"))
                or failed["cwd_head"].lower() != base.lower() or not _names(item, failed, test)):
            found.append(f"Add {name}.base_failure: a failing receipt at the item's base commit {base[:12] or '?'} "
                         f"whose command or output names {test}.")
    isolated = _receipt(item, data.get("isolated_pass"), head, f"{name}.isolated_pass", found)
    if isolated is not None:
        if not _passed(isolated) or not _runs(isolated, test):
            found.append(f"Add {name}.isolated_pass: a receipt at the head whose argv runs {test} alone, exit 0.")
    _unchanged_pass(item, data, "full_pass", head, mismatched, name, found)


def _generated(clone, path):
    """Whether path is written relative to the checkout and stays inside it, outside .git."""
    if not _text(path) or "\0" in path or path.startswith(("/", "~")):
        return False
    parts = pathlib.PurePosixPath(path).parts
    if not parts or ".." in parts or parts[0] == ".git":
        return False
    try:
        (clone / path).resolve().relative_to(clone.resolve())
    except (OSError, ValueError, RuntimeError):
        return False
    return True


def _tracked(item, head, paths):
    """Files the head commit tracks at or under the named paths; None when git cannot answer."""
    try:
        result = run(["git", "--literal-pathspecs", "-C", str(item.clone), "ls-tree", "-r", "-z", "--name-only",
                      head, "--", *paths], check=False)
    except (OSError, CommandError):
        return None
    if result.returncode != 0:
        return None
    return [path for path in result.stdout.split("\0") if path]


def _hygiene_evidence(item, data, head, mismatched, name, found):
    """Generated files the tree does not track broke the run; they were removed and the failed command passes
    unchanged on the clean head."""
    paths = data.get("cleaned")
    if not (isinstance(paths, list) and paths and all(_text(path) for path in paths)):
        found.append(f"Add {name}.cleaned: the untracked or ignored generated paths removed from the checkout.")
        paths = []
    outside = [path for path in paths if not _generated(item.clone, path)]
    if outside:
        found.append(f"Add {name}.cleaned paths relative to the checkout, inside it and outside .git: {', '.join(outside[:5])}.")
    elif paths:
        tracked = _tracked(item, head or "", paths)
        if tracked is None:
            found.append(f"Restore the item's clone so {name}.cleaned can be checked against the head's tracked files.")
        elif tracked:
            found.append(f"{name}.cleaned names files the head tracks ({', '.join(tracked[:5])}); only untracked or "
                         "ignored generated paths qualify.")
    _unchanged_pass(item, data, "clean_pass", head, mismatched, name, found)


ADJUDICATION_KINDS = {"env": _env_evidence, "base-flaky": _base_flaky_evidence, "workspace-hygiene": _hygiene_evidence}


def adjudicated_reruns(item, head, mismatched, coordinator, problems):
    """Ids of failed coordinator reruns that rerun-adjudication.json covers; problems name what a present file lacks.

    A required check can fail for a reason the change did not cause. The coordinator may not excuse that: the
    failed reruns stay listed, and they stop forcing fix-needed only when someone else found the cause and signed
    receipts show each part of the finding for its kind. env (the default): an outside dependency, removed by
    environment variables. base-flaky: a test that also fails on the base commit. workspace-hygiene: generated
    files the tree does not track. Without the file the old rule applies unchanged."""
    if not mismatched or not item.file(ADJUDICATION).exists():
        return set()
    found = []
    data = _load(item, ADJUDICATION, found)
    if data is None:
        problems.extend(found)
        return set()
    name = "rerun-adjudication"
    _required(data, ("reviewer", "cause"), name, found)
    reviewer = str(data.get("reviewer") or "").strip().casefold()
    for label, author in (("coordinator-review.reviewer", coordinator.get("reviewer")),
                          ("item.json implementer", item.meta.get("implementer"))):
        if _text(author) and reviewer == author.strip().casefold():
            found.append(f"Add a {name} reviewer different from the {label}; the coordinator cannot adjudicate its own reruns.")
    if not _bound(item, head or "", data.get("head")):
        found.append(f"Add {name}.head bound to the current item head (or an identical re-commit).")
    if data.get("verdict") != INDEPENDENT:
        found.append(f"{name}.verdict is not {INDEPENDENT}; keep coordinator-review.verdict: fix-needed.")
    covered = set(value for value in data.get("reruns", []) if _text(value)) if isinstance(data.get("reruns"), list) else set()
    for rerun in mismatched:
        if rerun["id"] not in covered:
            found.append(f"Add {rerun['id']} to {name}.reruns, or keep coordinator-review.verdict: fix-needed.")
    kind = data.get("kind", "env")
    evidence = ADJUDICATION_KINDS.get(kind) if isinstance(kind, str) else None
    if evidence is None:
        found.append(f"Add {name}.kind as {', '.join(ADJUDICATION_KINDS)}; {kind!r} is not a kind of adjudication.")
    else:
        evidence(item, data, head, mismatched, name, found)
    problems.extend(found)
    return set() if found else {rerun["id"] for rerun in mismatched}


def validate_coordinator(item):
    problems = []
    data = _load(item, PARTS["coordinator"], problems)
    if data is None:
        return problems
    _binding(item, data, "coordinator-review", problems)
    _complete(data, "coordinator-review", problems)
    for key in ("diff", "tests", "pr_text", "demand"):
        if _object(data.get("read")).get(key) is not True:
            problems.append(f"Add coordinator-review.read.{key}: true after reading it.")
    review_problems = validate_review(item)
    problems.extend(review_problems)
    from factory.core import reviewrun

    problems.extend(filter(None, [reviewrun.problem(item)]))
    review_data = _load(item, PARTS["review"], []) if not review_problems else None
    cited_ids = set(_review_ids(review_data)) if review_data else set()
    required = item.meta.get("required_checks")
    required = required if isinstance(required, list) else []
    originals = set()
    listed = _list(data, "reruns", "coordinator-review", problems)
    mismatched = []
    for receipt_id in listed:
        row = _receipt(item, receipt_id, data.get("head"), "coordinator rerun", [])
        if row is not None and _object(row.get("match")).get("exit") is False and _text(row.get("rerun_of")):
            mismatched.append(row)
    adjudicated = adjudicated_reruns(item, data.get("head"), mismatched, data, problems)
    # An adjudicated failure stays listed; the unchanged command must still pass at this head in another rerun.
    owed = {}
    for receipt_id in listed:
        rerun = _receipt(item, receipt_id, data.get("head"), "coordinator rerun", problems)
        if rerun is None:
            continue
        original_id = rerun.get("rerun_of")
        if receipt_id in adjudicated:
            original = _receipt(item, original_id, data.get("head"), "rerun original", problems)
            if original is not None:
                if any(rerun.get(key) != original.get(key) for key in ("argv", "cwd", "argv_home")):
                    problems.append("Capture a rerun with the same argv and cwd as its original using factory rerun.")
                else:
                    owed[original_id] = receipt_id
            continue
        if not _text(original_id):
            problems.append("Add a coordinator rerun receipt with rerun_of by using factory rerun.")
        else:
            original = _receipt(item, original_id, data.get("head"), "rerun original", problems)
            if original is not None:
                if original_id not in cited_ids and not any(matches_required(item, original, entry) for entry in required):
                    problems.append("Cite a rerun original from the review or required_checks, then use factory rerun on its id.")
                elif any(rerun.get(key) != original.get(key) for key in ("argv", "cwd", "exit", "argv_home")):
                    problems.append("Capture a rerun with the same argv, cwd and exit as its original using factory rerun.")
                else:
                    originals.add(original_id)
        match = _object(rerun.get("match")).get("exit")
        if match is not True:
            problems.append("Add a coordinator rerun with CLI-computed match.exit true.")
        if match is False and data.get("verdict") != "fix-needed":
            problems.append("Add coordinator-review.verdict: fix-needed because a rerun has match.exit false.")
    for original_id, receipt_id in owed.items():
        if original_id not in originals:
            problems.append(f"Add a rerun of {original_id} with match.exit true: the adjudicated failure {receipt_id} "
                            "still needs the unchanged command to pass at this head.")
    exempt = redgreen.exemption(item)
    if exempt is not None:
        # A docs-only change has no red-to-green command to rerun; the exemption must still hold for the diff.
        try:
            head = item.head_sha()
        except (OSError, CommandError, KeyError):
            head = ""
        problems.extend(f"Repair redgreen.json: {problem}." for problem in redgreen.exemption_problems(item, exempt, head))
    else:
        tests, command_source = _test_receipts(item, problems)
        if not any(row.get("id") in originals for row in tests):
            problems.append(f"Add a rerun of a receipt for the red-to-green test command from {command_source}.")
    if review_data:
        for row in review_data.get("obligations", []):
            if row["class"] not in RETIRED and row["applies"] and not originals.intersection(row["receipts"]):
                problems.append(f"Add a coordinator rerun of a receipt for the applying {row['class']} obligation.")
    counterexample = _object(data.get("counterexample"))
    _required(counterexample, ("what",), "coordinator-review.counterexample", problems)
    receipt = _receipt(item, counterexample.get("receipt"), data.get("head"), "coordinator counterexample", problems)
    if receipt:
        if not _argv(receipt.get("argv")):
            problems.append("Add a coordinator counterexample receipt with a non-empty argv.")
        elif review_data:
            cited = [receipts.get(item, receipt_id) for receipt_id in _review_ids(review_data)]
            if any(row and row.get("argv") == receipt["argv"] for row in cited):
                problems.append("Add a coordinator counterexample whose argv differs from every receipt cited in review.json.")
    if data.get("verdict") not in verdicts.VERDICTS:
        problems.append("Add coordinator-review.verdict as ship, fix-needed or drop.")
    if data.get("verdict") == "ship" and review_data:
        from factory.core import findings

        findings.coordinator_part(item, data, review_data, problems)
    return problems


VALIDATORS = {"demand": validate_demand, "value": validate_value,
              "review": validate_review, "coordinator": validate_coordinator}


def problems(item, part):
    """List protocol repairs, including unreadable evidence, without aborting other items."""
    if part not in VALIDATORS:
        return ["Choose demand, value, review or coordinator for the review check."]
    try:
        return VALIDATORS[part](item)
    except (OSError, ValueError, CommandError, KeyError, TypeError) as error:
        return [f"Repair {PARTS[part]} or its referenced evidence and rerun the check: {error}"]


def _gate(item, rep, part, check_id, required_verdict=None):
    from factory.core import reviewrun

    errors = problems(item, part)
    if part == "value":
        errors += filter(None, [reviewrun.problem(item, part)])
    if required_verdict:
        data = _load(item, PARTS[part], []) or {}
        if data.get("verdict") != required_verdict:
            errors.append(f"Add a {part} verdict of {required_verdict} before passing this gate.")
    rep.add(check_id, not errors, " ".join(errors[:3]) or f"{part} protocol checks passed.",
            f"bin/factory review check --item {shlex.quote(str(item.dir))} {part}")


@check("demand-evidence", "demand evidence", lessons=("L-061", "L-065", "L-066"), schema_min=2)
def demand_evidence(item, rep):
    _gate(item, rep, "demand", "demand-evidence")


@check("value-review", "value review", lessons=("L-061", "L-065", "L-066"), schema_min=2)
def value_review(item, rep):
    _gate(item, rep, "value", "value-review", "build")


@check("review-obligations", "review obligations", lessons=("L-015", "L-041", "L-048", "L-058", "L-072", "L-074"),
       modes=("review", "release"), schema_min=2)
def review_obligations(item, rep):
    _gate(item, rep, "review", "review-obligations", "ship")


@check("coordinator-proof", "coordinator proof", modes=("release",), schema_min=2)
def coordinator_proof(item, rep):
    _gate(item, rep, "coordinator", "coordinator-proof", "ship")


def _round_files(item):
    return sorted(path for pattern in ("review-round*.md", "review-round*.json")
                  for path in item.dir.glob(pattern) if path.is_file())


def _review_record(path):
    try:
        if path.suffix == ".json":
            data = _object(read_json(path))
        else:
            text = path.read_text()
            result = verdicts.VERDICT.search(text)
            head = verdicts.REVIEWED_SHA.search(text)
            data = {"verdict": result[1].lower() if result else None, "head": head[1] if head else None}
        return {**data, "finished_at": path.stat().st_mtime}
    except (OSError, ValueError):
        return {}


def _round_records(item):
    grouped = {}
    for path in _round_files(item):
        match = re.match(r"review-round(\d+)", path.name)
        if match and (verdicts.schema(item) >= 2 or path.suffix == ".md"):
            number = int(match[1])
            if number not in grouped or path.suffix == ".json":
                grouped[number] = path
    return [_review_record(grouped[number]) for number in sorted(grouped)]


def _current_review(item):
    try:
        result = verdicts.read_review(item)
        return {**_review_record(item.file(result["source"])), **result} if result else {}
    except (OSError, ValueError):
        return {}


def rounds(item):
    count = 0
    for result in _round_records(item):
        if result.get("verdict") in ("ship", "drop") and result.get("complete", True) is True:
            count = 0
        elif result.get("verdict") == "fix-needed":
            count += 1
    current = _current_review(item)
    if current.get("verdict") in ("ship", "drop") and current.get("complete", True) is True:
        return 0
    return count


def record_round(item):
    """Archive the current review before a fix starts, without overwriting an earlier round."""
    source = item.file("review.json" if verdicts.schema(item) >= 2 else "review.md")
    if not source.is_file():
        raise SystemExit(f"Add {source.name} before recording a fix round.")
    numbers = [int(match[1]) for path in _round_files(item)
               if (match := re.match(r"review-round(\d+)", path.name))]
    number = max([rounds(item), *numbers], default=0) + 1
    target = item.file(f"review-round{number}{source.suffix}")
    source.rename(target)
    _follow_round(item, number)
    failed_rounds = sum(result.get("verdict") == "fix-needed" for result in _round_records(item))
    timeline.mark(item, "review-round-recorded", head=item.head_sha(), failed_rounds=failed_rounds, round=number)
    return target


def _follow_round(item, number):
    """Let the outcomes given to review.json name the round it became."""
    path = item.file(PARTS["coordinator"])
    data = _object(read_json(path, {})) if verdicts.schema(item) >= 2 else {}
    rows = [row for row in data.get("outcomes") or [] if isinstance(row, dict) and str(row.get("finding")).isdigit()]
    if rows:
        for row in rows:
            row["finding"] = f"round{number}:{row['finding']}"
        times = path.stat()
        write_json(path, data)
        os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))


def _answered_events(item):
    """The timeline without the reviews that the reviewer model never answered; each of them would look like hours of review."""
    kept = []
    for row in timeline.events(item):
        if isinstance(row, dict) and row.get("event") == "review-unanswered":
            last = next((index for index in reversed(range(len(kept))) if isinstance(kept[index], dict) and kept[index].get("event") == "review-started"), None)
            if last is not None and kept[last].get("head") == row.get("head"):
                del kept[last]
            continue
        kept.append(row)
    return kept


def _review_start(item):
    """First start in the current timeline cycle; rereading a brief is not a new attempt."""
    events = _answered_events(item)
    if not any(isinstance(row, dict) and row.get("event") == "review-started" and _text(row.get("head"))
               for row in events):
        return None
    head = item.head_sha()
    cycle, start = (head, 0), None
    for row in events:
        if not isinstance(row, dict):
            continue
        event = row.get("event")
        if event == "review-started" and not _text(row.get("head")):
            continue
        try:
            at = parse_iso(row["at"]).timestamp()
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        if event == "review-round-recorded":
            cycle = (row.get("head", head), row.get("failed_rounds", cycle[1]))
            start = None
        elif event == "takeover-decided" and row.get("head") == head and _text(row.get("decision")):
            cycle, start = (head, cycle[1]), None
        elif event == "follow-started" and row.get("head") == head and item.meta.get("pushed_head") == head:
            # Feedback on the published head is a new review occasion, not a continuation of the pre-publication review.
            cycle, start = (head, cycle[1]), None
        elif event == "review-started":
            identity = (row["head"], row.get("failed_rounds", cycle[1]))
            if identity != cycle:
                cycle, start = identity, None
            if start is None:
                start = at
    return start if cycle[0] == head else None


def _review_duration(item, result):
    start = _review_start(item)
    if start is None:
        return None
    end = time.time()
    if (result.get("verdict") in verdicts.VERDICTS and result.get("complete", True) is True
            and result.get("finished_at", 0) >= start and _bound(item, item.head_sha(), result.get("head"))):
        end = result["finished_at"]
    return end - start


def _taken_over_after_last_review(item):
    """Whether a repair takeover for the current head was decided after that head's latest review started."""
    try:
        head = item.head_sha()
    except (CommandError, KeyError):
        return False
    started = decided = None
    for row in _answered_events(item):
        if not isinstance(row, dict) or row.get("head") != head:
            continue
        try:
            at = parse_iso(row["at"]).timestamp()
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        if row.get("event") == "review-started":
            started = at if started is None else max(started, at)
        elif row.get("event") == "takeover-decided" and row.get("decision") == "repair":
            decided = at if decided is None else max(decided, at)
    return decided is not None and (started is None or decided >= started)


def needs_takeover(item):
    from factory.core import closing

    current = _current_review(item)
    archives = _round_records(item)
    result = current or (archives[-1] if archives else {})
    if result.get("complete") is False:
        # An archived incomplete review that a repair takeover has since covered waits for a fresh review instead.
        if current or not _taken_over_after_last_review(item):
            return True
    if verdicts.schema(item) >= 2:
        coordinator = _review_record(item.file(PARTS["coordinator"]))
        if (coordinator.get("complete") is False
                and coordinator.get("finished_at", 0) >= result.get("finished_at", 0)):
            return True
    if rounds(item) >= 1 and current.get("verdict") == "fix-needed" and not closing.ready(item):
        return True
    try:
        duration = _review_duration(item, result)
    except (OSError, ValueError, CommandError, KeyError):
        return True
    if duration is None:
        return False
    try:
        budget = float(item.meta.get("review_budget_minutes", 120))
        if not math.isfinite(budget) or budget <= 0:
            budget = 120
    except (TypeError, ValueError):
        budget = 120
    return duration > budget * 60


def render(item):
    """Write one-way Markdown views; schema-2 decisions remain in JSON."""
    if verdicts.schema(item) < 2:
        raise SystemExit("Keep the legacy Markdown reviews; review render requires a schema-2 item.")
    written = []
    for part in ("review", "coordinator", "value"):
        name = PARTS[part]
        if not item.file(name).exists():
            continue
        problems = []
        data = _load(item, name, problems)
        if problems:
            raise SystemExit(" ".join(problems))
        title = {"review": "Independent review", "coordinator": "Coordinator review", "value": "Value review"}[part]
        lines = [f"# {title}", "", f"Source: `{name}`. Edit the JSON, then render again.", ""]
        fields = ("reviewer", "demand_sha256", "complete", "verdict") if part == "value" else ("reviewer", "head", "pr_sha256", "complete", "verdict")
        for key in fields:
            if key in data:
                lines.extend([f"{key}: {data[key]}", ""])
        if part == "value":
            for key, answer in _object(data.get("answers")).items():
                answer = _object(answer)
                lines.extend([f"## {key.replace('_', ' ')}", "", f"Answer: {answer.get('ok')}", "", str(answer.get("note", "")), ""])
        elif part == "review":
            for row in [*data.get("settled", []), *data.get("sentences", [])]:
                lines.extend([f"- {row.get('finding') or row.get('sentence')}: {row.get('settled', row.get('true'))} — {row.get('how')}", ""])
            for key in ("harm", "only_repairs"):
                if key in data:
                    lines.extend([f"{key}: {data[key].get('ok')} — {data[key].get('why')}", ""])
            for row in data.get("obligations", []):
                lines.extend([f"## {row.get('class', '')}", "", f"Applies: {row.get('applies')}", "", str(row.get("why", "")), "",
                              "Receipts: " + ", ".join(row.get("receipts", [])), ""])
            lines.extend(["## Findings", ""])
            for finding in data.get("findings", []):
                lines.extend([f"- {finding.get('severity')} ({finding.get('relation', '')}): {finding.get('where')} — {finding.get('summary')}",
                              f"  Receipt: {finding.get('receipt', '')}; accepted: {finding.get('accepted', '')}", ""])
        else:
            lines.extend(["## Read", ""])
            lines.extend(f"- {key}: {value}" for key, value in _object(data.get("read")).items())
            lines.extend(["", "## Reruns", "", *[f"- {rid}" for rid in data.get("reruns", [])], "",
                          "Red-to-green command: " + _test_receipts(item)[1], "", "## Counterexample", ""])
            example = _object(data.get("counterexample"))
            lines.extend([f"Attacks {example.get('attacks', '')}: {example.get('what', '')}", "", f"Receipt: {example.get('receipt', '')}", "",
                          "## Outcomes", ""])
            for row in data.get("outcomes", []):
                proof = next((row[key] for key in ("sentence", "commit", "receipt", "source", "item", "why") if row.get(key)), "")
                lines.extend([f"- {row.get('finding')}: {row.get('outcome')} — {proof or _object(row.get('lead')).get('title', '')}", ""])
        target = item.file(name.replace(".json", ".md"))
        target.write_text("\n".join(lines))
        written.append(target)
    if not written:
        raise SystemExit("Add review.json, coordinator-review.json or value-review.json before rendering.")
    return written


def cmd_check(args):
    item = Item(args.item)
    if verdicts.schema(item) < 2:
        print("Legacy item: keep using the existing Markdown review gate.")
        return
    parts = (args.part,) if args.part else PARTS
    errors = [problem for part in parts for problem in problems(item, part)]
    for problem in errors:
        print(problem)
    if "coordinator" in parts and not errors:
        print("Red-to-green command: " + _test_receipts(item)[1])
    if errors:
        raise SystemExit(1)


def cmd_classes(args):
    print(json.dumps(classes(), indent=2, ensure_ascii=False))


def cmd_render(args):
    for path in render(Item(args.item)):
        print(path)


def cmd_round(args):
    print(record_round(Item(args.item)))


def cmd_takeover(args):
    item = Item(args.item)
    if args.head != item.head_sha():
        raise SystemExit("Use the item's exact current head for --head after reviewing the takeover decision.")
    errors = []
    data = _load(item, "takeover.json", errors)
    if data is not None:
        if data.get("decision") not in ("repair", "park"):
            errors.append("Set takeover.json decision to repair or park.")
        _required(data, ("reason",), "takeover", errors)
        if data.get("decision") == "park":
            _required(data, ("reopen_when",), "takeover", errors)
    if errors:
        raise SystemExit(" ".join(errors))
    data["head"] = args.head
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    events = timeline.events(item)
    write_json(item.file("takeover.json"), data)
    if not any(isinstance(row, dict) and row.get("event") == "takeover-decided"
               and row.get("head") == args.head and row.get("decision_sha256") == digest for row in events):
        timeline.mark(item, "takeover-decided", head=args.head, decision=data["decision"], decision_sha256=digest)
    print(item.file("takeover.json"))


def _finished_review(item, path, args):
    """Times of a review that already finished at this head, so rebinding it to new PR text keeps its finish time."""
    record = _review_record(path)
    if (record.get("verdict") in verdicts.VERDICTS and record.get("complete", True) is True
            and _bound(item, args.head, record.get("head"))):
        try:
            status = path.stat()
        except OSError:
            return None
        return status.st_atime_ns, status.st_mtime_ns
    return None


def _stamped(item, part, data):
    """Finish a schema-2 review that is being stamped; for a coordinator's ship, the outcomes that are still missing."""
    from factory.core import findings

    if part == "review":
        data["protocol"] = findings.PROTOCOL
        return []
    record = _load(item, PARTS["review"], [])
    if data.get("verdict") != "ship" or not record:
        return []
    refused = []
    findings.save_leads(item, data)
    findings.coordinator_part(item, data, record, refused)
    return refused


def cmd_stamp(args):
    item = Item(args.item)
    legacy = verdicts.schema(item) < 2
    if legacy and args.part == "value":
        raise SystemExit("legacy items have no value review; keep their Markdown protocol and review Who hits it/Impact in verify.md against the original sources.")
    if args.part != "value" and not args.head:
        raise SystemExit("Pass --head with the item's exact current head after reading its diff and PR text.")
    if args.head is not None and args.head != item.head_sha():
        raise SystemExit("Use the item's exact current head for --head after reading its diff and PR text.")
    name = PARTS[args.part].replace(".json", ".md") if legacy else PARTS[args.part]
    path = item.file(name)
    finished = _finished_review(item, path, args) if args.part == "review" else None
    try:
        if legacy:
            with path.open("r+", encoding="utf-8", newline="") as stream:
                text = stream.read()
                binding = re.compile(r"^[ \t]*head[ \t]*:[^\r\n]*", re.I | re.M)
                line = f"head: {args.head}"
                if binding.search(text):
                    text = binding.sub(line, text, count=1)
                else:
                    newline = "\r\n" if "\r\n" in text else "\n"
                    text = line + newline + text
                stream.seek(0)
                stream.write(text)
                stream.truncate()
        else:
            errors, refused = [], []
            data = _load(item, name, errors)
            if errors:
                raise SystemExit(" ".join(errors))
            if args.part == "value":
                sha = verdicts.demand_sha256(item)
                if not sha:
                    raise SystemExit("Write and review demand.json before stamping the value review.")
                data.pop("head", None)
                data.pop("pr_sha256", None)
                data["demand_sha256"] = sha
            else:
                sha = verdicts.pr_text_sha256(item)
                if not sha:
                    raise SystemExit("Write and read pr.md before stamping its review.")
                data.update(head=args.head, pr_sha256=sha)
                refused = _stamped(item, args.part, data)
                if refused:
                    data.pop("head")
                    data.pop("pr_sha256")
            write_json(path, data)
            if refused:
                raise SystemExit("Not stamped; the coordinator review is incomplete:\n" + "\n".join(refused))
        if finished is not None:
            os.utime(path, ns=finished)
    except (OSError, UnicodeDecodeError) as error:
        raise SystemExit(f"Cannot stamp {name}: {error}; write a readable review file first, then rerun stamp.") from None
    print(path)


def register(sub):
    parser = sub.add_parser("review", help="validate and render evidence-backed reviews")
    actions = parser.add_subparsers(dest="review_command", required=True)
    checker = actions.add_parser("check", help="list missing review evidence")
    checker.add_argument("--item", required=True)
    checker.add_argument("part", nargs="?", choices=tuple(PARTS))
    checker.set_defaults(fn=cmd_check)
    listing = actions.add_parser("classes", help="print risk classes and how to probe them")
    listing.set_defaults(fn=cmd_classes)
    stamp = actions.add_parser("stamp", help="bind value review to demand; bind code reviews to the current head and, on schema 2, PR text")
    stamp.add_argument("--item", required=True)
    stamp.add_argument("part", choices=("value", "review", "coordinator"))
    stamp.add_argument("--head", help="exact current head; required for review and coordinator")
    stamp.set_defaults(fn=cmd_stamp)
    from factory.core import reviewrun

    reviewrun.register(actions)
    takeover = actions.add_parser("takeover", help="bind takeover.json and record its decision once per head and content")
    takeover.add_argument("--item", required=True)
    takeover.add_argument("--head", required=True, help="exact current head covered by the decision")
    takeover.set_defaults(fn=cmd_takeover)
    for name, function in (("render", cmd_render), ("round", cmd_round)):
        action = actions.add_parser(name)
        action.add_argument("--item", required=True)
        action.set_defaults(fn=function)

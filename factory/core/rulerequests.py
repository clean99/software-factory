"""A check that refuses wrongly: the session writes down why, sets the item aside and goes on with other work.

On 2026-12-27 a session was right that FreshRSS's checkbox is no ban on AI, and repaired the scan itself; the same commit
dropped the protection against repositories that close automated accounts. The evidence was worth having, the repair was not
the session's to make. So the evidence goes to ledger/rule-requests.json, where the owner's session finds it.
"""
import contextlib
import fcntl
import json

from factory.core import rulelock
from factory.util import ROOT, Item, iso, path_from_config, read_json, write_json


def path():
    return path_from_config("ledger_file").with_name("rule-requests.json")


@contextlib.contextmanager
def locked():
    lock = path().with_suffix(".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def load():
    return read_json(path(), [])


def waiting():
    return [row for row in load() if not row.get("closed_at")]


def shown(folder):
    folder = folder.resolve()
    return str(folder.relative_to(ROOT)) if folder.is_relative_to(ROOT) else str(folder)


def add(check, item, why):
    """Save the evidence and set the item aside. Without an item nothing is held back: a repository that deserves a lane."""
    why = " ".join(why.split())
    if len(why) < 30:
        raise SystemExit("--why gives the evidence: what the check read, where that stands, and why it does not mean what the check says")
    if item and item.meta.get("status") in {"merged", "closed", "dropped", "abandoned"}:
        raise SystemExit(f"the item is already {item.meta['status']}; a request is for work that a check holds back")
    with locked():
        rows, name = load(), shown(item.dir) if item else None
        row = next((row for row in rows if (row["check"], row["item"]) == (check, name) and (item or row["why"] == why) and not row.get("closed_at")), None)
        if row is None:
            row = {"id": f"Q{len(rows) + 1}", "at": iso(), "check": check, "item": name, "why": why}
            rows.append(row)
        else:
            row["why"] = why
        write_json(path(), rows)
    if item:
        rulelock.block(item, row["id"], f"{row['id']}: the check {check} refuses this and the session has evidence that it is wrong: {why}")
    return row


def close(number, note):
    """The owner's session decided. The item goes on, and a check that was not changed refuses it as before."""
    note = " ".join(note.split())
    if len(note) < 10:
        raise SystemExit("--note says what was decided")
    with locked():
        rows = load()
        row = next((row for row in rows if row["id"] == number and not row.get("closed_at")), None)
        if row is None:
            raise SystemExit(f"no open request {number}")
        row.update(closed_at=iso(), decision=note)
        write_json(path(), rows)
    if row["item"]:
        with contextlib.suppress(SystemExit, OSError, ValueError, KeyError):
            rulelock.unblock(Item(ROOT / row["item"]), number)
    return row


def command(args):
    if args.close:
        result = close(args.close, args.note or "")
    elif args.check or args.item or args.why:
        if not (args.check and args.why):
            raise SystemExit("a request needs --check, --why and the --item that the check holds back")
        result = {**add(args.check, Item(args.item) if args.item else None, args.why), "next": "Saved, and the item is set aside. Go on with other work: bin/factory next"}
    else:
        result = waiting()
    print(json.dumps(result, indent=2, ensure_ascii=False))


def register(sub):
    parser = sub.add_parser("rule-request", help="a check refuses wrongly: save the evidence for the owner and set the item aside; without options list the open ones")
    parser.add_argument("--check", help="the name the refusal printed, such as 'AI policy allows it'")
    parser.add_argument("--item", help="the work it holds back; omit it only to propose a lane (--check lanes)")
    parser.add_argument("--why", help="the evidence: what the check read, where it stands, and what it means")
    parser.add_argument("--close", metavar="ID", help="the owner's session: the request is decided and the item goes on")
    parser.add_argument("--note", help="with --close: the decision")
    parser.set_defaults(fn=command)

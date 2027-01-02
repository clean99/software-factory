#!/usr/bin/env python3
"""Lightweight 15-minute event loop (0 LLM tokens on idle ticks).

Runs under an exclusive non-blocking file lock (workspace/leases/event-loop.lock)
and performs three decoupled checks:
  1. Poll Gmail weekly thread replies via mailbus and apply verified actions.
  2. Watchdog health checks (scheduler service, OAuth expiry, consecutive shift
     failures, stale worker leases, a silent radar) -> workspace/state/incidents.json,
     which `bin/factory next` shows to the shifts. The owner gets a mail only for
     what needs the owner: a login, or a factory at a standstill for half a day.
  3. Decoupled public snapshot refresh: when ledger/suite inputs changed since
     the last publish stamp, invoke `bin/factory public publish` under its own
     publish.lock without touching shift active.lock.
New feedback and new issues are the scheduler's radar (schedule/agent-shift.py), not this loop's.
"""
import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
# Each bounded step runs in its own process group; the limit ends the step and every process it started.
PUBLISH_TIMEOUT = 600
# A publish that was cut off would be cut off again while the machine is as busy: the next one waits, at first an hour, then two.
PUBLISH_WAITS = (dt.timedelta(hours=1), dt.timedelta(hours=2))
# The scheduler writes radar.json after every pass, minutes apart; this much silence means nobody is watching.
RADAR_SILENCE = dt.timedelta(minutes=45)
MESSAGE_LATE = dt.timedelta(hours=4)  # owed for longer than this, a message is on the board
# Quota pauses and restarts end by themselves within hours. After this long without any, somebody has to look.
STANDSTILL = dt.timedelta(hours=12)
PUBLISH_FAILED = "public-publish-failed"
MAIL_UNSENT = "mail-unsent"
RULES_UNKNOWN = "rules-unknown"
SCHEDULER_DOWN = "scheduler-down"
CHECKS_FAILED = "health-check-failed"
REVIEWER_OUT = "reviewer-out"
STANDSTILL_KEYS = {SCHEDULER_DOWN, "consecutive-shift-failures", "radar-silent", "mail-unread", RULES_UNKNOWN, CHECKS_FAILED}
REMIND_HOURS = 72
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory.core import leases, mailbus, prereview, reviewer, rulelock, rulerequests
from factory.oss import messages
from factory.util import CONFIG, iso, now, parse_iso, read_json, run_group, write_json

STAMP_FILES = (
    "ledger/prs.json",
    "ledger/pr-history.json",
    "ledger/pr-outcomes.json",
    "factory/core/metrics.py",
    "factory/core/metrics_site.py",
    "factory/core/metrics.html",
    "factory/core/board.html",
)


PUBLIC_FIELDS = ("url", "title", "status", "responded", "submitted_at", "merged_at", "closed_at", "adopted_in")


def checks_seen(row):
    """What the page counts of a PR's CI: whether it was observed, and whether it failed."""
    checks = row.get("checks") if isinstance(row.get("checks"), dict) else {}
    return bool(checks.get("total")), bool(checks.get("failing"))


def lock_path():
    override = os.environ.get("FACTORY_EVENT_LOOP_LOCK")
    return pathlib.Path(override) if override else ROOT / "workspace" / "leases" / "event-loop.lock"


def shift_logs_dir():
    override = os.environ.get("FACTORY_SHIFT_LOGS")
    if override:
        return pathlib.Path(override).expanduser()
    default_home = pathlib.Path(os.path.expanduser("~")) / "Documents" / "oss-contrib" / "shift-logs"
    if default_home.is_dir():
        return default_home
    return ROOT / "workspace" / "shift-logs"


def publish_stamp_path():
    override = os.environ.get("FACTORY_PUBLISH_STAMP")
    return pathlib.Path(override) if override else mailbus.state_dir() / "last-publish-stamp.json"


@contextlib.contextmanager
def exclusive_lock():
    path = lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def check_systemd_unit(unit="software-factory-scheduler.service"):
    if os.environ.get("FACTORY_EVENT_LOOP_CHECK_SYSTEMD", "1") == "0":
        return {"checked": False, "active": True}
    try:
        proc = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True, timeout=10)
        state = (proc.stdout or proc.stderr or "").strip()
        return {"checked": True, "active": proc.returncode == 0 and state == "active", "state": state}
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"checked": False, "active": True, "error": str(error)}


def folder_of(logs_dir):
    return pathlib.Path(logs_dir) if logs_dir else shift_logs_dir()


def recent_shift_summaries(logs_dir=None, limit=5):
    folder = folder_of(logs_dir)
    if not folder.is_dir():
        return []
    files = sorted(folder.glob("*/summary.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    rows = []
    for path in files:
        data = read_json(path)
        if isinstance(data, dict):
            rows.append(data)
    return rows


def check_health(*, logs_dir=None, check_systemd=None, at=None):
    """Detect scheduler downtime, OAuth expiry, consecutive failures, and expired leases."""
    when = at or now()
    incidents = []

    svc = (check_systemd or check_systemd_unit)()
    if svc.get("checked") and not svc.get("active"):
        incidents.append({
            "key": SCHEDULER_DOWN,
            "title": "software-factory-scheduler.service 未运行",
            "body": f"检测到调度守护进程状态为 `{svc.get('state', 'unknown')}`，请检查 devbox。",
        })

    summaries = recent_shift_summaries(logs_dir, limit=5)
    for row in summaries:
        if row.get("status") == "exited 0":
            break  # a session has worked since: the login is fine again
        status_text = str(row.get("status") or "") + " " + str(row.get("reason") or "")
        if "oauth" in status_text.lower() or "failed to authenticate" in status_text.lower():
            incidents.append({
                "key": "oauth-expired",
                "title": "Claude 登录失效，工厂现在开不了会话",
                "body": f"班次 {row.get('name')} 报告认证失败：{status_text.strip()[:300]}",
                "owner_step": "在开发机上重新登录 Claude Code。",
            })
            break

    bad_streak = 0
    bad_names = []
    for row in summaries:
        st = str(row.get("status") or "")
        if st in {"exited 0", "skipped", "disabled"}:
            break
        bad_streak += 1
        bad_names.append(f"{row.get('name')} ({st})")
    if bad_streak >= 2:
        incidents.append({
            "key": "consecutive-shift-failures",
            "title": f"连续 {bad_streak} 个班次未正常结束",
            "body": "最近异常班次：\n- " + "\n- ".join(bad_names),
        })

    ttl_min = int((CONFIG.get("limits") or {}).get("lease_ttl_minutes", leases.DEFAULT_TTL_MINUTES))
    lease_file = leases.directory() / "leases.json"
    lease_data = read_json(lease_file, {})
    holders = lease_data.get("holders") if isinstance(lease_data, dict) else {}
    stale = []
    if isinstance(holders, dict):
        for holder, info in holders.items():
            if not isinstance(info, dict):
                continue
            raw_ref = info.get("renewed_at") or info.get("acquired_at")
            ref = parse_iso(raw_ref) if isinstance(raw_ref, str) and raw_ref else None
            if ref and (when - ref) > dt.timedelta(minutes=ttl_min + 15):
                stale.append(f"{holder} (since {info.get('acquired_at')})")
    if stale:
        incidents.append({
            "key": "stale-worker-lease",
            "title": "检测到超时未释放的 Worker 租约",
            "body": "过期租约：\n- " + "\n- ".join(stale),
        })

    radar = read_json(folder_of(logs_dir) / "radar.json", {})
    failing = isinstance(radar, dict) and radar.get("failing_since")
    seen = radar.get("at") if isinstance(radar, dict) else None
    if seen and (when - parse_iso(seen) > RADAR_SILENCE or (failing and when - parse_iso(failing) > RADAR_SILENCE)):
        incidents.append({
            "key": "radar-silent",
            "title": "雷达没有在扫描 GitHub",
            "body": f"最近一次扫描 {seen}，连续失败自 {failing or '无'}：{'; '.join(radar.get('errors') or [])[:400] or '没有报错'}。"
                    "新 issue 和维护者消息现在只能等定时班处理。",
        })

    # On 27 December seven people waited for up to seven weeks and no board said so. The sessions answer them; no mail.
    late = [message for message in messages.owed() if when - parse_iso(message["at"]) > MESSAGE_LATE]
    if late:
        incidents.append({
            "key": "message-owed",
            "title": f"{len(late)} 条别人写给我们的消息超过 {MESSAGE_LATE.total_seconds() / 3600:.0f} 小时没有回复",
            "body": "\n".join(f"- {message['who']}（{message['repo']}#{message['number']}，{message['at'][:16]}）{message['url']}" for message in late[:20]),
        })
    if outage := reviewer.trouble():
        incidents.append({"key": REVIEWER_OUT, "title": "评审模型没有回应，所有要评审的条目都在等", "since": outage["since"],
                          "body": f"{outage['why']}。条目保持原来的阶段，雷达每几分钟问一次，恢复后自己接着做。", "for_person": True})
    incidents += rule_incidents(logs_dir)
    return incidents


def rule_incidents(logs_dir):
    """What the owner's session has to look at: a session changed a rule, a check may be wrong, or no release can be compared with."""
    incidents = []
    # The scheduler starts nothing while it cannot compare the rules with a release, and says so in its heartbeat.
    fault = str((read_json(folder_of(logs_dir) / "scheduler.json", {}) or {}).get("error") or "")
    if fault.startswith("rules: "):
        incidents.append({"key": RULES_UNKNOWN, "title": "没有可核对的发布版本，工厂不开会话", "body": fault[:500], "for_person": True})
    for change in rulelock.open_changes():
        incidents.append({
            "key": "rule-change-" + change["id"],
            "title": f"会话 {', '.join(change['sessions']) or '（查不到是哪个）'} 改了工厂规则，已还原",
            "body": f"文件：{', '.join(change['paths'][:8])}。补丁：{rulelock.changes_dir() / change['id']}。暂不发布的条目：{', '.join(change['items']) or '无'}。",
            "for_person": True,
        })
    for request in rulerequests.waiting():
        incidents.append({"key": "rule-request-" + request["id"], "title": f"请求改规则「{request['check']}」：{request['item'] or '不涉及条目'}",
                          "body": request["why"][:500], "for_person": True})
    return incidents


def note_incidents(incidents, *, checked, at):
    """Save the open incidents with the time each was first seen, and return them so. Those of a check that did not run now
    (not in `checked`) stay as they were."""
    path = mailbus.state_dir() / mailbus.INCIDENTS
    before = mailbus.open_incidents()
    found = {inc["key"]: {**inc, "since": before.get(inc["key"], {}).get("since") or inc.get("since") or iso(at)} for inc in incidents}
    after = {**{key: old for key, old in before.items() if not checked(key)}, **found}
    if after != before:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, after)
    return list(found.values())


def owner_steps(incidents, at):
    """{key: (what, step)} for what only the owner can do about the open incidents. A login explains the other failures; else
    a factory that stands still for half a day is one step, however many signs it shows."""
    steps = {f"incident:{inc['key']}:{inc['since']}": (inc["title"], inc["owner_step"]) for inc in incidents if inc.get("owner_step")}
    outage = {f"incident:{inc['key']}:{inc['since']}": (inc["title"], f"从 {inc['since'][:16].replace('T', ' ')}（UTC）起没有回应，期间一个 PR 也发不出去。"
                                                       "请看评审模型的额度或网关；恢复后工厂自己继续，不用再做别的。")
              for inc in incidents if inc["key"] == REVIEWER_OUT and at - parse_iso(inc["since"]) >= STANDSTILL}
    still = [inc for inc in incidents if inc["key"] in STANDSTILL_KEYS and at - parse_iso(inc["since"]) >= STANDSTILL]
    if steps or not still:
        return {**steps, **outage}
    since = min(inc["since"] for inc in still)
    return {**outage, f"incident:standstill:{since}": (
        "；".join(inc["title"] for inc in still),
        f"工厂从 {since[:16].replace('T', ' ')}（UTC）起没有恢复，自己好不了。请打开 Claude Code，让它检查开发机上的工厂。")}


def ask_for_steps(incidents, at):
    """Put the steps that only the owner can take into the next mail, and take back those that are no longer needed."""
    steps, kinds = owner_steps(incidents, at), ["incident:"]
    try:
        for row in prereview.pending_items() if prereview.is_required() else []:
            steps[f"prereview-{row['action']}-{row['slug']}-{(row.get('head_sha') or 'draft')[:8]}"] = (
                f"请审查后放行：{row.get('repo')} — {row.get('slug')}（{row['action']}，{row['item']}，{(row.get('head_sha') or 'draft')[:8]}）",
                f"审查无误后运行 bin/factory prereview approve --item {row['item']} --action {row['action']}")
        kinds.append("prereview-")
    finally:  # an unreadable item must not keep the login back
        for key, (what, step) in steps.items():
            mailbus.ask_owner(key, what, step, remind_hours=None if REVIEWER_OUT in key else REMIND_HOURS, at=at)
        mailbus.withdraw_steps(tuple(kinds), steps)


def compute_publish_digest(logs_dir=None):
    """Changes when the public page would. The radar rewrites the ledger every few minutes with read times and CI
    states, so its rows count by their public outcome and not by the file's time."""
    h = hashlib.sha256()
    for rel in STAMP_FILES:
        path = ROOT / rel
        if not path.is_file():
            continue
        if rel == "ledger/prs.json":
            rows = read_json(path, [])
            h.update(json.dumps([[*(row.get(field) for field in PUBLIC_FIELDS), *checks_seen(row)] for row in rows]).encode())
            continue
        st = path.stat()
        h.update(f"{rel}:{st.st_size}:{st.st_mtime_ns}\n".encode())
    suite = (pathlib.Path(logs_dir) if logs_dir else shift_logs_dir()) / "suite.json"
    if suite.is_file():
        st = suite.stat()
        h.update(f"suite.json:{st.st_size}:{st.st_mtime_ns}\n".encode())
    return h.hexdigest()


def maybe_trigger_publish(*, logs_dir=None, dry_run=False, runner=None):
    clone = (CONFIG.get("public") or {}).get("clone")
    if not clone:
        return {"ran": False, "reason": "public.clone not configured"}
    digest = compute_publish_digest(logs_dir)
    stamp_file = publish_stamp_path()
    prev = read_json(stamp_file, {})
    if isinstance(prev, dict) and prev.get("digest") == digest:
        return {"ran": False, "reason": "unchanged"}
    if dry_run:
        return {"ran": False, "reason": "dry-run", "would_publish": True}
    prev = prev if isinstance(prev, dict) else {}
    if prev.get("not_before") and now() < parse_iso(prev["not_before"]):
        return {"ran": False, "reason": "waits after a timeout", "until": prev["not_before"]}
    if os.getloadavg()[1] > (os.cpu_count() or 1):
        return {"ran": False, "reason": "machine-busy"}

    cmd = [sys.executable, str(ROOT / "bin/factory"), "public", "publish", "--clone", str(pathlib.Path(clone).expanduser())]
    suite = (pathlib.Path(logs_dir) if logs_dir else shift_logs_dir()) / "suite.json"
    if suite.is_file():
        cmd += ["--suite-report", str(suite)]
    if runner is not None:
        res = runner(cmd)
    else:
        try:
            proc = run_group(cmd, timeout=PUBLISH_TIMEOUT, cwd=ROOT)
        except subprocess.TimeoutExpired:
            cut_off = int(prev.get("cut_off") or 0) + 1
            stamp_file.parent.mkdir(parents=True, exist_ok=True)
            write_json(stamp_file, {**prev, "cut_off": cut_off, "not_before": iso(now() + PUBLISH_WAITS[min(cut_off, len(PUBLISH_WAITS)) - 1])})
            return {"ran": True, "ok": False, "returncode": None,
                    "error": f"public publish timed out after {PUBLISH_TIMEOUT} seconds"}
        res = {"returncode": proc.returncode, "stdout": proc.stdout[-1000:], "stderr": proc.stderr[-500:]}
    if res.get("returncode") == 0:
        stamp_file.parent.mkdir(parents=True, exist_ok=True)
        write_json(stamp_file, {"digest": digest, "published_at": iso()})
        return {"ran": True, "ok": True}
    if res.get("returncode") == 75:
        return {"ran": False, "reason": "publish-lock-busy"}
    return {"ran": True, "ok": False, "returncode": res.get("returncode"), "error": res.get("stderr") or res.get("stdout")}


def run_tick(*, dry_run=False, skip_publish=False, logs_dir=None,
             mail_poller=None, check_systemd=None,
             publish_runner=None):
    with exclusive_lock() as acquired:
        if not acquired:
            return {"ok": True, "skipped": "event-loop-lock-busy"}

        result = {"ok": True, "at": iso(), "dry_run": dry_run}
        try:
            poller = mail_poller or (lambda: mailbus.poll_and_apply(dry_run=dry_run))
            result["mail"] = poller()
        except Exception as error:
            result["mail"] = {"ok": False, "error": str(error)}

        at = now()
        service = (check_systemd or check_systemd_unit)()
        unseen = {PUBLISH_FAILED, MAIL_UNSENT} | (set() if service.get("checked") else {SCHEDULER_DOWN})
        try:
            incidents = check_health(logs_dir=logs_dir, check_systemd=lambda: service, at=at)
        except Exception as error:  # the mail still goes out, and what was open before stays open (2026-12-27)
            incidents = [{"key": CHECKS_FAILED, "title": "健康检查自己出错，工厂的问题没有人发现", "body": f"{type(error).__name__}: {error}"[:500], "for_person": True}]
            unseen |= set(mailbus.open_incidents()) - {CHECKS_FAILED, "mail-unread"}
        if not result["mail"].get("ok"):
            incidents.append({"key": "mail-unread", "title": "收不到本人的回信", "body": str(result["mail"].get("error") or "")[:300]})
        result["incidents"] = [inc["key"] for inc in incidents]
        unsent = []
        if not dry_run:
            try:
                ask_for_steps(note_incidents(incidents, checked=lambda key: key not in unseen, at=at), at)
            except Exception as error:
                unsent.append(f"{type(error).__name__}: {error}")
        try:
            result["digest"] = mailbus.send_digest(at=at, dry_run=dry_run)
        except Exception as error:
            unsent.append(f"{type(error).__name__}: {error}")
            result["digest"] = {"ok": False, "error": unsent[-1]}
        if not dry_run:
            failed = [{"key": MAIL_UNSENT, "title": "给本人的邮件没有发出或不完整", "body": "; ".join(unsent)[:500]}] if unsent else []
            note_incidents(failed, checked=lambda key: key == MAIL_UNSENT, at=at)
            result["incidents"] += [inc["key"] for inc in failed]

        if not skip_publish:
            pub = maybe_trigger_publish(logs_dir=logs_dir, dry_run=dry_run, runner=publish_runner)
            result["publish"] = pub
            if pub.get("ran"):
                failed = [] if pub.get("ok") else [{"key": PUBLISH_FAILED, "title": "公开看板发布失败", "body": str(pub.get("error") or "")[:500]}]
                note_incidents(failed, checked=lambda key: key == PUBLISH_FAILED, at=at)

        if not dry_run:  # the scheduler watches this time (EventLoopWatch)
            stamp = mailbus.state_dir() / mailbus.EVENT_LOOP_RUN
            stamp.parent.mkdir(parents=True, exist_ok=True)
            write_json(stamp, {"at": iso()})
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="Lightweight 15-minute OSS factory event loop")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-publish", action="store_true")
    args = parser.parse_args(argv)
    out = run_tick(dry_run=args.dry_run, skip_publish=args.skip_publish)
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())

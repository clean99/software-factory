import hashlib
import platform
import re
import shutil
import subprocess


def send(message, title="OSS factory"):
    """A notice on this machine's desktop and in the log. It is never mailed: see ask_owner."""
    message = str(message).replace('"', "'")[:240]
    if platform.system() == "Darwin":
        script = f'display notification "{message}" with title "{title}" sound name "Glass"'
        subprocess.run(["osascript", "-e", script], check=False)
    elif shutil.which("notify-send"):
        subprocess.run(["notify-send", title, message], check=False)
    print(f"[notify] {title}: {message}")


def ask_owner(what, step, another=False):
    """Put a step that nobody but the owner can take, such as a signature or a login, into the next mail. The same step, known by
    the link in it or else by its words, is asked once a month at most; `another` says that this one differs from the earlier
    step under the same link. A step about a PR that is merged or closed is not asked."""
    from factory.core import mailbus

    try:
        over = mailbus.prs_over(step)
    except (SystemExit, Exception):
        over = False  # unreadable now: the mail looks again before it goes out
    if over:
        return {"ok": True, "queued": False, "pr_over": True}
    link = re.search(r"https?://[\w./?=&%#~:+@-]+", step, re.ASCII)
    words = " ".join(step.split())
    known_by = link[0].rstrip(".,:?") + (" " + words if another else "") if link else words
    return mailbus.ask_owner("step-" + hashlib.sha256(known_by.encode()).hexdigest()[:12], what, step, remind_hours=30 * 24)

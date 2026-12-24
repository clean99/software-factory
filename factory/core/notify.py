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


def ask_owner(what, step):
    """Mail the owner one step that nobody else can take, such as a signature or a login. The same step, known by the link in
    it or else by its words, is mailed once a month at most."""
    from factory.core import mailbus

    link = re.search(r"https?://[^\s)>\]]+", step)
    key = "step-" + hashlib.sha256((link[0] if link else " ".join(step.split())).encode()).hexdigest()[:12]
    return mailbus.ask_owner(key, what, step, cooldown_hours=30 * 24)

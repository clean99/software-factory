import platform
import shutil
import subprocess


def send(message, title="OSS factory", incident_key=None):
    raw_message = str(message)
    message = raw_message.replace('"', "'")[:240]
    if platform.system() == "Darwin":
        script = f'display notification "{message}" with title "{title}" sound name "Glass"'
        subprocess.run(["osascript", "-e", script], check=False)
    elif shutil.which("notify-send"):
        subprocess.run(["notify-send", title, message], check=False)
    try:
        from factory.core import mailbus
        if mailbus.is_configured():
            mailbus.send_alert(incident_key or title, title, raw_message)
    except Exception:
        pass
    print(f"[notify] {title}: {message}")

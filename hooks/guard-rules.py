#!/usr/bin/env python3
"""PreToolUse guard for the file tools: no session edits what decides what the factory may do (owner, 2026-12-27).

The scheduler and the release gate compare the files with the release, whatever wrote them; this says so before the work is lost."""
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent


def main():
    try:
        sys.path.insert(0, str(ROOT))
        from factory.core import rulelock

        data = json.load(sys.stdin)
        target = data["tool_input"].get("file_path") or data["tool_input"]["notebook_path"]
        reason = rulelock.write_refusal([pathlib.Path(data.get("cwd") or ".") / target])
    except (Exception, KeyboardInterrupt, SystemExit) as error:
        reason = f"Cannot validate the file hook: {error}"
    if reason:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": reason}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

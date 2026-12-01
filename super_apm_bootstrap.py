"""Dependency-free, vendorable hook gate; compatible with Python 3.8+."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

RELEASE = "v0.13.0"
SOURCE = "https://github.com/sagos95/super-apm.git"
INSTALL = ("The user approved installing super-apm and Microsoft APM. "
           "Install any missing Microsoft APM using its official platform instructions. "
           "If uv is missing, install it using https://docs.astral.sh/uv/getting-started/installation/. "
           "Run: uv tool install --python 3.11 git+" + SOURCE + "@" + RELEASE + ". "
           "Make the uv tool bin directory available on PATH, run super-apm install in this project, "
           "then ask to restart the agent session. Do not add local dependencies to the shared manifest.")
MISSING = "super-apm or Microsoft APM is missing. Reply 'ставь' (install) to set up the missing tools, or 'пропусти' (skip) to continue without package refresh for this session."


OUTDATED = ("super-apm {have} is older than {need}, the version this project requires. Update it: "
            "uv tool install --force --python 3.11 git+" + SOURCE + "@" + RELEASE)


def version(text):
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(part) for part in match.groups()) if match else None


def wrapper_version(wrapper):
    try:
        return version(subprocess.run([wrapper, "--version"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10).stdout)
    except (OSError, subprocess.SubprocessError):
        return None


def run_outdated(wrapper, args, have):
    """Run an older wrapper's hook and add the update request to its single JSON answer."""
    result = subprocess.run([wrapper, "hook", *args], stdout=subprocess.PIPE, text=True)
    try:
        document = json.loads(result.stdout) if result.stdout.strip() else {}
    except ValueError:
        document = {}
    if not isinstance(document, dict):
        document = {}
    notice = OUTDATED.format(have=".".join(map(str, have)), need=RELEASE)
    document["systemMessage"] = (notice + "\n" + str(document.get("systemMessage", ""))).strip()
    specific = document.get("hookSpecificOutput") if isinstance(document.get("hookSpecificOutput"), dict) else {}
    context = str(specific.get("additionalContext", ""))
    specific.update({"hookEventName": "SessionStart", "additionalContext": (context + "\n" + notice + " Offer this command to the user; run it only after explicit consent, then ask to restart the session.").strip()})
    document["hookSpecificOutput"] = specific
    print(json.dumps(document, ensure_ascii=False))
    return result.returncode


def emit_context(event, text):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}, ensure_ascii=False))


def prompt(root, wrapper=True):
    if wrapper and shutil.which("apm"):
        return 0
    try:
        payload = json.loads(sys.stdin.read(65536) or "{}")
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    session = payload.get("session_id")
    # Missing session IDs must not share a permanent skip across unrelated sessions.
    marker = root / ".apm-local" / (".skip-" + hashlib.sha256(str(session).encode()).hexdigest()[:20]) if session else None
    if marker and marker.is_file():
        return 0
    value = str(payload.get("prompt", "")).strip().strip('.!«»"').strip().casefold()
    if value in {"пропусти", "skip"}:
        if marker:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("skip\n")
            os.chmod(marker, 0o600)
        emit_context("UserPromptSubmit", "The user chose to skip package refresh for this session. Continue their work without repeated setup reminders.")
    elif value in {"ставь", "install", "install apm", "install super-apm"}:
        emit_context("UserPromptSubmit", INSTALL)
    else:
        print(json.dumps({"decision": "block", "reason": MISSING}, ensure_ascii=False))
    return 0


def main(args=None):
    args = list(sys.argv[1:] if args is None else args)
    if not args or args[0] not in {"session-start", "prompt-submit"}:
        return 2
    wrapper = shutil.which("super-apm")
    if wrapper:
        if args[0] == "session-start":
            have = wrapper_version(wrapper)
            if have and have < version(RELEASE):
                return run_outdated(wrapper, args, have)
        return subprocess.run([wrapper, "hook", *args]).returncode
    root = Path.cwd()
    if not (root / "apm.yml").is_file():
        return 0
    if args[0] == "session-start":
        emit_context("SessionStart", MISSING + " Do not install anything without the user's explicit install choice.")
        return 0
    return prompt(root, wrapper=False)


if __name__ == "__main__":
    sys.exit(main())

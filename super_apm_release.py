"""Offer a project the newest super-apm release published at its source.

The background worker asks the source for its release tags once per day. Session start
compares the newest one with the release the project pins in .super-apm/bootstrap.py and,
when the project is behind, offers the update commands once per day. Nothing changes
until the user runs them.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess

import super_apm_bootstrap as bootstrap

DAY = 86400
TAG = re.compile(r"refs/tags/(v\d+\.\d+\.\d+)$")


def latest_release() -> str:
    """The highest vX.Y.Z tag at the source, or "" when the source cannot be reached."""
    try:
        result = subprocess.run(["git", "ls-remote", "--tags", "--refs", bootstrap.SOURCE], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=30, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.SubprocessError):
        return ""
    tags = [match.group(1) for line in result.stdout.splitlines() if (match := TAG.search(line.strip()))]
    return max(tags, key=bootstrap.version, default="") if not result.returncode else ""


def refresh(state: dict, now: float):
    if now - state.get("release_checked_at", 0) < DAY:
        return
    latest = latest_release()
    if latest:
        state.update({"latest_release": latest, "release_checked_at": now})


def project_release(root: Path) -> str:
    gate = root / ".super-apm/bootstrap.py"
    try:
        match = re.search(r'^RELEASE = "(v\d+\.\d+\.\d+)"', gate.read_text(), re.M) if gate.is_file() else None
    except OSError:
        match = None
    return match.group(1) if match else bootstrap.RELEASE


def offer(root: Path, args: list[str], state: dict, now: float) -> dict:
    """Update offer for this session start; records it in `state` so it appears once per day."""
    latest, current = str(state.get("latest_release") or ""), project_release(root)
    if not bootstrap.version(latest) or bootstrap.version(latest) <= bootstrap.version(current):
        return {}
    shown = state.get("release_offered") or {}
    if shown.get("version") == latest and now - shown.get("at", 0) < DAY:
        return {}
    state["release_offered"] = {"version": latest, "at": now}
    steps = (f"uv tool install --force --python 3.11 git+{bootstrap.SOURCE}@{latest}, then "
             f"super-apm hooks install {' '.join(args)}".rstrip() +
             ", and commit .super-apm/bootstrap.py, .claude/settings.json and .codex/hooks.json")
    text = f"super-apm {latest} is available; this project uses {current}. To update the project: {steps}."
    return {"systemMessage": text,
            "additionalContext": text + " Offer this update to the user; run the commands only after explicit consent, then ask to restart the session."}

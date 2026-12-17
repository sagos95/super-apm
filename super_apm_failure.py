"""Name the package that broke an APM run, and refresh the others when APM allows it.

Native APM reports a failure as text and rolls the whole run back. This module keeps a copy of
that text while the user still sees it, matches it to the declared packages and, for a failed
`apm update`, asks APM to update the remaining packages by name. APM's own text never leaves
this module: callers get package names and a short redacted reason.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import subprocess
import threading
from urllib.parse import urlsplit

import super_apm_hidden as hidden

# Each retry runs a full APM update; more broken packages than this wait for the next refresh.
RETRIES = 3
REASON_LIMIT = 200
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
SECRET_NAME = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|API_?KEY|(?:^|_)PAT(?:_|$)", re.I)
TOKENS = re.compile(r"\b(?:gh[a-z]_|github_pat_|glpat-|xox[a-z]-|sk-)[A-Za-z0-9_-]{8,}")
LABELLED = re.compile(r"(?i)\b(authorization|bearer|basic|token|password|secret|api[_-]?key)"
                      r"(\s*[:=]\s*|\s+)(?:(?:bearer|basic)\s+)?\S+")
# Matched against text without whitespace, because APM wraps lines at the terminal width.
REASONS = (
    (r"anotherapmoperationisstillrunning", "another APM operation is still running"),
    (r"subdirectory'[^']*'notfound", "folder not found in the repository"),
    (r"couldnotresolvehost|connectionrefused|timedout|networkisunreachable", "the source cannot be reached"),
    (r"repositorynotfound|repository'[^']*'notfound", "repository not found or access denied"),
    (r"authenticationfailed", "authentication failed"),
    (r"nomatchingtag", "no matching version tag"),
)


@dataclass(frozen=True)
class Package:
    """A declared dependency; `key` compares with hidden.locked_identity()."""
    name: str
    key: str


@dataclass
class Outcome:
    code: int
    packages: dict[str, str] = field(default_factory=dict)  # package name -> reason
    reason: str = ""  # set when no package could be named
    others_updated: bool = False

    def record(self) -> dict:
        return {"packages": self.packages, "reason": self.reason, "others_updated": self.others_updated}


def describe(record: dict) -> str:
    packages = record.get("packages") or {}
    return "; ".join(f"{name}: {reason}" for name, reason in packages.items()) or record.get("reason") or ""


def redact(text: str) -> str:
    """One printable line without credentials, URL parameters or secret environment values."""
    text = ANSI.sub("", text)
    for name, value in os.environ.items():
        if len(value) >= 8 and SECRET_NAME.search(name):
            text = text.replace(value, "***")

    def address(match: re.Match) -> str:
        try:
            parts = urlsplit(match.group())
            return f"{parts.scheme}://{parts.hostname or ''}{parts.path}"
        except ValueError:
            return "***"

    text = re.sub(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\"<>]+", address, text)
    text = re.sub(r"[^\s/@:]+:[^\s/@]+@", "***@", text)
    text = LABELLED.sub(r"\1 ***", text)
    text = TOKENS.sub("***", text)
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())


def squash(text: str) -> str:
    return "".join(text.split()).lower()


def explain(text: str) -> str:
    compact = squash(text)
    for pattern, reason in REASONS:
        if re.search(pattern, compact):
            return reason
    line = redact(text)
    return line if len(line) <= REASON_LIMIT else line[:REASON_LIMIT - 1].rstrip() + "…"


def declared(base: Path, extra: list[str] | None = None) -> list[Package]:
    """Packages of a scope's manifest, plus references named on the command line."""
    manifest = hidden.read_yaml(base / "apm.yml")
    items = list(extra or [])
    for section in ("dependencies", "devDependencies"):
        group = manifest.get(section)
        items += (group.get("apm") if isinstance(group, dict) else None) or []
    result = {}
    for item in items:
        path = ""
        if isinstance(item, dict):
            if isinstance(item.get("git"), str):
                item, path = item["git"], str(item.get("path") or "").strip("/")
            else:
                item = item.get("path")
        if not isinstance(item, str) or not item.strip():
            continue
        item = item.strip()
        if item.startswith((".", "/", "~")):
            key = item.lower()
        else:
            key = hidden.identity(item) + (f"/{path.lower()}" if path else "")
        result.setdefault(key, Package(redact(key), key))
    return list(result.values())


def locked(base: Path) -> dict[str, str]:
    """Identity of every direct locked package -> the exact name `apm update` accepts."""
    result = {}
    for dependency in hidden.direct(hidden.read_yaml(base / "apm.lock.yaml")):
        if dependency.get("source") == "local":
            if isinstance(name := dependency.get("local_path"), str):
                result[name.lower()] = name
            continue
        name = "/".join(filter(None, (dependency.get("repo_url"), dependency.get("virtual_path"))))
        host = str(dependency.get("host") or "github.com").lower()
        if name:
            result[hidden.locked_identity(dependency)] = name if host == "github.com" else f"{host}/{name}"
    return result


def belongs(package: Package, name: str, message: str) -> bool:
    """Whether an entry of APM's failure summary is about this package."""
    name = squash(name).removeprefix("github.com/")
    if name == package.key:
        return True
    # APM may show a folder of a repository only as <repository>-<last folder>.
    parts = package.key.split("/")
    return len(parts) > 2 and name == f"{parts[1]}-{parts[-1]}" and "/".join(parts[:2]) in squash(message)


def diagnose(text: str, packages: list[Package]) -> Outcome:
    """Find the failed packages in APM 0.32 output; keep only a reason when none is recognised."""
    flat = " ".join(ANSI.sub("", text).split())
    found: dict[str, str] = {}
    entries = []
    for section in re.findall(r"\[x\] \d+ packages? failed: (.*?)(?= \[[x!i*>]\] | One or more direct|$)", flat):
        entries += [entry.partition(" -- ")[::2] for entry in re.split(r"(?:^| )\+- ", section) if entry.strip()]
    entries += re.findall(r"\[x\] (\S+/\S+) -- (.+?)(?= \[[x!i*>]\] |$)", flat)
    for name, message in entries:
        names = [package.name for package in packages if belongs(package, name, message)]
        for known in names or [redact(name)]:
            found.setdefault(known, explain(message))
    if not entries:
        # An inaccessible repository aborts APM before it writes a summary.
        match = re.search(r"(?:clone repository|download dependency|download package) '?([\w.-]+(?:/[\w.-]+)+)", flat)
        if match:
            repository = match.group(1).lower().removeprefix("github.com/").removesuffix(".git")
            reason = explain(flat[match.start():])
            found = {p.name: reason for p in packages if p.key == repository or p.key.startswith(repository + "/")}
    if found:
        return Outcome(1, found)
    marker = max(flat.rfind("[x] "), flat.rfind("Error"))
    return Outcome(1, reason=explain(flat[marker:]) if marker >= 0 else "")


def relay(reader: int, target: int | None, chunks: list[bytes]) -> None:
    while True:
        try:
            chunk = os.read(reader, 65536)
        except OSError:  # Linux reports a closed pseudo-terminal as an error.
            break
        if not chunk:
            break
        chunks.append(chunk)
        view = memoryview(chunk if target is not None else b"")
        while view:
            view = view[os.write(target, view):]
    os.close(reader)


def terminal(like: int) -> tuple[int, int]:
    import fcntl
    import pty
    import termios
    reader, writer = pty.openpty()
    fcntl.ioctl(writer, termios.TIOCSWINSZ, fcntl.ioctl(like, termios.TIOCGWINSZ, b"\0" * 8))
    return reader, writer


def run(command: list[str], cwd: Path, quiet: bool, captured: list[str]) -> int:
    """Run APM, showing its output as before and appending a copy to `captured`.

    APM asks questions and trusts executables only on a terminal, so a terminal is replaced by a
    pseudo-terminal of the same size. Windows has none here: the output stays uncaptured.
    """
    interactive = not quiet and os.isatty(1) and os.isatty(2)
    if interactive and os.name == "nt":
        return subprocess.run(command, cwd=cwd).returncode
    env = {**os.environ, "COLUMNS": "1000"} if quiet else None
    if interactive:
        channels = [(*terminal(1), 1)]
    else:
        channels = [(*os.pipe(), 1), (*os.pipe(), 2)]
    buffers: list[list[bytes]] = [[] for _ in channels]
    try:
        process = subprocess.Popen(command, cwd=cwd, stdout=channels[0][1], stderr=channels[-1][1], env=env)
    except BaseException:
        for reader, _, _ in channels:
            os.close(reader)
        raise
    finally:
        for _, writer, _ in channels:
            os.close(writer)
    threads = [threading.Thread(target=relay, args=(reader, None if quiet else target, buffer), daemon=True)
               for (reader, _, target), buffer in zip(channels, buffers)]
    for thread in threads:
        thread.start()
    try:
        process.wait()
    except BaseException:
        process.kill()
        process.wait()
        raise
    for thread in threads:
        # A helper left behind by Git may keep the stream open; its output is not needed.
        thread.join(timeout=5)
    captured.append("\n".join(b"".join(buffer).decode(errors="replace") for buffer in buffers))
    return process.returncode


def deploy(native: Callable[[list[str], list[str]], int], base: Path, args: list[str], named: list[str]) -> Outcome:
    """Run install or update; after a failed full update, update the healthy packages by name.

    Naming packages is APM's own way to leave the rest at their locked version, so its rollback
    stays in charge. It works only while every failed package has a lock entry to stay at.
    """
    captured: list[str] = []
    code = native(args, captured)
    if not code:
        return Outcome(0)
    packages = declared(base, named)
    outcome = diagnose("\n".join(captured), packages)
    outcome.code = code
    if args[0] != "update" or named or not {"--yes", "-y"} & set(args):
        return outcome
    keys = {package.name: package.key for package in packages}
    pins = locked(base)
    for _ in range(RETRIES):
        failed = {keys.get(name) for name in outcome.packages}
        rest = [name for key, name in pins.items() if key in keys.values() and key not in failed]
        if not failed or not failed <= set(pins) or not rest:
            break
        print(f"[super-apm] updating the other {len(rest)} package(s) without {', '.join(outcome.packages)}", flush=True)
        captured = []
        if not native(["update", *rest, *args[1:]], captured):
            outcome.others_updated = True
            break
        again = diagnose("\n".join(captured), packages).packages
        if not set(again) - set(outcome.packages):
            break
        outcome.packages = {**again, **outcome.packages}
    return outcome

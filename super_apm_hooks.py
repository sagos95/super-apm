"""Portable hook installation and quiet, per-scope background refresh."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

from super_apm_mcp import write_private

HOOK_MARKER = "super-apm hook"
BOOTSTRAP_MARKER = "super-apm bootstrap"
STATE = "super-apm-hook.json"


class HookError(Exception):
    pass


@contextlib.contextmanager
def file_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            if path.stat().st_size == 0:
                handle.write(b"0"); handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0); msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


@contextlib.contextmanager
def operation_lock(root: Path):
    import super_apm as app
    app.update_ignore(root, list(app.receipt(root)))
    lock = root / ".super-apm-operation.lock"
    if lock.is_symlink() or app.tracked(root, lock):
        raise HookError("Unsafe operation-lock path")
    with file_lock(lock):
        yield


def read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text())
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except (OSError, ValueError):
        raise HookError(f"Cannot read hook metadata: {path.name}") from None


def is_managed(handler: dict) -> bool:
    return any(isinstance(value := handler.get(field), str) and ("apm-hooks" in value or HOOK_MARKER in value or BOOTSTRAP_MARKER in value) for field in ("command", "commandWindows"))


def bootstrap_commands(verb: str, arguments: str):
    # Resolve the project at execution time, including when the client starts in a subdirectory.
    # The vendored gate runs first so it can compare the installed wrapper with the project's release.
    shell = ("# super-apm bootstrap\n"
             'R="${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd)}"\n'
             'cd "$R" || exit 1\n'
             'export PATH="$PATH:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin"\n'
             'if [ -f .super-apm/bootstrap.py ]; then for p in python3 python; do\n'
             '  if command -v "$p" >/dev/null 2>&1 && "$p" -c "import sys;sys.exit(sys.version_info < (3,8))" 2>/dev/null; then exec "$p" .super-apm/bootstrap.py ' + verb + arguments + '; fi\n'
             'done; fi\n'
             'if command -v super-apm >/dev/null 2>&1; then exec super-apm hook ' + verb + arguments + '; fi\n'
             "printf '%s\\n' '" + json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart" if verb == "session-start" else "UserPromptSubmit", "additionalContext": "Package refresh is unavailable: super-apm and Python 3.8+ are missing. Ask the user to choose install or skip; if they explicitly choose install, set up uv, super-apm and Microsoft APM using official instructions, then run super-apm install. Otherwise continue without refresh. Do not install tools without consent."}}) + "'\n")
    ps = ("# super-apm bootstrap\n"
          "$r = $env:CLAUDE_PROJECT_DIR; if (-not $r) { $r = git rev-parse --show-toplevel 2>$null }; if ($r) { Set-Location $r }\n"
          "$env:PATH = $env:PATH + [IO.Path]::PathSeparator + (Join-Path $HOME '.local/bin')\n"
          "if (Test-Path .super-apm/bootstrap.py) { foreach ($p in @('python3','python','py')) { if (Get-Command $p -ErrorAction SilentlyContinue) { & $p -c 'import sys;sys.exit(sys.version_info < (3,8))' 2>$null; if ($LASTEXITCODE -eq 0) { & $p .super-apm/bootstrap.py " + verb + arguments + "; exit $LASTEXITCODE } } } }\n"
          "if (Get-Command super-apm -ErrorAction SilentlyContinue) { & super-apm hook " + verb + arguments + "; exit $LASTEXITCODE }\n"
          "'" + json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart" if verb == "session-start" else "UserPromptSubmit", "additionalContext": "Package refresh is unavailable: super-apm and Python 3.8+ are missing. Ask for install or skip. Only after explicit install consent, install uv, super-apm and Microsoft APM using official instructions, then run super-apm install. Otherwise continue without refresh."}}) + "'\n")
    import base64
    windows = "powershell -NoProfile -ExecutionPolicy Bypass -EncodedCommand " + base64.b64encode(ps.encode("utf-16-le")).decode()
    polyglot = "echo `# <#` >/dev/null\n" + shell + "exit 0\n#> > $null\n" + ps
    return shell, windows, polyglot


def install(root: Path, policy: str, global_updates: bool, pre_shared: str | None = None):
    import super_apm as app
    if policy not in {"daily", "pinned"}:
        raise HookError("Unknown shared update policy")
    if pre_shared and (not re.fullmatch(r"[a-zA-Z0-9_./-]+", pre_shared) or not (root / pre_shared).resolve().is_relative_to(root.resolve()) or not (root / pre_shared).is_file()):
        raise HookError("The shared pre-step must be a project-relative existing script")
    arguments = f" --shared-policy {policy}" + (" --global-updates" if global_updates else "")
    if pre_shared:
        arguments += f" --pre-shared {pre_shared}"
    changes = []
    for relative in (".claude/settings.json", ".codex/hooks.json"):
        path = root / relative
        document = read_json(path)
        hooks = document.setdefault("hooks", {})
        if not isinstance(hooks, dict):
            raise HookError("Invalid hook event map")
        for event, verb in (("SessionStart", "session-start"), ("UserPromptSubmit", "prompt-submit")):
            kept = []
            for group in hooks.get(event, []):
                handlers = [h for h in group.get("hooks", []) if not is_managed(h)]
                if handlers:
                    kept.append({**group, "hooks": handlers})
            shell, windows, polyglot = bootstrap_commands(verb, arguments if verb == "session-start" else "")
            handler = {"type": "command", "command": shell if relative.startswith(".codex/") else polyglot, "timeout": 20}
            if relative.startswith(".codex/"):
                handler["commandWindows"] = windows
            kept.append({"hooks": [handler]})
            hooks[event] = kept
        content = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
        if not path.exists() or path.read_text() != content:
            changes.append((path, content))
    source = Path(__file__).with_name("super_apm_bootstrap.py").read_text()
    bootstrap = root / ".super-apm/bootstrap.py"
    if bootstrap.is_symlink() or bootstrap.parent.is_symlink():
        raise HookError("Unsafe bootstrap path")
    if bootstrap.exists() and not bootstrap.read_text().startswith('"""Dependency-free, vendorable hook gate;'):
        raise HookError("The bootstrap destination contains a foreign file")
    if not bootstrap.exists() or bootstrap.read_text() != source:
        changes.append((bootstrap, source))
    app.update_ignore(root, list(app.receipt(root)))
    backup = root / app.LOCAL / "hook-backups" / str(time.time_ns())
    for path, content in changes:
        if path.exists():
            target = backup / path.relative_to(root)
            write_private(target, path.read_text())
        write_private(path, content)
    print(f"[super-apm] updated {len(changes)} hook configs; shared={policy}, local=daily", flush=True)
    strip_private(root)
    return len(changes)


SHARED_CONFIGS = (".claude/settings.json", ".codex/hooks.json")
# Git-ignored per-machine configs: Claude Code merges settings.local.json, Codex reads inline [hooks] tables.
PRIVATE_CONFIGS = (".claude/settings.local.json", ".codex/config.toml")
REFRESH_EVENTS = (("SessionStart", "session-start"), ("UserPromptSubmit", "prompt-submit"))


def read_config(path: Path):
    import super_apm_mcp as mcp
    try:
        return mcp.read_config(path)
    except mcp.MCPError:
        raise HookError(f"Cannot parse hook configuration: {path.name}") from None


def has_refresh(path: Path) -> bool:
    if not path.is_file():
        return False
    events = read_config(path).get("hooks") or {}
    return hasattr(events, "items") and any(
        is_managed(handler)
        for groups in events.values() for group in (groups or []) if hasattr(group, "get")
        for handler in (group.get("hooks") or []) if hasattr(handler, "get"))


def private_paths(root: Path) -> list[str]:
    found = []
    for relative in PRIVATE_CONFIGS:
        with contextlib.suppress(HookError):
            if has_refresh(root / relative):
                found.append(relative)
    return found


def private_destination(root: Path, relative: str) -> Path:
    import super_apm_mcp as mcp
    path = root / relative
    if path.is_symlink() or path.parent.is_symlink() or not path.parent.resolve().is_relative_to(root.resolve()):
        raise HookError(f"Unsafe hook configuration destination: {relative}")
    if mcp.tracked(root, path):
        raise HookError(f"Package refresh needs a Git-ignored config; tracked file: {relative}")
    return path


def write_config(path: Path, document):
    import tomlkit
    write_private(path, tomlkit.dumps(document) if path.suffix == ".toml" else json.dumps(document, ensure_ascii=False, indent=2) + "\n")


def install_private(root: Path) -> None:
    """Add the refresh hook to the Git-ignored configs of a project without shared hooks."""
    import tomlkit
    import super_apm as app
    planned = []
    for relative in PRIVATE_CONFIGS:
        path = private_destination(root, relative)
        document = read_config(path)
        events = document.get("hooks")
        if events is None:
            events = tomlkit.table() if path.suffix == ".toml" else {}
            document["hooks"] = events
        elif not hasattr(events, "items"):
            raise HookError(f"Invalid hook map: {relative}")
        for event, verb in REFRESH_EVENTS:
            shell, windows, polyglot = bootstrap_commands(verb, " --shared-policy daily" if verb == "session-start" else "")
            if path.suffix == ".toml":
                handlers = tomlkit.aot()
                handlers.append(tomlkit.item({"type": "command", "command": shell, "commandWindows": windows, "timeout": 20}))
                group = tomlkit.table()
                group.add("hooks", handlers)
                if event not in events:
                    events.add(event, tomlkit.aot())
                events[event].append(group)
            else:
                events.setdefault(event, []).append({"hooks": [{"type": "command", "command": polyglot, "timeout": 20}]})
        planned.append((path, document))
    # Both configs are parsed and checked before either is written.
    for path, document in planned:
        write_config(path, document)
    app.update_ignore(root, list(app.receipt(root)))


def strip_private(root: Path) -> None:
    """Drop refresh hooks from Git-ignored configs once the shared configs carry them."""
    for relative in PRIVATE_CONFIGS:
        path = root / relative
        if path.is_symlink() or not has_refresh(path):
            continue
        document = read_config(path)
        events = document["hooks"]
        for event in list(events):
            groups = events[event]
            for group in list(groups):
                kept = [handler for handler in group.get("hooks", []) if not is_managed(handler)]
                if len(kept) == len(group.get("hooks", [])):
                    continue
                if kept:
                    group["hooks"] = kept
                else:
                    groups.remove(group)
            if not groups:
                del events[event]
        if not events:
            del document["hooks"]
        write_config(path, document)


def ensure(root: Path) -> None:
    """Turn on the daily package refresh after an install, unless a hook already does it.

    A project with a shared manifest gets the hook in its tracked configs, as `hooks install` writes
    them, so the whole team refreshes. A local-only project gets it in Git-ignored configs, which
    change nothing for other people. An existing refresh hook stays as it is, so a pinned policy
    stays pinned.
    """
    if any(has_refresh(root / relative) for relative in SHARED_CONFIGS):
        return
    if (root / "apm.yml").is_file():
        install(root, "daily", False)
        print("[super-apm] daily package refresh enabled; commit .super-apm/bootstrap.py, .claude/settings.json "
              "and .codex/hooks.json so the team gets it", flush=True)
        return
    if any(has_refresh(root / relative) for relative in PRIVATE_CONFIGS):
        return
    install_private(root)
    print("[super-apm] daily package refresh enabled in .claude/settings.local.json and .codex/config.toml", flush=True)


def alive(pid) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        if os.name == "nt":
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                return bool(ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def parse_policy(args: list[str], worker=False):
    parser = argparse.ArgumentParser(prog="super-apm hook")
    parser.add_argument("--shared-policy", choices=("daily", "pinned"), default="daily")
    parser.add_argument("--global-updates", action="store_true")
    parser.add_argument("--pre-shared")
    if worker:
        parser.add_argument("--project", type=Path, required=True)
    return parser.parse_args(args)


def read_payload() -> dict:
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    try:
        payload = json.loads(sys.stdin.read(65536) or "{}")
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def review_output(root: Path, payload: dict, every: bool) -> dict:
    """Reviewed-version notice for a hook; a broken manifest is reported, never fatal."""
    import super_apm as app
    import super_apm_review as review
    try:
        rows = review.unseen(root, root / app.LOCAL, payload, every)
    except Exception as error:
        # The lock may be mid-rewrite by the background refresh; the next session start reports a real fault.
        if not every:
            return {}
        message = str(error) if isinstance(error, review.ReviewError) else type(error).__name__
        return {"systemMessage": f"super-apm: cannot check reviewed package versions: {message}"}
    return review.notice(rows) if rows else {}


def emit(event: str, outputs: list[dict]):
    text = "\n".join(output["systemMessage"] for output in outputs if output.get("systemMessage"))
    context = "\n".join(output["additionalContext"] for output in outputs if output.get("additionalContext"))
    document = {"systemMessage": text} if text else {}
    if context:
        document["hookSpecificOutput"] = {"hookEventName": event, "additionalContext": context}
    if document:
        print(json.dumps(document, ensure_ascii=False), flush=True)


def schedule(root: Path, args: list[str], payload: dict | None = None) -> int:
    import super_apm as app
    parse_policy(args)
    app.update_ignore(root, list(app.receipt(root)))
    outputs = launch(root, args)
    emit("SessionStart", [*outputs, review_output(root, payload or {}, every=True)])
    return 0


def failures(state: dict) -> dict[str, dict]:
    """Recorded failure of each scope; state written by an older release has none."""
    value = state.get("failures")
    return value if isinstance(value, dict) else {}


def failure_line(scope: str, record: dict) -> str:
    import super_apm_failure as failure
    detail = failure.describe(record) or "unknown reason; run super-apm install to see it"
    return f"{scope} packages not refreshed: {detail}" + ("; the others were updated" if record.get("others_updated") else "")


def settle(root: Path, state: dict, scope: str, command: str, outcome) -> None:
    """Keep a scope's failure on record until a run proves it gone.

    After a partial update the next runs only install from the lock. They succeed while the broken
    package stays at its old version, so the record goes when an update succeeds or the package
    leaves the manifest.
    """
    import super_apm as app
    import super_apm_failure as failure
    recorded = state["failures"] = failures(state)
    if outcome.code:
        recorded[scope] = outcome.record()
    elif scope in recorded:
        record = recorded.pop(scope)
        if command != "update" and record.get("others_updated"):
            names = {package.name for package in failure.declared(root if scope == "shared" else root / app.LOCAL)}
            packages = {name: reason for name, reason in record["packages"].items() if name in names}
            if packages:
                recorded[scope] = {**record, "packages": packages}


def clear_failure(root: Path, scope: str, command: str) -> None:
    """Drop the background refresh's failure that a manual run has fixed."""
    import super_apm as app
    import super_apm_failure as failure
    path = root / app.LOCAL / STATE
    if not path.is_file():
        return
    with file_lock(path.with_name(".hook-launch.lock")):
        state = read_json(path)
        if scope in failures(state):
            settle(root, state, scope, command, failure.Outcome(0))
            write_private(path, json.dumps(state, indent=2) + "\n")


def failure_notice(state: dict) -> dict:
    results = state.get("results") if isinstance(state.get("results"), dict) else {}
    lines = [failure_line(scope, record) for scope, record in failures(state).items() if results.get(scope)]
    detail = f" {'. '.join(lines)}." if lines else ""
    return {"systemMessage": f"super-apm: the previous background package refresh failed.{detail} "
                             "Run super-apm status and retry super-apm install in this project."}


def launch(root: Path, args: list[str]) -> list[dict]:
    """Start the background refresh; return the notices its recorded state calls for."""
    import super_apm as app
    import super_apm_release as release
    local = root / app.LOCAL
    outputs = []
    with file_lock(local / ".hook-launch.lock"):
        state = read_json(local / STATE)
        if state.get("status") == "failed" and state.get("notified_at") != state.get("finished_at"):
            outputs.append(failure_notice(state))
            state["notified_at"] = state.get("finished_at")
        offered = release.offer(root, args, state, time.time())
        if offered:
            outputs.append(offered)
        write_private(local / STATE, json.dumps(state, indent=2) + "\n")
        if alive(state.get("pid")) and time.time() - state.get("started_at", 0) < 3600:
            return outputs
        if time.time() - state.get("started_at", 0) < 3:
            return outputs
        logfile = local / "super-apm-hook.log"
        logfile.parent.mkdir(exist_ok=True)
        with logfile.open("ab") as output:
            os.chmod(logfile, 0o600)
            process = subprocess.Popen([sys.executable, "-m", "super_apm", "hook-worker", "--project", str(root), *args], cwd=root, stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True, env={**os.environ, "SUPER_APM_QUIET": "1"})
        state.update({"pid": process.pid, "started_at": time.time(), "status": "running"})
        write_private(local / STATE, json.dumps(state, indent=2) + "\n")
    return outputs


def refresh_scope(root: Path, scope: str, options, state: dict) -> int:
    """Refresh one scope; hidden dependencies follow even when APM could not finish."""
    import super_apm as app
    import super_apm_failure as failure
    local = root / app.LOCAL
    due = time.time() - state.get(f"{scope}_updated_at", 0) >= 86400
    command = "update" if due and not (scope == "shared" and options.shared_policy == "pinned") else "install"
    try:
        outcome = failure.Outcome(0)
        if scope == "shared" and options.pre_shared:
            script = (root / options.pre_shared).resolve()
            if not script.is_relative_to(root) or not script.is_file():
                raise HookError("Invalid shared pre-step")
            if code := subprocess.run([sys.executable, str(script)], cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
                outcome = failure.Outcome(code, reason="the --pre-shared script failed")
        if not outcome.code:
            outcome = app.deploy(root, scope, [command] + (["--yes"] if command == "update" else []))
    except Exception as error:
        # Exception text may contain runtime configuration. Record its type only.
        state[f"{scope}_error_type"] = type(error).__name__
        outcome = failure.Outcome(1, reason=type(error).__name__)
    settle(root, state, scope, command, outcome)
    if outcome.code:
        print(f"[super-apm] {failure_line(scope, outcome.record())}", flush=True)
    refreshed = not outcome.code or outcome.others_updated
    code = outcome.code
    try:
        if not outcome.code and (local / "apm.yml").exists():
            app.sync(root)
        # A run that updated nothing is retried every session; it must not re-resolve hidden dependencies each time.
        app.reconcile_hidden(root, scope, command == "update" and refreshed, keep_missing=bool(outcome.code))
    except Exception as error:
        state[f"{scope}_error_type"] = type(error).__name__
        code, refreshed = code or 1, False
    if refreshed and command == "update":
        state[f"{scope}_updated_at"] = time.time()
    return code


def worker(args: list[str]) -> int:
    import super_apm as app
    options = parse_policy(args, worker=True)
    root = options.project.resolve()
    local = root / app.LOCAL
    with file_lock(local / ".hook-launch.lock"):
        state = read_json(local / STATE)
        state.update({"pid": os.getpid(), "status": "running"})
        write_private(local / STATE, json.dumps(state, indent=2) + "\n")
    result = {}
    try:
        import super_apm_release as release
        release.refresh(state, time.time())
        with operation_lock(root):
            # A manual run may have fixed a recorded failure while this worker waited for the lock.
            state["failures"] = failures(read_json(local / STATE))
            # Refresh owner-only snapshots first, so the shared install deploys the new version.
            import super_apm_upstream as upstream
            if upstream.load(root):
                try:
                    upstream.sync(root, app.trash)
                    result["upstream"] = 0
                except Exception as error:
                    result["upstream"] = 1
                    state["upstream_error_type"] = type(error).__name__
            for scope, directory in (("shared", root), ("local", local)):
                if not (directory / "apm.yml").is_file():
                    continue
                result[scope] = refresh_scope(root, scope, options, state)
            if options.global_updates and (Path.home() / ".apm/apm.yml").is_file():
                global_root = Path.home() / ".apm"
                with file_lock(global_root / ".super-apm-update.lock"):
                    stamp = global_root / ".last-update"
                    if not stamp.exists() or time.time() - stamp.stat().st_mtime >= 86400:
                        executable = os.environ.get("SUPER_APM_EXECUTABLE") or shutil.which("apm")
                        code = subprocess.run([executable, "update", "-g", "--yes"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode if executable else 1
                        if not code:
                            try:
                                app.reconcile_global(True)
                            except Exception as error:
                                code = 1
                                state["global_error_type"] = type(error).__name__
                        result["global"] = code
                        if not code:
                            stamp.touch()
    except Exception as error:
        result["worker"] = 1
        # Exception text may contain runtime configuration. Record its type only.
        state["error_type"] = type(error).__name__
    state.update({"pid": None, "finished_at": time.time(), "status": "ok" if not any(result.values()) else "failed", "results": result})
    write_private(local / STATE, json.dumps(state, indent=2) + "\n")
    print(f"[super-apm] hook finished: {state['status']}", flush=True)
    return 1 if any(result.values()) else 0


def prompt(root: Path) -> int:
    import super_apm_bootstrap as bootstrap
    if not shutil.which("apm"):
        return bootstrap.prompt(root)
    # A background refresh may land mid-session; report only versions this session has not seen.
    emit("UserPromptSubmit", [review_output(root, read_payload(), every=False)])
    return 0


def entry(root: Path, args: list[str]) -> int:
    if not args:
        raise HookError("A hook event is required")
    if args[0] == "session-start":
        if not shutil.which("apm"):
            import super_apm_bootstrap as bootstrap
            bootstrap.emit_context("SessionStart", bootstrap.MISSING)
            return 0
        return schedule(root, args[1:], read_payload())
    if args[0] == "prompt-submit":
        return prompt(root)
    raise HookError("Unknown hook event")

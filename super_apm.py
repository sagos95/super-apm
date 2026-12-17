"""Delegate dependency management to APM and expose project-local skills safely."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from urllib.parse import urlsplit

import yaml

import super_apm_mcp as mcp
import super_apm_local_hooks as localhooks
import super_apm_upstream as upstream
import super_apm_hooks as hooks
import super_apm_audit as audit
import super_apm_hidden as hidden
import super_apm_review as review
import super_apm_bootstrap as bootstrap
import super_apm_failure as failure
import contextlib

LOCAL = ".apm-local"
RECEIPT = "super-apm-links.json"
START = "# BEGIN super-apm local (managed)"
END = "# END super-apm local (managed)"
HELP = """super-apm — shared + local APM skills and MCP servers

  super-apm install                  Install both configured scopes
  super-apm install PACKAGE          Add a shared dependency
  super-apm install PACKAGE --local  Add a Git-ignored local dependency
      --no-hooks                    Do not add the daily refresh hook (also SUPER_APM_NO_HOOKS=1)
  super-apm update [PACKAGE...]      Update both scopes, or route named packages
  super-apm list                     List shared and local dependencies
  super-apm audit                    Audit both installations
  super-apm sync                     Reconcile local skill links and .gitignore
  super-apm hidden [-g]              Materialize hidden dependencies declared by packages
  super-apm status                   Show scopes and local link health
  super-apm hooks install            Install Claude/Codex session hooks
      --shared-policy daily|pinned   Shared updates daily, or preserve pins
      --global-updates              Also update global APM daily
      --pre-shared SCRIPT.py        Run a project script before shared install
  super-apm review                   Show shared packages whose installed version is not reviewed
  super-apm review approve PACKAGE...|--all
                                     Record the installed version as reviewed
  super-apm review trust PATTERN...  Never report packages matching PATTERN, such as 'my-org/*'
  super-apm review init [--trust PATTERN...]
                                     Record every installed version as reviewed at once
  super-apm migrate-local            Move the legacy .git/apm-personal installation
  super-apm upstream add PATH --source SRC --subpath DIR [--ref REF]
                                     Keep tracked PATH as a snapshot of SRC:DIR; the source
                                     is recorded only in .git/super-apm, shared by worktrees
  super-apm upstream sync [--dry-run]  Refresh snapshots from their committed upstreams
  super-apm upstream list|remove PATH  Show or forget upstreams (snapshots stay)

Use --shared or --local to select one scope. Native APM options are forwarded.
Local scope supports Claude/Codex skills, project-local MCP servers and hooks. APM keeps separate manifests and lockfiles.
Hidden dependencies follow install/update and land in the Git-ignored .apm-hidden/
(~/.apm/.apm-hidden/ for -g). No Git commit or push.
"""


class Error(Exception):
    pass


def read_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        value = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError):
        raise Error(f"Cannot parse YAML: {path.name}") from None
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise Error(f"Expected a YAML mapping: {path.name}")
    return value


def git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if result.returncode:
        raise Error("Git could not inspect this project")
    return result.stdout.strip()


def project_root(cwd: Path) -> Path:
    return Path(git(cwd, "rev-parse", "--show-toplevel")).resolve()


def tracked(root: Path, path: Path) -> bool:
    return bool(git(root, "ls-files", "--", str(path.relative_to(root))))


def trash(path: Path) -> None:
    if Path("/usr/bin/trash").is_file():
        subprocess.run(["/usr/bin/trash", str(path)], check=True)
        return
    destination = Path.home() / ".Trash"
    if not destination.is_dir():
        raise Error("macOS Trash is unavailable; nothing will be permanently deleted")
    shutil.move(str(path), str(destination / f"{path.name}-{uuid.uuid4().hex}"))


def link_text(path: Path, target: Path) -> str:
    # Relative to the physical folder: agent folders often alias .claude/skills and .agents/skills to one skills/.
    return os.path.relpath(target, path.parent.resolve())


def owned_link(path: Path, target: Path) -> bool:
    # Older releases wrote the link relative to the aliased folder; it is still ours, so it can be repaired.
    return path.is_symlink() and os.readlink(path) in {link_text(path, target), os.path.relpath(target, path.parent)}


def place(root: Path, name: str) -> Path:
    """Where a link name lands once folder aliases are resolved."""
    return (root / name).parent.resolve() / Path(name).name


def unique_places(root: Path, sources: dict[str, Path]) -> dict[str, Path]:
    """One link per physical place; .agents comes first, so it wins when .claude/skills aliases it."""
    result, seen = {}, set()
    for name, source in sources.items():
        if place(root, name) not in seen:
            seen.add(place(root, name))
            result[name] = source
    return result


def update_ignore(root: Path, paths: list[str]) -> None:
    paths = [*paths, *mcp.private_paths(root), *localhooks.private_paths(root), *hooks.private_paths(root), *hidden.private_paths(root)]
    path = root / ".gitignore"
    source = path.read_text() if path.exists() else ""
    if source.count(START) != source.count(END) or source.count(START) > 1:
        raise Error("Malformed super-apm block in .gitignore")
    block = START + "\n" + "\n".join(sorted({f"/{LOCAL}/", "/.apm-local-stage-*/", "/.super-apm-operation.lock", *('/' + p for p in paths)})) + "\n" + END
    if START in source:
        start = source.index(START)
        finish = source.index(END, start) + len(END)
        result = source[:start] + block + source[finish:]
    else:
        result = source + ("" if not source or source.endswith("\n") else "\n") + "\n" + block + "\n"
    if result != source:
        path.write_text(result)


def shared_names(root: Path) -> set[str]:
    names = set()
    for dependency in read_yaml(root / "apm.lock.yaml").get("dependencies", []):
        if dependency.get("name"):
            names.add(dependency["name"])
        for path in dependency.get("deployed_file_hashes", {}):
            parts = Path(path).parts
            if len(parts) >= 3 and parts[:2] in ((".agents", "skills"), (".claude", "skills")):
                names.add(parts[2])
    return names


def local_sources(root: Path) -> dict[str, Path]:
    local = root / LOCAL
    manifest = read_yaml(local / "apm.yml")
    if manifest.get("dependencies", {}).get("lsp"):
        raise Error("Local LSP configuration merging is not implemented")
    result = {}
    for client in (".agents", ".claude"):
        folder = local / client / "skills"
        for source in sorted(folder.iterdir()) if folder.is_dir() else []:
            if not (source / "SKILL.md").is_file():
                continue
            if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", source.name):
                raise Error("Unsafe local skill folder name")
            if not source.resolve().is_relative_to(local.resolve()):
                raise Error("A local source escapes its installation")
            result[f"{client}/skills/{source.name}"] = source
    # Rendering other files locally would not activate them in the project.
    allowed = {
        ".agents": {"skills"},
        ".claude": {"skills", "settings.json", "hooks", "apm-hooks.json"},
        ".codex": {"config.toml", "hooks.json", "hooks", "apm-hooks.json"},
    }
    for client, names in allowed.items():
        folder = local / client
        for item in folder.iterdir() if folder.is_dir() else []:
            # An empty folder exposes nothing; Claude Code leaves .cc-writes behind in any project it opens.
            if item.name not in names and not (item.is_dir() and not item.is_symlink() and not any(item.iterdir())):
                raise Error(f"Unsupported local APM output: {client}/{item.name}; only skills, MCP and hooks are exposed")
    return result


def receipt(root: Path) -> dict[str, str]:
    path = root / LOCAL / RECEIPT
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        raise Error("Cannot read the local link receipt") from None
    if not isinstance(value, dict):
        raise Error("Invalid local link receipt")
    for name, target in value.items():
        if not isinstance(name, str) or not isinstance(target, str):
            raise Error("Invalid local link receipt")
        parts = Path(name).parts
        if len(parts) != 3 or parts[:2] not in ((".agents", "skills"), (".claude", "skills")):
            raise Error("Invalid local link path")
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", parts[2]):
            raise Error("Invalid local skill name")
        if target != f"{LOCAL}/{name}":
            raise Error("Invalid local link target")
    return value


def sync(root: Path, allow_shared_conflicts: bool = False) -> int:
    local = root / LOCAL
    if not (local / "apm.yml").exists():
        return 0
    if local.is_symlink() or tracked(root, local):
        raise Error("The local installation must be an untracked real directory")
    os.chmod(local, 0o700)
    desired = unique_places(root, local_sources(root))
    places = {place(root, name) for name in desired}
    previous = receipt(root)
    # A recorded alias of a link that is kept is the same file on disk: neither checked nor removed.
    aliases = {name for name in previous if name not in desired and place(root, name) in places}
    reserved = shared_names(root)
    # Check the entire plan before changing any project links.
    for name in (set(desired) | set(previous)) - aliases:
        path = root / name
        if not path.parent.resolve().is_relative_to(root.resolve()):
            raise Error(f"Skill destination escapes the project: {name}")
        if tracked(root, path):
            raise Error(f"A tracked skill conflicts with local scope: {name}")
        if name in desired and Path(name).name in reserved and not allow_shared_conflicts:
            raise Error(f"A shared package also owns this skill: {name}; select one scope")
        if path.exists() or path.is_symlink():
            ours = name in previous and owned_link(path, root / previous[name])
            ours = ours or any(owned_link(path, root / previous[alias]) for alias in aliases if place(root, alias) == place(root, name))
            if not ours and not (name in desired and owned_link(path, desired[name])):
                raise Error(f"An existing file or foreign link conflicts with local scope: {name}")
    mcp_plan = mcp.prepare(root)
    hook_plan = localhooks.prepare(root)
    update_ignore(root, sorted(desired) + mcp_plan[2] + hook_plan[2])
    for name, old_target in previous.items():
        path = root / name
        if name not in desired and name not in aliases and path.is_symlink():
            trash(path)
    for name, source in desired.items():
        path = root / name
        if path.is_symlink() and os.readlink(path) != link_text(path, source):
            trash(path)  # Our own link with a stale target; checked above, recreated below.
        if not path.is_symlink():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(link_text(path, source), target_is_directory=True)
    state = {name: str(source.relative_to(root)) for name, source in sorted(desired.items())}
    content = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    path = local / RECEIPT
    if not path.exists() or path.read_text() != content:
        path.write_text(content)
    mcp_count = mcp.apply(root, mcp_plan, trash)
    # MCP and hooks may share .codex/config.toml: plan hooks again on top of the MCP write.
    hook_count = localhooks.apply(root, localhooks.prepare(root), trash)
    print(f"[super-apm] local: {len(desired)} skill links, {mcp_count} MCP entries, {hook_count} hook groups reconciled", flush=True)
    return len(desired)


def reconcile_hidden(root: Path, scope: str, update: bool | set[str] = False, keep_missing: bool = False) -> int:
    """Materialize hidden dependencies declared by the scope's installed packages."""
    if not hidden.relevant(root, scope):
        return 0
    folder = root / hidden.HIDDEN
    if folder.is_symlink() or tracked(root, folder):
        raise Error(f"{hidden.HIDDEN} must be an untracked real directory")
    folder.mkdir(exist_ok=True)
    update_ignore(root, list(receipt(root)))
    return hidden.reconcile(root, scope, trash, update, keep_missing)


def global_root() -> Path:
    return Path.home() / ".apm"


def reconcile_global(update: bool | set[str] = False) -> int:
    """Materialize hidden dependencies of packages installed with global APM (~/.apm)."""
    root = global_root()
    if not (root / "apm.yml").is_file() or not hidden.relevant(root, "shared"):
        return 0
    folder = root / hidden.HIDDEN
    if folder.is_symlink():
        raise Error(f"{folder} must be a real directory")
    folder.mkdir(exist_ok=True)
    with hooks.file_lock(root / ".super-apm-hidden.lock"):
        return hidden.reconcile(root, "shared", trash, update)


def init_local(root: Path) -> None:
    local = root / LOCAL
    if tracked(root, local) or local.is_symlink():
        raise Error("The local installation must be an untracked real directory")
    local.mkdir(exist_ok=True)
    (local / ".claude").mkdir(exist_ok=True)
    (local / ".codex").mkdir(exist_ok=True)
    update_ignore(root, list(receipt(root)))
    path = local / "apm.yml"
    if not path.exists():
        path.write_text(yaml.safe_dump({"name": "local", "version": "1.0.0", "targets": ["claude", "codex"], "dependencies": {"apm": []}}, sort_keys=False))


def native(root: Path, scope: str, args: list[str], captured: list[str] | None = None) -> int:
    """Run APM in a scope; `captured` receives a copy of its output for failure reports."""
    cwd = root if scope == "shared" else root / LOCAL
    if scope == "local":
        local_sources(root)
        if "--legacy-skill-paths" in args:
            raise Error("Local scope requires standard skill paths")
        for index, arg in enumerate(args):
            if arg in {"--target", "-t", "--runtime"} and index + 1 < len(args):
                if not set(args[index + 1].split(",")) <= {"claude", "codex"}:
                    raise Error("Local scope supports only Claude and Codex targets")
            if arg.startswith(("--target=", "--runtime=")):
                if not set(arg.split("=", 1)[1].split(",")) <= {"claude", "codex"}:
                    raise Error("Local scope supports only Claude and Codex targets")
        if "--dry-run" in args and not cwd.exists():
            cwd = Path(tempfile.mkdtemp(prefix="super-apm-preview-"))
            if not any(a in {"--target", "-t", "--runtime"} or a.startswith(("--target=", "--runtime=")) for a in args):
                args = [*args, "--target", "claude,codex"]
        if args[0] not in {"install", "update", "uninstall", "deps", "audit", "outdated", "view"}:
            raise Error(f"Local scope does not support '{args[0]}' in this version")
        if args[0] == "install":
            args = [*args, "--no-trust-bin"]
        if args[0] == "uninstall" and "--dry-run" not in args:
            # Preserve the actual old installation in Trash before APM removes files.
            staging = root / f".apm-local-stage-{uuid.uuid4().hex}"
            shutil.copytree(cwd, staging, symlinks=True)
            trash(cwd)
            staging.rename(cwd)
    executable = os.environ.get("SUPER_APM_EXECUTABLE") or shutil.which("apm")
    if not executable:
        raise Error("APM is not installed or not on PATH")
    print(f"[super-apm] {scope}: apm {args[0]}", flush=True)
    quiet = os.environ.get("SUPER_APM_QUIET") == "1"
    output = subprocess.DEVNULL if quiet else None
    detached = False
    if scope == "shared" and mcp.state(root) and "--dry-run" not in args:
        mcp.apply(root, mcp.prepare(root, expose=False), trash)
        detached = True
    try:
        if scope == "shared" and args[0] == "audit":
            return audit.run(cwd, executable, args, output)
        if captured is not None:
            return failure.run([executable, *args], cwd, quiet, captured)
        return subprocess.run([executable, *args], cwd=cwd, stdout=output, stderr=output).returncode
    finally:
        if detached:
            plan = mcp.prepare(root)
            update_ignore(root, list(receipt(root)) + plan[2])
            mcp.apply(root, plan, trash)


def deploy(root: Path, scope: str, args: list[str]) -> failure.Outcome:
    """Install or update a scope and say which packages failed."""
    return failure.deploy(lambda call, captured: native(root, scope, call, captured),
                          root if scope == "shared" else root / LOCAL, args, package_args(args))


def report(scope: str, command: str, outcome: failure.Outcome) -> None:
    verb = "updated" if command == "update" else "installed"
    detail = failure.describe(outcome.record()) or "see the APM output above"
    rest = f"; the other {scope} packages were updated" if outcome.others_updated else ""
    print(f"super-apm: {scope} packages were not {verb}: {detail}{rest}", file=sys.stderr, flush=True)


def identities(root: Path) -> set[str]:
    result = set()
    manifest = read_yaml(root / "apm.yml")
    for section in ("dependencies", "devDependencies"):
        for item in manifest.get(section, {}).get("apm", []):
            if isinstance(item, str):
                result.add(item.split("#")[0].lower())
    for dep in read_yaml(root / "apm.lock.yaml").get("dependencies", []):
        result.add(str(dep.get("name", "")).lower())
        result.add("/".join(filter(None, (dep.get("repo_url"), dep.get("virtual_path")))).lower())
    return result - {""}


def package_args(args: list[str]) -> list[str]:
    values = {"--target", "-t", "--runtime", "--only", "--exclude", "--parallel-downloads", "--skill", "--audit", "--as", "--allow-insecure-host", "--registry"}
    packages = []
    skip = False
    for arg in args[1:]:
        if skip:
            skip = False
        elif arg in values:
            skip = True
        elif not arg.startswith("-"):
            packages.append(arg)
    return packages


def migrate(root: Path) -> None:
    legacy = Path(git(root, "rev-parse", "--path-format=absolute", "--git-path", "apm-personal"))
    local = root / LOCAL
    if not (legacy / "apm.yml").is_file() or local.exists():
        raise Error("Migration requires .git/apm-personal and no existing .apm-local")
    links = []
    for client in (".agents", ".claude"):
        for source in (legacy / client / "skills").iterdir():
            link = root / client / "skills" / source.name
            if not link.is_symlink() or link.resolve() != source.resolve() or tracked(root, link):
                raise Error("Legacy migration found a missing, changed or tracked link")
            links.append(link)
    # The legacy directory is moved, not copied into a second installation.
    shutil.move(str(legacy), str(local))
    manifest = read_yaml(local / "apm.yml")
    manifest["name"] = str(manifest.get("name", "local")).removesuffix("-personal") + "-local"
    (local / "apm.yml").write_text(yaml.safe_dump(manifest, sort_keys=False))
    for link in links:
        trash(link)
    (local / RECEIPT).write_text("{}\n")
    update_ignore(root, [str(p.relative_to(root)) for p in links])
    sync(root)
    (local / "README.md").write_text(
        "# Локальные APM-пакеты проекта\n\n"
        "Установка хранится в .apm-local и исключена через .gitignore.\n"
        "Общие apm.yml и lockfile не меняются. Управление из папки проекта:\n\n"
        "```sh\nsuper-apm list\nsuper-apm install\nsuper-apm update --local --yes\n"
        "super-apm audit --local\nsuper-apm sync\n```\n\n"
        "Новые зависимости автоматически получают ссылки после успешного install/update.\n"
        "Фонового обновления нет. Обычный apm в корне управляет общим набором.\n"
    )
    exclude = Path(git(root, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))
    if exclude.exists():
        source = exclude.read_text()
        marker = "# Personal APM installation; not shared with collaborators."
        if marker in source:
            owned = {"/" + str(link.relative_to(root)) for link in links}
            exclude.write_text("".join(line for line in source.splitlines(keepends=True)
                                       if line.strip() != marker and line.strip() not in owned))
    print("[super-apm] moved legacy installation to .apm-local", flush=True)


def upstream_command(root: Path, args: list[str]) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="super-apm upstream")
    parser.add_argument("action", choices=("add", "sync", "list", "remove"))
    parser.add_argument("path", nargs="?")
    parser.add_argument("--source")
    parser.add_argument("--subpath")
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--dry-run", action="store_true")
    options = parser.parse_args(args)
    if options.action == "list":
        rows = upstream.describe(root)
        print("\n".join(rows) if rows else "No upstreams; see super-apm upstream add")
        return 0
    if options.action in {"add", "remove"} and not options.path:
        raise Error(f"upstream {options.action} needs the snapshot PATH")
    if options.action == "add" and not (options.source and options.subpath):
        raise Error("upstream add needs --source and --subpath")
    with hooks.operation_lock(root):
        local = root / LOCAL
        if local.is_symlink() or tracked(root, local):
            raise Error("The local installation must be an untracked real directory")
        local.mkdir(exist_ok=True)
        os.chmod(local, 0o700)
        if options.action == "add":
            upstream.add(root, options.path, options.source, options.subpath, options.ref)
            print(f"[super-apm] upstream recorded for {options.path}; run super-apm upstream sync", flush=True)
        elif options.action == "remove":
            upstream.remove(root, options.path)
            print(f"[super-apm] upstream forgotten for {options.path}; the snapshot stays", flush=True)
        else:
            changed = upstream.sync(root, trash, options.dry_run)
            print(f"[super-apm] upstream: {len(changed)} snapshot(s) {'would change' if options.dry_run else 'refreshed'}", flush=True)
    return 0


def display_ref(value: str) -> str:
    if value.startswith(("https://", "http://", "ssh://")):
        parsed = urlsplit(value)
        value = (parsed.hostname or "") + parsed.path
    return "".join(c if c.isprintable() else "?" for c in value)


def list_packages(root: Path, scopes: list[str]) -> None:
    rows = []
    for scope in scopes:
        base = root if scope == "shared" else root / LOCAL
        seen = set()
        for dep in read_yaml(base / "apm.lock.yaml").get("dependencies", []):
            ref = "/".join(filter(None, (dep.get("repo_url"), dep.get("virtual_path"))))
            seen.add(ref.lower())
            if dep.get("local_path"):
                seen.add(dep["local_path"].lower())
            pin = dep.get("resolved_commit", "local" if dep.get("source") == "local" else "—")
            rows.append([scope, display_ref(ref or dep.get("name", "unknown")), "installed", str(pin)[:12]])
        manifest = read_yaml(base / "apm.yml")
        for section in ("dependencies", "devDependencies"):
            for item in manifest.get(section, {}).get("apm", []):
                ref = item if isinstance(item, str) else item.get("path", "")
                if ref.split("#")[0].lower() not in seen:
                    rows.append([scope, display_ref(ref), "declared", "—"])
    rows += hidden.rows(root, scopes)
    table = [["SCOPE", "PACKAGE", "STATE", "COMMIT"], *rows]
    widths = [max(len(row[index]) for row in table) for index in range(4)]
    for row in table:
        print("  ".join(value.ljust(widths[index]) for index, value in enumerate(row)).rstrip())
    print(f"\n{len(rows)} packages across {', '.join(scopes)}")


def review_command(root: Path, args: list[str]) -> int:
    if not args:
        return review.report(root)
    if args[0] == "init":
        rest = args[1:]
        if len(rest) % 2 or any(flag != "--trust" for flag in rest[::2]):
            raise Error("Use review init [--trust PATTERN]...")
        review.init(root, rest[1::2])
        return 0
    if args[0] == "trust":
        review.trust(root, args[1:])
        return 0
    if args[0] == "approve":
        rest = args[1:]
        review.approve(root, [a for a in rest if a != "--all"], "--all" in rest)
        return 0
    raise Error("Use review, review approve, review trust or review init")


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args == ["--help"] or args == ["-h"]:
        print(HELP)
        return 0
    if args and args[0] == "hook-worker":
        return hooks.worker(args[1:])
    if args and args[0] == "mcp-run":
        return mcp.run_stdio(args[1:])
    if args == ["--version"]:
        print(f"super-apm {bootstrap.RELEASE[1:]}")
        return 0
    try:
        # Every install turns on the daily refresh; opting out is a rare, explicit choice.
        refresh_hook = "--no-hooks" not in args and not os.environ.get("SUPER_APM_NO_HOOKS")
        args = [a for a in args if a != "--no-hooks"]
        selected = [flag[2:] for flag in ("--local", "--shared") if flag in args]
        if len(selected) > 1:
            raise Error("Choose either --local or --shared")
        args = [a for a in args if a not in {"--local", "--shared"}]
        if not args:
            raise Error("A command is required")
        if "--root" in args or any(a.startswith("--root=") for a in args):
            raise Error("--root bypasses scope isolation; use native apm explicitly for custom destinations")
        if "-g" in args or "--global" in args:
            if selected:
                raise Error("Global APM cannot be combined with --local/--shared")
            if args[0] == "hidden":
                reconcile_global()
                return 0
            executable = os.environ.get("SUPER_APM_EXECUTABLE") or shutil.which("apm")
            if not executable:
                raise Error("APM is not installed")
            code = subprocess.run([executable, *args]).returncode
            if not code and args[0] in {"install", "update", "uninstall"} and "--dry-run" not in args:
                packages = package_args([a for a in args if a not in {"-g", "--global"}])
                reconcile_global(args[0] == "update" and (set(packages) if packages else True))
            return code
        root = project_root(Path.cwd())
        command = args[0]
        if command == "hook":
            return hooks.entry(root, args[1:])
        if command == "hooks":
            if len(args) < 2 or args[1] != "install":
                raise Error("Use hooks install --shared-policy daily|pinned")
            options = hooks.parse_policy(args[2:])
            with hooks.operation_lock(root):
                hooks.install(root, options.shared_policy, options.global_updates, options.pre_shared)
            return 0
        if command == "upstream":
            return upstream_command(root, args[1:])
        if command == "review":
            if selected == ["local"]:
                raise Error("Review tracking covers the shared scope only")
            return review_command(root, args[1:])
        if command == "migrate-local":
            with hooks.operation_lock(root):
                migrate(root)
            return 0
        if command == "sync":
            with hooks.operation_lock(root):
                sync(root)
            return 0
        if command == "hidden":
            if len(args) != 1:
                raise Error("Use hidden --shared/--local; install and update also refresh hidden dependencies")
            with hooks.operation_lock(root):
                for scope in selected or ["shared", "local"]:
                    reconcile_hidden(root, scope)
            return 0
        if command == "status":
            print(f"shared: {root / 'apm.yml'}")
            print(f"local: {root / LOCAL / 'apm.yml'}")
            desired = unique_places(root, local_sources(root))
            healthy = sum(owned_link(root / name, path) and (root / name / "SKILL.md").is_file() for name, path in desired.items())
            print(f"local links: {healthy}/{len(desired)} healthy")
            owners = hidden.health(root)
            for name, count, ok in owners:
                print(f"hidden {name}: {count} dependencies, {'healthy' if ok else 'needs super-apm install'}")
            hook_state = hooks.read_json(root / LOCAL / hooks.STATE)
            if hook_state:
                print(f"background refresh: {hook_state.get('status', 'unknown')}")
                for scope, record in hooks.failures(hook_state).items():
                    print(f"  {hooks.failure_line(scope, record)}")
            return 0 if healthy == len(desired) and all(ok for _, _, ok in owners) else 1
        if command == "list":
            if len(args) != 1:
                raise Error("Use list --local/--shared, or native 'deps list' options")
            available = [scope for scope, path in (("shared", root), ("local", root / LOCAL)) if (path / "apm.yml").exists()]
            scopes = selected or available
            list_packages(root, scopes)
            return 0
        packages = package_args(args) if command in {"install", "update", "uninstall"} else []
        available = [scope for scope, path in (("shared", root), ("local", root / LOCAL)) if (path / "apm.yml").exists()]
        dry_run = "--dry-run" in args
        mutating = command in {"install", "update", "uninstall"} and not dry_run
        if command == "uninstall" and not packages:
            raise Error("Name the package to uninstall")
        if selected:
            if selected[0] == "local" and not (root / LOCAL / "apm.yml").exists():
                if command != "install":
                    raise Error("No local APM manifest; install a package with --local first")
                if not dry_run:
                    init_local(root)
            scopes = selected
        elif command == "install" and packages:
            scopes = ["shared"]
        elif command in {"update", "uninstall"} and packages:
            groups = {scope: identities(root if scope == "shared" else root / LOCAL) for scope in available}
            routed = {}
            for package in packages:
                matches = [scope for scope, names in groups.items() if package.split("#")[0].lower() in names]
                if len(matches) != 1:
                    raise Error(f"Cannot choose scope for {package}; pass --local or --shared")
                routed[package] = matches[0]
            scopes = [scope for scope in available if scope in routed.values()]
        elif command in {"install", "update", "audit", "list", "outdated"} or args[:2] in (["deps", "list"], ["deps", "tree"]):
            scopes = available
        else:
            scopes = ["shared"]
        if not scopes:
            raise Error("No APM manifest; use install PACKAGE or install PACKAGE --local")
        lock = hooks.operation_lock(root) if mutating or (mcp.state(root) and not dry_run) else contextlib.nullcontext()
        with lock:
            if mutating and (root / LOCAL / "apm.yml").exists():
                sync(root, allow_shared_conflicts=command == "uninstall")
            code, failed = 0, []
            try:
                for scope in scopes:
                    scoped = args
                    if command in {"update", "uninstall"} and packages and not selected:
                        scoped = [a for a in args if a not in packages or routed[a] == scope]
                    refresh = command == "update" and (set(packages) if packages else True)
                    if mutating and command != "uninstall":
                        outcome = deploy(root, scope, scoped)
                        if outcome.code:
                            # One broken package must not hold back the other scope or the hidden dependencies.
                            code = code or outcome.code
                            failed.append((scope, outcome))
                            try:
                                reconcile_hidden(root, scope, refresh, keep_missing=True)
                            except (Error, hidden.HiddenError, OSError) as error:
                                print(f"super-apm: {type(error).__name__ if isinstance(error, OSError) else error}", file=sys.stderr)
                            continue
                        if not packages:
                            hooks.clear_failure(root, scope, command)
                    else:
                        result = native(root, scope, scoped)
                        code = code or result
                        if result:
                            if mutating:
                                break
                            continue
                    if mutating and (root / LOCAL / "apm.yml").exists():
                        sync(root)
                    if mutating:
                        reconcile_hidden(root, scope, refresh)
            finally:
                # Last on screen, also when a later scope stops with an error of its own.
                for scope, outcome in failed:
                    report(scope, command, outcome)
            if not code and refresh_hook and command in {"install", "update"} and not dry_run:
                try:
                    hooks.ensure(root)
                except (hooks.HookError, OSError) as error:
                    message = str(error) if isinstance(error, hooks.HookError) else type(error).__name__
                    print(f"super-apm: packages installed, but the daily refresh hook was not added: {message}", file=sys.stderr)
            return code
    except (Error, mcp.MCPError, hooks.HookError, localhooks.HookError, upstream.UpstreamError, audit.AuditError, hidden.HiddenError, review.ReviewError, OSError, subprocess.CalledProcessError) as exc:
        message = str(exc) if isinstance(exc, (Error, mcp.MCPError, hooks.HookError, localhooks.HookError, upstream.UpstreamError, audit.AuditError, hidden.HiddenError, review.ReviewError)) else type(exc).__name__
        print(f"super-apm: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

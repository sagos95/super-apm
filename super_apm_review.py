"""Human review of shared package versions: compare installed content with apm.reviewed.yaml.

Tracking is always on: without apm.reviewed.yaml no package counts as reviewed. A package
is reviewed when its locked content hash equals the one recorded in the committed file, or
when its identity matches a `trusted` pattern. Session hooks report every other package.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
from pathlib import Path

import yaml

from super_apm_hidden import identity, locked_identity
from super_apm_mcp import write_private

MANIFEST = "apm.reviewed.yaml"
NOTIFIED = "super-apm-review-notified.json"
KEPT_SESSIONS = 20
LISTED = 10
HEADER = ("# Shared APM package versions reviewed by a human; maintained by `super-apm review`.\n"
          "# A package whose installed content differs from its entry here is reported at session start.\n")


class ReviewError(Exception):
    pass


def _read_yaml(path: Path) -> dict:
    try:
        value = yaml.safe_load(path.read_text()) if path.exists() else {}
    except (OSError, yaml.YAMLError):
        raise ReviewError(f"Cannot parse YAML: {path.name}") from None
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ReviewError(f"Expected a YAML mapping: {path.name}")
    return value


def load(root: Path) -> dict:
    document = _read_yaml(root / MANIFEST)
    trusted = document.get("trusted") or []
    packages = document.get("packages") or {}
    if not isinstance(trusted, list) or not all(isinstance(p, str) for p in trusted) or not isinstance(packages, dict):
        raise ReviewError(f"Invalid {MANIFEST}: expected a `trusted` list and a `packages` mapping")
    return {"trusted": trusted, "packages": {str(k).lower(): v for k, v in packages.items() if isinstance(v, dict)}}


def save(root: Path, manifest: dict):
    document = {"trusted": manifest["trusted"], "packages": dict(sorted(manifest["packages"].items()))}
    (root / MANIFEST).write_text(HEADER + yaml.safe_dump(document, sort_keys=False, allow_unicode=True))


def installed(root: Path) -> list[dict]:
    """Remote packages of the shared lock, transitive ones included; local paths are project code."""
    result = []
    for dependency in _read_yaml(root / "apm.lock.yaml").get("dependencies") or []:
        if not isinstance(dependency, dict) or dependency.get("source") == "local" or not dependency.get("repo_url"):
            continue
        commit = str(dependency.get("resolved_commit") or "")
        fingerprint = dependency.get("content_hash") or (f"commit:{commit}" if commit else "")
        result.append({"id": locked_identity(dependency), "dependency": dependency, "commit": commit, "fingerprint": str(fingerprint)})
    return result


def link(dependency: dict, reviewed_commit: str, commit: str) -> str:
    host = str(dependency.get("host") or "github.com").lower()
    if host != "github.com" or not commit:
        return ""
    base = f"https://github.com/{dependency['repo_url']}"
    if reviewed_commit and reviewed_commit != commit:
        return f"{base}/compare/{reviewed_commit}...{commit}"
    path = dependency.get("virtual_path")
    return f"{base}/tree/{commit}" + (f"/{path}" if path else "")


def trusted(manifest: dict, package_id: str) -> bool:
    return any(fnmatch.fnmatchcase(package_id, pattern.lower()) for pattern in manifest["trusted"])


def states(root: Path) -> list[dict]:
    manifest = load(root)
    rows = []
    for package in installed(root):
        entry = manifest["packages"].get(package["id"], {})
        if trusted(manifest, package["id"]):
            state = "trusted"
        elif not entry:
            state = "new"
        elif entry.get("content_hash") == package["fingerprint"]:
            state = "reviewed"
        else:
            state = "changed"
        reviewed_commit = str(entry.get("resolved_commit") or "")
        rows.append({**package, "state": state, "reviewed_commit": reviewed_commit,
                     "link": link(package["dependency"], reviewed_commit, package["commit"])})
    return rows


def pending(root: Path) -> list[dict]:
    return [row for row in states(root) if row["state"] in ("new", "changed")]


def init(root: Path, trust: list[str]):
    if (root / MANIFEST).exists():
        raise ReviewError(f"{MANIFEST} already exists; use review approve or review trust")
    if not (root / "apm.lock.yaml").is_file():
        raise ReviewError("No shared apm.lock.yaml yet; run super-apm install first")
    manifest = {"trusted": trust, "packages": {}}
    for package in installed(root):
        if not trusted(manifest, package["id"]):
            manifest["packages"][package["id"]] = {"content_hash": package["fingerprint"], "resolved_commit": package["commit"]}
    save(root, manifest)
    print(f"[super-apm] created {MANIFEST}: {len(manifest['packages'])} package(s) recorded as reviewed, {len(trust)} trusted pattern(s)")


def trust(root: Path, patterns: list[str]):
    if not patterns:
        raise ReviewError("Name the identity patterns to trust, such as 'my-org/*'")
    manifest = load(root)
    manifest["trusted"] += [pattern for pattern in patterns if pattern not in manifest["trusted"]]
    save(root, manifest)
    print(f"[super-apm] trusted: {', '.join(manifest['trusted'])}. Commit {MANIFEST} so the change reaches everyone.")


def approve(root: Path, references: list[str], everything: bool):
    if not references and not everything:
        raise ReviewError("Name the packages to approve, or pass --all")
    manifest = load(root)
    candidates = {row["id"]: row for row in pending(root)}
    chosen = list(candidates) if everything else [identity(reference) for reference in references]
    known = {package["id"] for package in installed(root)}
    for package_id in chosen:
        if package_id not in candidates:
            raise ReviewError(f"{package_id} is not installed" if package_id not in known else f"{package_id} needs no approval")
        row = candidates[package_id]
        manifest["packages"][package_id] = {"content_hash": row["fingerprint"], "resolved_commit": row["commit"]}
        print(f"[super-apm] approved {package_id} at {row['commit'][:12]}")
    save(root, manifest)
    if chosen:
        print(f"Commit {MANIFEST} so the approval reaches everyone.")


def report(root: Path) -> int:
    rows = states(root)
    table = [["PACKAGE", "STATE", "REVIEWED", "INSTALLED"]]
    table += [[row["id"], row["state"], row["reviewed_commit"][:12] or "—", row["commit"][:12] or "—"] for row in rows]
    widths = [max(len(line[index]) for line in table) for index in range(4)]
    for line in table:
        print("  ".join(value.ljust(widths[index]) for index, value in enumerate(line)).rstrip())
    waiting = [row for row in rows if row["state"] in ("new", "changed")]
    for row in waiting:
        if row["link"]:
            print(f"{row['id']}: {row['link']}")
    print(f"\n{len(waiting)} of {len(rows)} packages need review")
    return 1 if waiting else 0


def describe(row: dict) -> str:
    version = f"{row['reviewed_commit'][:7]} → {row['commit'][:7]}" if row["state"] == "changed" else "not reviewed yet"
    return f"  • {row['id']}: {version}" + (f"\n    {row['link']}" if row["link"] else "")


def notice(rows: list[dict]) -> dict:
    lines = "\n".join(describe(row) for row in rows[:LISTED])
    if len(rows) > LISTED:
        lines += f"\n  … and {len(rows) - LISTED} more: super-apm review"
    user = (f"super-apm: {len(rows)} shared package(s) are installed in a version no human has reviewed:\n{lines}\n"
            f"After review run super-apm review approve PACKAGE (or --all) and commit {MANIFEST}; "
            "skip your own organization with super-apm review trust 'org/*'.")
    agent = (f"These shared APM packages are installed in a version no human has reviewed:\n{lines}\n"
             "Mention this to the user in your next reply. Do not use their skills, commands, agents or hooks "
             "until the user confirms the review; offer to work without them or to open the diff links.")
    return {"systemMessage": user, "additionalContext": agent}


def _session_key(payload: dict) -> str:
    session = payload.get("session_id")
    return hashlib.sha256(str(session).encode()).hexdigest()[:20] if session else ""


def unseen(root: Path, local: Path, payload: dict, every: bool) -> list[dict]:
    """Pending packages to report now; `every` reports all of them (session start), else only new ones."""
    rows = pending(root)
    key = _session_key(payload)
    if not key:
        return rows if every else []
    path = local / NOTIFIED
    try:
        seen = json.loads(path.read_text()) if path.exists() else {}
    except (OSError, ValueError):
        seen = {}
    if not isinstance(seen, dict):
        seen = {}
    told = set(seen.get(key) or [])
    fresh = [row for row in rows if every or f"{row['id']}@{row['fingerprint']}" not in told]
    if fresh:
        seen.pop(key, None)
        seen[key] = sorted(told | {f"{row['id']}@{row['fingerprint']}" for row in fresh})
        seen = dict(list(seen.items())[-KEPT_SESSIONS:])
        write_private(path, json.dumps(seen, indent=2) + "\n")
    return fresh

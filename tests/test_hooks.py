"""Hook policy, background scheduling and unrelated-settings preservation."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import super_apm as app
import super_apm_hooks as hooks


class HookTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="super-apm-hook-test-")).resolve()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.local = self.root / ".apm-local"; self.local.mkdir()
        (self.root / "apm.yml").write_text('name: example\ndependencies: {apm: []}\n')
        (self.local / "apm.yml").write_text('name: local\ndependencies: {apm: []}\n')
        self.quiet = contextlib.redirect_stdout(io.StringIO()); self.quiet.__enter__()

    def tearDown(self): self.quiet.__exit__(None, None, None)

    def test_install_preserves_foreign_handlers_and_settings(self):
        file = self.root / ".claude/settings.json"; file.parent.mkdir()
        foreign = {"type": "command", "command": "example-guard", "timeout": 7}
        file.write_text(json.dumps({"permissions": {"allow": ["example"]}, "hooks": {"SessionStart": [{"hooks": [foreign, {"command": "# apm-hooks v3\napm install"}]}], "Stop": [{"hooks": [foreign]}]}}))
        hooks.install(self.root, "pinned", False)
        result = json.loads(file.read_text())
        self.assertEqual(result["permissions"], {"allow": ["example"]})
        self.assertEqual(result["hooks"]["Stop"], [{"hooks": [foreign]}])
        self.assertEqual(result["hooks"]["SessionStart"][0]["hooks"], [foreign])
        self.assertIn("--shared-policy pinned", result["hooks"]["SessionStart"][1]["hooks"][0]["command"])
        codex = json.loads((self.root / ".codex/hooks.json").read_text())
        handler = codex["hooks"]["SessionStart"][0]["hooks"][0]
        self.assertIn(".super-apm/bootstrap.py", handler["command"])
        self.assertIn("-EncodedCommand", handler["commandWindows"])

    def test_reinstall_is_idempotent(self):
        hooks.install(self.root, "daily", True)
        before = (self.root / ".claude/settings.json").read_bytes()
        self.assertEqual(hooks.install(self.root, "daily", True), 0)
        self.assertEqual((self.root / ".claude/settings.json").read_bytes(), before)

    def gate(self, release):
        gate = self.root / ".super-apm/bootstrap.py"; gate.parent.mkdir(exist_ok=True)
        import super_apm_bootstrap as bootstrap
        gate.write_text(Path(bootstrap.__file__).read_text().replace(f'RELEASE = "{bootstrap.RELEASE}"', f'RELEASE = "{release}"'))
        return gate

    def start_session(self, args, state):
        state.setdefault("pid", os.getpid()); state.setdefault("started_at", time.time())
        (self.local / hooks.STATE).write_text(json.dumps(state))
        output = io.StringIO()
        with patch.object(subprocess, "Popen"), contextlib.redirect_stdout(output):
            hooks.schedule(self.root, args)
        return json.loads(output.getvalue()) if output.getvalue() else None

    def test_newer_source_release_is_offered_once_a_day_without_touching_files(self):
        gate = self.gate("v0.9.0")
        before = gate.read_text()
        args = ["--shared-policy", "daily", "--global-updates"]
        output = self.start_session(args, {"latest_release": "v9.1.0"})
        self.assertIn("super-apm v9.1.0 is available; this project uses v0.9.0", output["systemMessage"])
        self.assertIn("git+https://github.com/sagos95/super-apm.git@v9.1.0, then super-apm hooks install --shared-policy daily --global-updates", output["systemMessage"])
        self.assertIn("only after explicit consent", output["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(gate.read_text(), before)
        self.assertFalse((self.root / ".claude/settings.json").exists())
        state = json.loads((self.local / hooks.STATE).read_text())
        self.assertIsNone(self.start_session(args, state))
        state["release_offered"]["at"] -= 86400
        self.assertIsNotNone(self.start_session(args, state))

    def test_no_offer_when_project_is_current(self):
        import super_apm_bootstrap as bootstrap
        self.gate(bootstrap.RELEASE)
        self.assertIsNone(self.start_session([], {"latest_release": bootstrap.RELEASE}))
        self.assertIsNone(self.start_session([], {}))

    def test_worker_reads_latest_release_once_a_day(self):
        import super_apm_release as release
        listing = "abc\trefs/tags/v0.9.0\ndef\trefs/tags/v0.10.0\n123\trefs/tags/v0.2.0\n456\trefs/tags/latest\n"
        with patch.object(release.subprocess, "run") as call:
            call.return_value.returncode = 0; call.return_value.stdout = listing
            self.assertEqual(release.latest_release(), "v0.10.0")
            state = {}
            release.refresh(state, 100000.0); release.refresh(state, 101000.0)
            self.assertEqual(call.call_count, 2)
            self.assertEqual(state, {"latest_release": "v0.10.0", "release_checked_at": 100000.0})
            call.return_value.returncode = 128
            self.assertEqual(release.latest_release(), "")

    def test_project_pre_step_cannot_escape_root(self):
        with self.assertRaises(hooks.HookError): hooks.install(self.root, "pinned", False, "../../outside.py")
        self.assertFalse((self.root / ".claude/settings.json").exists())

    def test_pinned_shared_and_first_local_update(self):
        calls = []
        with patch.object(app, "native", lambda root, scope, args, captured=None: calls.append((scope, args)) or 0), patch.object(app, "sync"):
            self.assertEqual(hooks.worker(["--project", str(self.root), "--shared-policy", "pinned"]), 0)
        self.assertEqual(calls, [("shared", ["install"]), ("local", ["update", "--yes"])])
        state = json.loads((self.local / hooks.STATE).read_text())
        self.assertEqual(state["status"], "ok")
        self.assertIn("local_updated_at", state)
        self.assertNotIn("shared_updated_at", state)

    def test_fresh_daily_scopes_install_without_ref_refresh(self):
        import time
        (self.local / hooks.STATE).write_text(json.dumps({"shared_updated_at": time.time(), "local_updated_at": time.time()}))
        calls = []
        with patch.object(app, "native", lambda root, scope, args, captured=None: calls.append((scope, args)) or 0), patch.object(app, "sync"):
            hooks.worker(["--project", str(self.root)])
        self.assertEqual(calls, [("shared", ["install"]), ("local", ["install"])])

    def test_upstream_snapshots_refresh_before_shared_install(self):
        import super_apm_upstream as upstream
        calls = []
        (self.local / upstream.CONFIG).write_text("upstreams:\n- {path: .apm/skills/example, source: /nonexistent, subpath: skills/example}\n")
        with patch.object(upstream, "sync", lambda root, trash: calls.append("upstream") or []), \
                patch.object(app, "native", lambda root, scope, args, captured=None: calls.append(scope) or 0), patch.object(app, "sync"):
            self.assertEqual(hooks.worker(["--project", str(self.root)]), 0)
        self.assertEqual(calls, ["upstream", "shared", "local"])
        self.assertEqual(json.loads((self.local / hooks.STATE).read_text())["results"]["upstream"], 0)

    def test_shared_failure_does_not_prevent_independent_local_update(self):
        calls = []
        def native(root, scope, args, captured=None): calls.append(scope); return 9 if scope == "shared" else 0
        with patch.object(app, "native", native), patch.object(app, "sync"):
            self.assertEqual(hooks.worker(["--project", str(self.root)]), 1)
        self.assertEqual(calls, ["shared", "local"])
        state = json.loads((self.local / hooks.STATE).read_text())
        self.assertEqual(state["results"], {"shared": 9, "local": 0})
        self.assertNotIn("shared_updated_at", state)
        self.assertIn("local_updated_at", state)

    def test_shared_exception_does_not_prevent_local_update(self):
        calls = []
        def native(root, scope, args, captured=None):
            calls.append(scope)
            if scope == "shared": raise app.Error("opaque-private-error")
            return 0
        with patch.object(app, "native", native), patch.object(app, "sync"):
            self.assertEqual(hooks.worker(["--project", str(self.root)]), 1)
        self.assertEqual(calls, ["shared", "local"])
        state = (self.local / hooks.STATE).read_text()
        self.assertNotIn("opaque-private-error", state)
        self.assertIn("local_updated_at", state)

    def test_background_failure_is_reported_once(self):
        (self.local / hooks.STATE).write_text(json.dumps({"status": "failed", "finished_at": 1, "started_at": time.time()}))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            hooks.schedule(self.root, [])
            hooks.schedule(self.root, [])
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.assertIn("previous background package refresh failed", json.loads(output.getvalue())["systemMessage"])

    @unittest.skipIf(os.name == "nt", "POSIX executable fixture")
    def test_real_detached_worker_and_pre_step(self):
        fake = self.root / "fake-apm"
        fake.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$PWD/native-calls"\n')
        fake.chmod(0o700)
        (self.root / "prepare.py").write_text('from pathlib import Path\nPath("prepared").write_text("ok")\n')
        env = {"SUPER_APM_EXECUTABLE": str(fake), "PYTHONPATH": str(Path(app.__file__).parent)}
        with patch.dict(os.environ, env):
            started = time.monotonic()
            hooks.schedule(self.root, ["--shared-policy", "pinned", "--pre-shared", "prepare.py"])
            self.assertLess(time.monotonic() - started, 3)
            for _ in range(100):
                state = json.loads((self.local / hooks.STATE).read_text())
                if state["status"] != "running": break
                time.sleep(.05)
        self.assertEqual(state["status"], "ok", state)
        self.assertEqual((self.root / "prepared").read_text(), "ok")
        self.assertEqual((self.root / "native-calls").read_text().strip(), "install")
        self.assertEqual((self.local / "native-calls").read_text().strip(), "update --yes")

    def test_duplicate_session_does_not_launch_second_worker(self):
        import time
        (self.local / hooks.STATE).write_text(json.dumps({"pid": os.getpid(), "started_at": time.time()}))
        with patch.object(subprocess, "Popen") as spawn:
            self.assertEqual(hooks.schedule(self.root, []), 0)
            spawn.assert_not_called()

    def test_prompt_requires_exact_install_choice(self):
        output = io.StringIO()
        with patch.object(hooks.shutil, "which", return_value=None), patch("sys.stdin", io.StringIO('{"prompt":"представь пример","session_id":"example"}')), contextlib.redirect_stdout(output):
            hooks.prompt(self.root)
        self.assertEqual(json.loads(output.getvalue())["decision"], "block")

    def test_prompt_skip_is_scoped_to_session_and_ignores_path_input(self):
        payload = '{"prompt":"пропусти","session_id":"../../example"}'
        with patch.object(hooks.shutil, "which", return_value=None), patch("sys.stdin", io.StringIO(payload)):
            hooks.prompt(self.root)
        self.assertEqual(len(list(self.local.glob('.skip-*'))), 1)
        self.assertFalse((self.root.parent / "example").exists())

    def test_project_lock_does_not_unignore_mcp_files(self):
        (self.local / ".mcp.json").write_text('{"mcpServers":{}}')
        with hooks.operation_lock(self.root):
            self.assertEqual(subprocess.run(["git", "check-ignore", "-q", ".mcp.json"], cwd=self.root).returncode, 0)

    @unittest.skipIf(os.name == "nt", "POSIX lock timing fixture")
    def test_interactive_sync_waits_for_existing_worker_lock(self):
        import sys
        env = {**os.environ, "PYTHONPATH": str(Path(app.__file__).parent)}
        with hooks.operation_lock(self.root):
            process = subprocess.Popen([sys.executable, "-m", "super_apm", "sync"], cwd=self.root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            time.sleep(.3)
            self.assertIsNone(process.poll(), "sync raced an active refresh")
        stdout, stderr = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, stderr)


class RefreshOnInstallTests(unittest.TestCase):
    """Every install turns on the daily refresh unless some hook already does it."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="super-apm-ensure-test-")).resolve()
        self.root = self.base / "project"; self.root.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        fake = self.base / "apm"
        # Like APM, an install that names a package creates the manifest of the scope it runs in.
        fake.write_text('#!/bin/sh\nif [ "$1" = install ] && [ -n "$2" ] && [ "${2#-}" = "$2" ] && [ ! -f apm.yml ]; then echo "name: x" > apm.yml; fi\nexit 0\n')
        fake.chmod(0o755)
        self.env = patch.dict(os.environ, {"SUPER_APM_EXECUTABLE": str(fake)}); self.env.start()
        os.environ.pop("SUPER_APM_NO_HOOKS", None)
        self.cwd = Path.cwd(); os.chdir(self.root)
        self.quiet = contextlib.redirect_stdout(io.StringIO()); self.quiet.__enter__()

    def tearDown(self):
        self.quiet.__exit__(None, None, None)
        os.chdir(self.cwd); self.env.stop()

    def local_only(self):
        local = self.root / ".apm-local"; local.mkdir(exist_ok=True)
        (local / "apm.yml").write_text("name: local\ndependencies: {apm: []}\n")

    def refresh_groups(self, relative):
        path = self.root / relative
        if not path.exists():
            return 0
        events = hooks.read_config(path).get("hooks", {})
        return sum(hooks.is_managed(h) for groups in events.values() for g in groups for h in g["hooks"])

    def test_local_only_install_adds_refresh_to_ignored_configs(self):
        self.assertEqual(app.main(["install", "example/pkg", "--local"]), 0)
        self.assertEqual(self.refresh_groups(".claude/settings.local.json"), 2)
        self.assertEqual(self.refresh_groups(".codex/config.toml"), 2)
        self.assertFalse((self.root / ".claude/settings.json").exists())
        self.assertFalse((self.root / ".super-apm/bootstrap.py").exists())
        ignore = (self.root / ".gitignore").read_text()
        self.assertIn("/.claude/settings.local.json", ignore)
        self.assertIn("/.codex/config.toml", ignore)
        status = subprocess.run(["git", "status", "--porcelain"], cwd=self.root, capture_output=True, text=True).stdout
        self.assertEqual(status.split(), ["??", ".gitignore"])

    def test_repeated_install_does_not_duplicate_local_refresh(self):
        self.assertEqual(app.main(["install", "example/pkg", "--local"]), 0)
        before = (self.root / ".codex/config.toml").read_text()
        self.assertEqual(app.main(["install"]), 0)
        self.assertEqual((self.root / ".codex/config.toml").read_text(), before)
        self.assertEqual(self.refresh_groups(".claude/settings.local.json"), 2)

    def test_local_refresh_keeps_user_settings_and_package_hooks(self):
        self.local_only()
        settings = self.root / ".claude/settings.local.json"; settings.parent.mkdir()
        foreign = {"hooks": [{"type": "command", "command": "example-guard"}]}
        settings.write_text(json.dumps({"permissions": {"allow": ["example"]}, "hooks": {"SessionStart": [foreign]}}))
        codex = self.root / ".codex/config.toml"; codex.parent.mkdir()
        codex.write_text('model = "example"\n')
        self.assertEqual(app.main(["install"]), 0)
        result = json.loads(settings.read_text())
        self.assertEqual(result["permissions"], {"allow": ["example"]})
        self.assertEqual(result["hooks"]["SessionStart"][0], foreign)
        self.assertIn('model = "example"', codex.read_text())
        self.assertEqual(self.refresh_groups(".codex/config.toml"), 2)

    def test_shared_install_adds_tracked_refresh_with_daily_policy(self):
        self.assertEqual(app.main(["install", "example/pkg"]), 0)
        self.assertEqual(self.refresh_groups(".claude/settings.json"), 2)
        self.assertEqual(self.refresh_groups(".codex/hooks.json"), 2)
        self.assertTrue((self.root / ".super-apm/bootstrap.py").is_file())
        self.assertIn("--shared-policy daily", (self.root / ".claude/settings.json").read_text())
        self.assertFalse((self.root / ".claude/settings.local.json").exists())

    def test_existing_pinned_refresh_stays_pinned(self):
        (self.root / "apm.yml").write_text("name: example\ndependencies: {apm: []}\n")
        hooks.install(self.root, "pinned", False)
        before = (self.root / ".claude/settings.json").read_text()
        self.assertEqual(app.main(["install"]), 0)
        self.assertEqual((self.root / ".claude/settings.json").read_text(), before)

    def test_shared_refresh_replaces_local_one_and_keeps_foreign_handlers(self):
        self.assertEqual(app.main(["install", "example/pkg", "--local"]), 0)
        settings = self.root / ".claude/settings.local.json"
        document = json.loads(settings.read_text())
        document["hooks"]["SessionStart"].append({"hooks": [{"type": "command", "command": "example-guard"}]})
        settings.write_text(json.dumps(document))
        self.assertEqual(app.main(["install", "example/shared"]), 0)
        self.assertEqual(self.refresh_groups(".claude/settings.json"), 2)
        self.assertEqual(self.refresh_groups(".claude/settings.local.json"), 0)
        self.assertEqual(self.refresh_groups(".codex/config.toml"), 0)
        self.assertEqual(json.loads(settings.read_text())["hooks"], {"SessionStart": [{"hooks": [{"type": "command", "command": "example-guard"}]}]})

    def test_opt_out_by_flag_or_environment(self):
        self.assertEqual(app.main(["install", "example/pkg", "--local", "--no-hooks"]), 0)
        with patch.dict(os.environ, {"SUPER_APM_NO_HOOKS": "1"}):
            self.assertEqual(app.main(["install"]), 0)
        self.assertFalse((self.root / ".claude/settings.local.json").exists())
        self.assertFalse((self.root / ".codex/config.toml").exists())

    def test_dry_run_and_failed_install_add_nothing(self):
        self.local_only()
        self.assertEqual(app.main(["install", "--dry-run"]), 0)
        with patch.dict(os.environ, {"SUPER_APM_EXECUTABLE": "/usr/bin/false"}):
            self.assertNotEqual(app.main(["install"]), 0)
        self.assertFalse((self.root / ".claude/settings.local.json").exists())

    def test_tracked_local_config_is_reported_without_failing_install(self):
        self.local_only()
        settings = self.root / ".claude/settings.local.json"; settings.parent.mkdir(); settings.write_text("{}")
        subprocess.run(["git", "add", "-f", str(settings)], cwd=self.root, check=True)
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            self.assertEqual(app.main(["install"]), 0)
        self.assertIn("refresh hook was not added", errors.getvalue())
        self.assertEqual(settings.read_text(), "{}")
        self.assertFalse((self.root / ".codex/config.toml").exists())


if __name__ == "__main__": unittest.main()

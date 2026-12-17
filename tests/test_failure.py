"""One broken shared package: named, isolated, and never a reason to skip hidden dependencies."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

import super_apm as app
import super_apm_failure as failure
import super_apm_hooks as hooks

ALPHA = "acme/tools/plugins/core/skills/alpha"
BETA = "acme/tools/plugins/core/skills/beta"
BROKEN = "acme/tools/plugins/test/skills/broken"
GONE = "acme/gone/skills/x"
FAKE_TOKEN = "ghp_" + "x" * 20
SOURCES = str(Path(app.__file__).parent)

# Texts of APM 0.32.0: a failed install without a lock, wrapped at 80 columns...
FRESH = f"""  [+] github.com/{ALPHA} #default
@a1b398b7
  |-- Skill integrated -> .agents/skills/, .claude/skills/
  [x] 1 package failed:
    +- tools-broken -- Failed to download dependency acme/tools:
Subdirectory 'plugins/test/skills/broken' not found in
repository
[x] Installation failed with 1 error(s) in 28.5s. No install transaction changes
were committed.
"""
# ...a failed update with a lock, where the same package is listed twice...
LOCKED = f"""  [x] 2 packages failed:
    +- {BROKEN} -- Failed to
install github.com/{BROKEN}:
Subdirectory 'plugins/test/skills/broken' not found in
repository
    +- {BROKEN} --
{BROKEN}: integration failed
One or more direct dependencies failed validation. Run with --verbose for
details.
"""
# ...and a repository that cannot be cloned, which aborts APM before any summary.
CLONE = f"""[>] Resolving gone-x...
Error updating dependencies: Failed to clone repository acme/gone via plain HTTPS. Authentication failed for clone on github.com.
Last error: Cloning into '/tmp/x'...
remote: Repository not found.
fatal: repository 'https://user:{FAKE_TOKEN}@github.com/acme/gone.git/?key=opaque' not found
"""
BUSY = "Error: Another APM operation is still running; waited 120s. Wait for it to finish or stop it, then retry.\n"

# Behaves like APM 0.32: a full update fails on a broken package, an update that names only
# healthy ones succeeds while the broken one has a lock entry, an install needs a complete lock.
FAKE_APM = r'''
import json, os, sys
from pathlib import Path
import yaml
args = sys.argv[1:]
with open(os.environ["FAKE_APM_LOG"], "a") as log:
    log.write(json.dumps({"cwd": os.getcwd(), "args": args}) + "\n")
broken = json.loads(os.environ.get("FAKE_BROKEN", "{}"))
declared = yaml.safe_load(Path("apm.yml").read_text())["dependencies"]["apm"]
lock = Path("apm.lock.yaml")
entries = yaml.safe_load(lock.read_text())["dependencies"] if lock.exists() else []
locked = [d["repo_url"] + "/" + d["virtual_path"] for d in entries]
named = [a for a in args[1:] if not a.startswith("-")]
wanted = (named or declared) if args[0] == "update" else []
for package in declared:
    if package in broken and (package in wanted or package not in locked):
        sys.stderr.write(broken[package])
        raise SystemExit(1)
'''


class DiagnoseTests(unittest.TestCase):
    def packages(self, *references):
        return [failure.Package(r, r) for r in references]

    def test_failed_package_is_named_with_and_without_a_lock(self):
        for text in (FRESH, LOCKED):
            with self.subTest(text=text[:30]):
                outcome = failure.diagnose(text, self.packages(ALPHA, BETA, BROKEN))
                self.assertEqual(outcome.packages, {BROKEN: "folder not found in the repository"})

    def test_colours_do_not_hide_the_package(self):
        text = "\r\n".join(f"\x1b[1;31m{line}\x1b[0m" for line in LOCKED.splitlines())
        self.assertEqual(list(failure.diagnose(text, self.packages(ALPHA, BROKEN)).packages), [BROKEN])

    def test_inaccessible_repository_names_only_its_packages(self):
        outcome = failure.diagnose(CLONE, self.packages(ALPHA, GONE, "acme/gone-too/skills/y"))
        self.assertEqual(outcome.packages, {GONE: "repository not found or access denied"})

    def test_busy_apm_blames_no_package(self):
        outcome = failure.diagnose(BUSY, self.packages(ALPHA, BROKEN))
        self.assertEqual((outcome.packages, outcome.reason), ({}, "another APM operation is still running"))

    def test_same_folder_name_in_another_repository_is_not_blamed(self):
        outcome = failure.diagnose(FRESH, self.packages("other/tools/skills/broken", BROKEN))
        self.assertEqual(list(outcome.packages), [BROKEN])

    def test_unknown_reason_is_redacted_and_short(self):
        text = (f"[x] Strange fault at https://user:{FAKE_TOKEN}@example.com/path?sig=opaque-1#part with user:opaque-2@example.com "
                f"Authorization: Bearer opaque-3 token=opaque-4 {FAKE_TOKEN} opaque-5-env-value \x1b[31m" + "long " * 100)
        with patch.dict(os.environ, {"EXAMPLE_API_TOKEN": "opaque-5-env-value"}):
            reason = failure.diagnose(text, []).reason
            self.assertNotIn("opaque", failure.redact(text))
        self.assertIn("https://example.com/path", reason)
        for part in (FAKE_TOKEN, "opaque", "\x1b"):
            self.assertNotIn(part, reason)
        self.assertLessEqual(len(reason), failure.REASON_LIMIT)

    def test_credentials_in_a_manifest_address_are_not_shown(self):
        base = Path(tempfile.mkdtemp(prefix="super-apm-failure-test-"))
        (base / "apm.yml").write_text(yaml.safe_dump({"dependencies": {"apm": [f"https://user:{FAKE_TOKEN}@git.example.com/team/kit.git#v1"]}}))
        self.assertEqual([p.name for p in failure.declared(base)], ["git.example.com/team/kit"])

    def test_output_is_shown_and_captured(self):
        child = "import sys; print('to out'); print('to err', file=sys.stderr); sys.exit(5)"
        for quiet in (False, True):
            code = (f"import sys, super_apm_failure as f; from pathlib import Path; c = []\n"
                    f"r = f.run([sys.executable, '-c', {child!r}], Path('.'), {quiet}, c)\n"
                    "print(r, 'to out' in c[0] and 'to err' in c[0])")
            result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={**os.environ, "PYTHONPATH": SOURCES})
            self.assertIn("5 True", result.stdout, result.stderr)
            self.assertEqual(("to out" in result.stdout, "to err" in result.stderr), (not quiet, not quiet))

    @unittest.skipIf(os.name == "nt", "POSIX terminal fixture")
    def test_apm_still_sees_a_terminal_of_the_same_size(self):
        import fcntl
        import pty
        import struct
        import termios
        child = "import os; print('tty', os.isatty(1), os.isatty(2), os.get_terminal_size(1).columns)"
        code = f"import sys, super_apm_failure as f; from pathlib import Path\nf.run([sys.executable, '-c', {child!r}], Path('.'), False, [])"
        reader, writer = pty.openpty()
        fcntl.ioctl(writer, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 123, 0, 0))
        process = subprocess.Popen([sys.executable, "-c", code], stdout=writer, stderr=writer, stdin=subprocess.DEVNULL,
                                   env={**os.environ, "PYTHONPATH": SOURCES})
        self.assertEqual(process.wait(timeout=20), 0)
        output = os.read(reader, 4096).decode()
        os.close(writer); os.close(reader)
        self.assertIn("tty True True 123", output)


class BrokenPackageTests(unittest.TestCase):
    """Shared scope with two healthy packages and a broken one; the project's own router skill has a hidden method."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="super-apm-broken-test-")).resolve()
        self.root = self.base / "project"; self.root.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.calls = self.base / "calls.jsonl"
        fake = self.base / "apm"
        fake.write_text(f"#!{sys.executable}" + FAKE_APM); fake.chmod(0o755)
        self.manifest(ALPHA, BROKEN, BETA)
        router = self.root / ".apm/skills/router"
        (router / "vendor/notes").mkdir(parents=True)
        (router / "vendor/notes/SKILL.md").write_text("---\nname: notes\n---\n")
        (router / "apm.yml").write_text(yaml.safe_dump({"name": "router", "super-apm": {"hidden": {"dependencies": [{"path": "./vendor/notes"}]}}}))
        self.method = self.root / ".apm-hidden/router/notes/METHOD.md"
        self.local = self.root / ".apm-local"; self.local.mkdir()
        (self.local / "apm.yml").write_text("name: local\ndependencies: {apm: []}\n")
        self.trashed = []
        self.old_cwd = Path.cwd(); os.chdir(self.root)
        self.patches = [patch.dict(os.environ, {"SUPER_APM_EXECUTABLE": str(fake), "FAKE_APM_LOG": str(self.calls), "SUPER_APM_NO_HOOKS": "1"}),
                        patch.object(app, "trash", self.fake_trash)]
        for item in self.patches:
            item.start()
        self.broken({BROKEN: LOCKED})
        self.out, self.err = io.StringIO(), io.StringIO()
        self.redirects = [contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err)]
        for item in self.redirects:
            item.__enter__()

    def tearDown(self):
        for item in reversed(self.redirects):
            item.__exit__(None, None, None)
        for item in self.patches:
            item.stop()
        os.chdir(self.old_cwd)

    def fake_trash(self, path):
        shutil.move(str(path), str(self.base / f"trash-{len(self.trashed)}"))
        self.trashed.append(path.name)

    def broken(self, texts):
        os.environ["FAKE_BROKEN"] = json.dumps(texts)

    def manifest(self, *packages):
        (self.root / "apm.yml").write_text(yaml.safe_dump({"name": "example", "dependencies": {"apm": list(packages)}}))

    def lock(self, *packages):
        entries = [{"repo_url": "/".join(p.split("/")[:2]), "virtual_path": "/".join(p.split("/")[2:]),
                    "name": p.split("/")[-1], "host": "github.com"} for p in packages]
        (self.root / "apm.lock.yaml").write_text(yaml.safe_dump({"dependencies": entries}))

    def new_calls(self, folder=None):
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.calls.write_text("")
        return [c["args"] for c in calls if Path(c["cwd"]) == (folder or self.root)]

    def worker(self):
        with patch.dict(os.environ, {"SUPER_APM_QUIET": "1"}):
            return hooks.worker(["--project", str(self.root)])

    def state(self):
        return json.loads((self.local / hooks.STATE).read_text())

    def test_manual_install_without_lock_installs_everything_independent(self):
        self.broken({BROKEN: FRESH})
        self.assertEqual(app.main(["install"]), 1)
        self.assertTrue(self.method.is_file())
        self.assertIn(f"shared packages were not installed: {BROKEN}: folder not found in the repository", self.err.getvalue())
        self.assertEqual([c["args"][0] for c in map(json.loads, self.calls.read_text().splitlines())], ["install", "install"])
        self.assertEqual(self.new_calls(self.local), [["install", "--no-trust-bin"]])

    def test_manual_update_refreshes_the_other_locked_packages(self):
        self.lock(ALPHA, BROKEN, BETA)
        self.assertEqual(app.main(["update", "--yes"]), 1)
        self.assertEqual(self.new_calls(), [["update", "--yes"], ["update", ALPHA, BETA, "--yes"]])
        self.assertIn("the other shared packages were updated", self.err.getvalue())
        self.assertTrue(self.method.is_file())

    def test_update_that_asks_questions_is_not_repeated(self):
        self.lock(ALPHA, BROKEN, BETA)
        self.assertEqual(app.main(["update"]), 1)
        self.assertEqual(self.new_calls(), [["update"]])
        self.assertIn(BROKEN, self.err.getvalue())

    def test_second_broken_package_is_found_on_the_retry(self):
        self.lock(ALPHA, BROKEN, BETA)
        self.broken({BROKEN: LOCKED, BETA: LOCKED.replace(BROKEN, BETA)})
        self.assertEqual(app.main(["update", "--yes"]), 1)
        self.assertEqual(self.new_calls()[-1], ["update", ALPHA, "--yes"])
        self.assertIn(BROKEN, self.err.getvalue())
        self.assertIn(BETA, self.err.getvalue())

    def test_new_inaccessible_package_allows_no_partial_update(self):
        self.lock(ALPHA, BETA)
        self.assertEqual(app.main(["update", "--yes"]), 1)
        self.assertEqual(self.new_calls(), [["update", "--yes"]])

    def test_failed_run_never_retires_hidden_dependencies(self):
        self.assertEqual(app.reconcile_hidden(self.root, "shared"), 1)
        shutil.move(str(self.root / ".apm/skills/router"), str(self.base / "router"))
        self.assertEqual(app.main(["install"]), 1)
        self.assertEqual(self.worker(), 1)
        self.assertTrue(self.method.is_file())
        self.assertEqual(self.trashed, [])

    def test_shared_failure_is_reported_when_the_local_scope_stops_too(self):
        def deploy(root, scope, args):
            if scope == "local":
                raise app.Error("local stop")
            return failure.Outcome(1, {BROKEN: "example reason"})
        with patch.object(app, "deploy", deploy):
            self.assertEqual(app.main(["install"]), 1)
        self.assertIn(f"{BROKEN}: example reason", self.err.getvalue())
        self.assertIn("local stop", self.err.getvalue())

    def test_background_refresh_names_the_package_and_installs_hidden(self):
        self.broken({BROKEN: FRESH})
        self.assertEqual(self.worker(), 1)
        self.assertTrue(self.method.is_file())
        state = self.state()
        self.assertEqual((state["status"], state["results"]), ("failed", {"shared": 1, "local": 0}))
        self.assertNotIn("shared_updated_at", state)
        self.assertIn(f"[super-apm] shared packages not refreshed: {BROKEN}: folder not found in the repository", self.out.getvalue())
        self.assertNotIn("Skill integrated", self.out.getvalue())
        self.assertIn(BROKEN, hooks.failure_notice(state)["systemMessage"])

    def test_background_partial_update_waits_a_day_and_stays_visible(self):
        self.lock(ALPHA, BROKEN, BETA)
        self.assertEqual(self.worker(), 1)
        self.assertEqual(self.new_calls(), [["update", "--yes"], ["update", ALPHA, BETA, "--yes"]])
        self.assertIn("the others were updated", self.out.getvalue())
        self.assertEqual(self.worker(), 0)
        self.assertEqual(self.new_calls(), [["install"]])
        self.out.truncate(0)
        app.main(["status"])
        self.assertIn(f"{BROKEN}: folder not found", self.out.getvalue())
        state = self.state()
        state["shared_updated_at"] -= 86400
        (self.local / hooks.STATE).write_text(json.dumps(state))
        self.broken({})
        self.assertEqual(self.worker(), 0)
        self.assertEqual(self.new_calls(), [["update", "--yes"]])
        self.assertEqual(self.state()["failures"], {})

    def test_recorded_failure_goes_when_the_package_leaves_the_manifest(self):
        self.lock(ALPHA, BROKEN, BETA)
        self.worker()
        self.manifest(ALPHA, BETA)
        self.assertEqual(app.main(["install"]), 0)
        self.assertEqual(self.state()["failures"], {})

    def test_background_log_and_state_hold_no_secrets(self):
        self.manifest(ALPHA, GONE)
        self.broken({GONE: CLONE})
        self.assertEqual(self.worker(), 1)
        written = self.out.getvalue() + self.err.getvalue() + (self.local / hooks.STATE).read_text()
        self.assertIn(f"{GONE}: repository not found or access denied", written)
        self.assertNotIn(FAKE_TOKEN, written)
        self.assertNotIn("opaque", written)

    def test_background_busy_apm_still_installs_hidden(self):
        self.lock(ALPHA, BROKEN, BETA)
        self.broken({BROKEN: BUSY})
        self.assertEqual(self.worker(), 1)
        self.assertEqual(self.new_calls(), [["update", "--yes"]])
        self.assertTrue(self.method.is_file())
        self.assertIn("shared packages not refreshed: another APM operation is still running", self.out.getvalue())

    def test_notice_for_state_of_an_older_release_is_unchanged(self):
        self.assertEqual(hooks.failure_notice({"status": "failed"})["systemMessage"],
                         "super-apm: the previous background package refresh failed. Run super-apm status and retry super-apm install in this project.")


if __name__ == "__main__":
    unittest.main()

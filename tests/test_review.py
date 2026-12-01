"""Reviewed package versions: manifest commands and session-hook notices."""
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

import yaml

import super_apm as app
import super_apm_hooks as hooks
import super_apm_review as review

SKILL = "example-org/skills/plugins/example/skills/refactoring"
TRUSTED = "own-org/hub/integrations/tracker"
OLD_COMMIT, NEW_COMMIT = "a" * 40, "b" * 40


def dependency(repo, path, commit, content):
    return {"repo_url": repo, "host": "github.com", "virtual_path": path, "resolved_commit": commit, "content_hash": f"sha256:{content}"}


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="super-apm-review-test-")).resolve()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.local = self.root / ".apm-local"; self.local.mkdir()
        (self.root / "apm.yml").write_text("name: example\ndependencies: {apm: []}\n")
        self.lock(OLD_COMMIT, "1111")
        self.quiet = contextlib.redirect_stdout(io.StringIO()); self.quiet.__enter__()
        # A live worker short-circuits the launch, so session-start tests never spawn a process.
        (self.local / hooks.STATE).write_text(json.dumps({"pid": os.getpid(), "started_at": time.time()}))

    def tearDown(self): self.quiet.__exit__(None, None, None)

    def lock(self, commit, content, extra=()):
        dependencies = [dependency("example-org/skills", "plugins/example/skills/refactoring", commit, content),
                        dependency("own-org/hub", "integrations/tracker", commit, "9999"),
                        {"local_path": "./tools/own", "source": "local"}, *extra]
        (self.root / "apm.lock.yaml").write_text(yaml.safe_dump({"lockfile_version": "1", "dependencies": dependencies}))

    def session_start(self, session="s1"):
        output = io.StringIO()
        with patch.object(subprocess, "Popen") as spawn, contextlib.redirect_stdout(output):
            hooks.schedule(self.root, [], {"session_id": session})
            spawn.assert_not_called()
        return json.loads(output.getvalue()) if output.getvalue() else None

    def prompt(self, session="s1"):
        output = io.StringIO()
        with patch.object(hooks.shutil, "which", return_value="/example/apm"), patch("sys.stdin", io.StringIO(json.dumps({"prompt": "work", "session_id": session}))), contextlib.redirect_stdout(output):
            hooks.prompt(self.root)
        return json.loads(output.getvalue()) if output.getvalue() else None

    def test_without_manifest_every_remote_package_is_unreviewed(self):
        self.assertEqual([row["state"] for row in review.states(self.root)], ["new", "new"])
        output = self.session_start()
        self.assertIn(SKILL, output["systemMessage"])
        self.assertIn(TRUSTED, output["systemMessage"])
        self.assertIn(f"https://github.com/own-org/hub/tree/{OLD_COMMIT}/integrations/tracker", output["systemMessage"])
        self.assertIsNone(self.prompt())
        self.assertFalse((self.root / review.MANIFEST).exists())

    def test_trust_and_approve_create_the_manifest(self):
        review.trust(self.root, ["own-org/*"])
        self.assertEqual([row["id"] for row in review.pending(self.root)], [SKILL])
        review.approve(self.root, [SKILL], False)
        self.assertIsNone(self.session_start())
        manifest = yaml.safe_load((self.root / review.MANIFEST).read_text())
        self.assertEqual(manifest["trusted"], ["own-org/*"])
        with self.assertRaises(review.ReviewError): review.trust(self.root, [])

    def test_long_lists_are_cut_for_the_session_notice(self):
        extra = [dependency(f"vendor/pkg{index}", "", NEW_COMMIT, str(index)) for index in range(12)]
        self.lock(OLD_COMMIT, "1111", extra)
        message = self.session_start()["systemMessage"]
        self.assertIn("14 shared package(s)", message)
        self.assertIn("… and 4 more: super-apm review", message)

    def test_init_records_remote_packages_except_trusted(self):
        review.init(self.root, ["own-org/*"])
        manifest = yaml.safe_load((self.root / review.MANIFEST).read_text())
        self.assertEqual(manifest["trusted"], ["own-org/*"])
        self.assertEqual(manifest["packages"], {SKILL: {"content_hash": "sha256:1111", "resolved_commit": OLD_COMMIT}})
        self.assertIsNone(self.session_start())
        with self.assertRaises(review.ReviewError): review.init(self.root, [])

    def test_moved_commit_with_same_content_stays_reviewed(self):
        review.init(self.root, ["own-org/*"])
        self.lock(NEW_COMMIT, "1111")
        self.assertEqual([row["state"] for row in review.states(self.root)], ["reviewed", "trusted"])
        self.assertIsNone(self.session_start())

    def test_changed_content_is_reported_with_diff_and_cleared_by_approve(self):
        review.init(self.root, ["own-org/*"])
        self.lock(NEW_COMMIT, "2222")
        output = self.session_start()
        compare = f"https://github.com/example-org/skills/compare/{OLD_COMMIT}...{NEW_COMMIT}"
        self.assertIn(compare, output["systemMessage"])
        self.assertIn(f"{SKILL}: aaaaaaa → bbbbbbb", output["systemMessage"])
        self.assertEqual(output["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("Do not use their skills", output["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn(TRUSTED, output["systemMessage"])
        review.approve(self.root, [f"https://github.com/{SKILL}"], False)
        self.assertIsNone(self.session_start("s2"))
        entry = yaml.safe_load((self.root / review.MANIFEST).read_text())["packages"][SKILL]
        self.assertEqual(entry, {"content_hash": "sha256:2222", "resolved_commit": NEW_COMMIT})

    def test_new_transitive_package_links_its_tree(self):
        review.init(self.root, ["own-org/*"])
        self.lock(OLD_COMMIT, "1111", [dict(dependency("third/party", "", NEW_COMMIT, "3333"), depth=2, resolved_by="x")])
        row = review.pending(self.root)[0]
        self.assertEqual((row["id"], row["state"]), ("third/party", "new"))
        self.assertEqual(row["link"], f"https://github.com/third/party/tree/{NEW_COMMIT}")
        self.assertIn("not reviewed yet", self.session_start()["systemMessage"])

    def test_every_session_start_repeats_but_prompts_report_only_unseen_versions(self):
        review.init(self.root, ["own-org/*"])
        self.lock(NEW_COMMIT, "2222")
        self.assertIsNotNone(self.session_start("s1"))
        self.assertIsNone(self.prompt("s1"))
        self.assertIsNotNone(self.session_start("s2"))
        self.lock(NEW_COMMIT, "3333")
        output = self.prompt("s1")
        self.assertIn(SKILL, output["systemMessage"])
        self.assertEqual(output["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIsNone(self.prompt("s1"))
        self.assertIsNone(self.prompt(None))

    def test_refresh_failure_and_review_share_one_message(self):
        review.init(self.root, ["own-org/*"])
        self.lock(NEW_COMMIT, "2222")
        (self.local / hooks.STATE).write_text(json.dumps({"status": "failed", "finished_at": 1, "pid": os.getpid(), "started_at": time.time()}))
        output = self.session_start()
        self.assertIn("previous background package refresh failed", output["systemMessage"])
        self.assertIn(SKILL, output["systemMessage"])

    def test_broken_manifest_is_reported_at_start_and_silent_on_prompt(self):
        (self.root / review.MANIFEST).write_text("packages: [not, a, mapping]\n")
        self.assertIn("cannot check reviewed package versions", self.session_start()["systemMessage"])
        self.assertIsNone(self.prompt())

    def test_approve_rejects_unknown_reviewed_and_empty_requests(self):
        review.init(self.root, [])
        with self.assertRaises(review.ReviewError): review.approve(self.root, [], False)
        with self.assertRaises(review.ReviewError): review.approve(self.root, ["nobody/nothing"], False)
        with self.assertRaises(review.ReviewError): review.approve(self.root, [SKILL], False)

    def test_cli_report_exit_code_and_approve_all(self):
        review.init(self.root, ["own-org/*"])
        self.lock(NEW_COMMIT, "2222")
        with patch.object(app, "project_root", return_value=self.root):
            self.assertEqual(app.main(["review"]), 1)
            self.assertEqual(app.main(["review", "approve", "--all"]), 0)
            self.assertEqual(app.main(["review"]), 0)
            self.assertEqual(app.main(["review", "--local"]), 1)
            self.assertEqual(app.main(["review", "init", "--trust"]), 1)
            self.assertEqual(app.main(["review", "trust", "third/*"]), 0)


if __name__ == "__main__":
    unittest.main()

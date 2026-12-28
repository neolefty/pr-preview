"""Tests for the preview reconciler. Run: python3 -m unittest"""

import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import reconcile
from reconcile import Config, write_caddy_block


class ReconcilerTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def config(self, key: str, **extra) -> Config:
        path = self.dir / "demo.json"
        path.write_text(json.dumps({
            "project": "demo",
            "repo": "example/demo",
            "host_template": "{project}-pr-{pr}.preview.example.test",
            "port_base": 15000,
            "internal_port": 8080,
            "preview_key": key,
            "caddy_dir": str(self.dir),
            "state_dir": str(self.dir),
            **extra,
        }))
        return Config(str(path))


class GateTest(ReconcilerTestCase):
    def test_cookie_must_match_exactly(self):
        cfg = self.config("0123abcd")
        write_caddy_block(cfg, 7)
        block = cfg.caddy_file(7).read_text()
        pattern = re.search(r"header_regexp Cookie `(.*)`", block).group(1)

        for cookie in ("pp=0123abcd", "a=1; pp=0123abcd", "pp=0123abcd; b=2",
                       "a=1; pp=0123abcd; b=2", "pp=other; pp=0123abcd"):
            self.assertRegex(cookie, pattern)
        for cookie in ("", "pp=", "pp=other", "xpp=0123abcd", "a=1; xpp=0123abcd",
                       "pp=0123abcdextra", "a=pp=0123abcd"):
            self.assertNotRegex(cookie, pattern)

    def test_redirect_stays_on_the_preview_host(self):
        cfg = self.config("0123abcd")
        write_caddy_block(cfg, 7)
        self.assertIn("redir * https://demo-pr-7.preview.example.test{path}\n",
                      cfg.caddy_file(7).read_text())

    def test_rejects_keys_that_would_need_escaping(self):
        self.config("aZ09_-")
        for key in ("", "a b", "a&b", "a.b", "a;b", "a`b", "a{b}", "abc\n", "__é__"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.config(key)

    def test_unlocked_previews_have_no_gate_or_key(self):
        cfg = self.config("0123abcd", locked=False)
        write_caddy_block(cfg, 7)
        block = cfg.caddy_file(7).read_text()
        self.assertIn("demo-pr-7.preview.example.test {", block)
        self.assertIn("reverse_proxy localhost:15007", block)
        self.assertNotIn("401", block)
        self.assertNotIn("0123abcd", block)
        self.assertEqual(cfg.url(7), "https://demo-pr-7.preview.example.test/")

    def test_reloads_do_not_cut_websockets(self):
        for locked in (True, False):
            with self.subTest(locked=locked):
                cfg = self.config("0123abcd", locked=locked)
                write_caddy_block(cfg, 7)
                self.assertRegex(cfg.caddy_file(7).read_text(),
                                 r"reverse_proxy localhost:15007 \{\s+stream_close_delay 24h\s+\}")

    def test_changing_the_lock_rewrites_the_site_block(self):
        self.assertTrue(write_caddy_block(self.config("0123abcd"), 7))
        self.assertFalse(write_caddy_block(self.config("0123abcd", locked=True), 7))
        self.assertTrue(write_caddy_block(self.config("0123abcd", locked=False), 7))
        self.assertTrue(write_caddy_block(self.config("0123abcd"), 7))

    def test_build_args_reach_docker_build(self):
        cfg = self.config("0123abcd", build_args={"TOKEN": "pk.x", "BOUNDS": '{"a": 1}'})
        (self.dir / "repo.git").mkdir()
        done = mock.Mock(returncode=0, stdout="a" * 40)
        with (mock.patch.object(reconcile, "try_run", return_value=done),
              mock.patch.object(reconcile, "run", return_value=done),
              mock.patch.object(reconcile.subprocess, "Popen"),
              mock.patch.object(reconcile.subprocess, "run", return_value=done) as build):
            reconcile.build_image(cfg, 7, "a" * 40)
        cmd = build.call_args.args[0]
        self.assertEqual([cmd[i + 1] for i, a in enumerate(cmd) if a == "--build-arg"],
                         ["TOKEN=pk.x", 'BOUNDS={"a": 1}'])
        self.assertEqual(cmd[-1], "-")

    def test_rejects_unfilled_build_args(self):
        with self.assertRaisesRegex(ValueError, "build_args.TOKEN"):
            self.config("0123abcd", build_args={"TOKEN": "__TOKEN__"})

    def test_failed_clone_is_retried_on_the_next_run(self):
        cfg = self.config("0123abcd")
        with (mock.patch.object(reconcile, "open_prs",
                                return_value={7: {"sha": "a" * 40, "branch": "b"}}),
              mock.patch.object(reconcile, "running_previews", return_value={}),
              mock.patch.object(reconcile, "try_run", return_value=None),
              mock.patch.object(reconcile, "upsert_comment") as comment,
              self.assertRaises(SystemExit)):
            reconcile.reconcile(cfg)
        comment.assert_not_called()
        self.assertFalse((self.dir / "state.json").exists())


class IndexTest(ReconcilerTestCase):
    SHA, OLD = "a" * 40, "b" * 40

    def publish(self, containers: dict, failed: dict | None = None, title: str = "A title",
                index: bool = True, reload_ok: bool = True, project: dict | None = None,
                visibility: str | None = "PUBLIC",
                **index_settings) -> str:
        cfg = self.config("0123abcd", **(project or {}))
        if index:
            (self.dir / "index.json").write_text(json.dumps({
                "host": "index.preview.example.test", "index_key": "indexkey",
                "dir": str(self.dir), **index_settings,
            }))
        prs = {7: {"sha": self.SHA, "branch": "b", "title": title}}
        self.reload = mock.Mock(return_value=mock.Mock() if reload_ok else None)

        def run(cmd):
            if cmd[0] == "gh":
                return visibility and mock.Mock(stdout=visibility + "\n")
            return self.reload(cmd)

        with (mock.patch.object(reconcile, "running_previews", return_value=containers),
              mock.patch.object(reconcile, "try_run", side_effect=run)):
            reconcile.publish_index(cfg, prs, failed or {})
        page = self.dir / "www" / "index.html"
        return page.read_text() if page.exists() else ""

    def container(self, sha: str, state: str = "running") -> dict:
        return {7: {"sha": sha, "state": state, "created": "2026-12-27 13:43:02 -0500 EST"}}

    def test_running_preview_links_to_pr_and_preview(self):
        page = self.publish(self.container(self.SHA))
        self.assertIn("https://github.com/example/demo/pull/7", page)
        self.assertIn("https://demo-pr-7.preview.example.test/?pp=0123abcd", page)
        self.assertIn("2026-12-27 18:43 UTC", page)
        self.assertNotIn("still serving", page)

    def test_failed_build_still_links_to_the_old_version(self):
        page = self.publish(self.container(self.OLD), {"7": self.SHA})
        self.assertIn("deploy failed", page)
        self.assertIn("still serving <code>bbbbbbb</code>", page)
        self.assertIn("Open preview", page)

    def test_no_preview_link_when_nothing_is_running(self):
        for containers in ({}, self.container(self.SHA, "exited")):
            with self.subTest(containers=containers):
                self.assertNotIn("?pp=", self.publish(containers))

    def test_escapes_titles(self):
        page = self.publish({}, title="<script>alert(1)</script>")
        self.assertNotIn("<script>alert", page)
        self.assertIn("&lt;script&gt;alert", page)

    def test_keeps_other_projects_and_reloads_caddy_only_once(self):
        self.publish({})
        self.reload.assert_called_once()
        (self.dir / "status" / "other.json").write_text(json.dumps({
            "project": "other", "repo": "example/other", "previews": [],
            "checked": "2026-12-27T00:00:00+00:00"}))
        page = self.publish({})
        self.reload.assert_not_called()
        self.assertIn("example/other", page)
        self.assertIn("No open PRs", page)

    def test_gate_uses_the_index_key(self):
        self.publish(self.container(self.SHA), locked=True)
        block = (self.dir / "00-index.caddy").read_text()
        self.assertIn("pp=indexkey; Path=/", block)
        self.assertNotIn("0123abcd", block)

    def test_open_page_has_no_gate(self):
        self.publish({}, locked=False)
        block = (self.dir / "00-index.caddy").read_text()
        self.assertNotIn("pp=", block)
        self.assertNotIn("401", block)
        self.assertIn("file_server", block)

    def test_open_page_leaves_out_private_preview_links(self):
        up = self.container(self.SHA)
        for project, visibility, shown in (
            ({}, "PUBLIC", True), ({}, "PRIVATE", False), ({}, None, False),
            ({"private": False}, "PRIVATE", True), ({"private": True}, "PUBLIC", False),
        ):
            with self.subTest(project=project, visibility=visibility):
                page = self.publish(up, project=project, visibility=visibility)
                self.assertEqual("?pp=0123abcd" in page, shown)
                self.assertEqual("Open preview" in page, shown)
                self.assertEqual("demo-pr-7.preview.example.test" in page, shown)
                self.assertEqual("link is in the PR comment" in page, not shown)

    def test_unlocked_private_previews_are_linked(self):
        up = self.container(self.SHA)
        page = self.publish(up, visibility="PRIVATE", project={"locked": False})
        self.assertNotIn("link is in the PR comment", page)
        self.assertIn('href="https://demo-pr-7.preview.example.test/"', page)

    def test_unlocking_hides_keys_in_status_files_from_older_versions(self):
        self.publish(self.container(self.SHA))
        status = json.loads((self.dir / "status" / "demo.json").read_text())
        del status["private"]
        status["project"] = "older"
        (self.dir / "status" / "older.json").write_text(json.dumps(status))
        self.assertNotIn("0123abcd", self.publish({}, locked=False))

    def test_private_keys_wait_for_the_lock(self):
        up = self.container(self.SHA)
        self.publish(up, visibility="PRIVATE")
        with self.assertRaises(RuntimeError):
            self.publish(up, visibility="PRIVATE", locked=True, reload_ok=False)
        self.assertNotIn("0123abcd", (self.dir / "www" / "index.html").read_text())
        self.assertIn("0123abcd", self.publish(up, visibility="PRIVATE", locked=True))
        self.reload.assert_called_once()  # the failed reload is retried

    def test_no_index_config_means_no_page(self):
        self.assertEqual(self.publish({}, index=False), "")
        self.assertFalse((self.dir / "00-index.caddy").exists())


if __name__ == "__main__":
    unittest.main()

"""Tests for the preview reconciler. Run: python3 -m unittest"""

import json
import re
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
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

    def test_container_is_told_its_commit(self):
        cfg = self.config("0123abcd", env={"PREVIEW_COMMIT": "wrong"})
        with (mock.patch.object(reconcile, "try_run") as run,
              mock.patch.object(reconcile.subprocess, "run")):
            reconcile.start_container(cfg, 7, "a" * 40, "tag")
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[-3:], ["-e", "PREVIEW_COMMIT=" + "a" * 40, "tag"])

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


class HealthTest(ReconcilerTestCase):
    """wait_until_healthy against a real local server, with a scripted container."""

    def serve(self, status: int) -> int:
        outer, self.hosts = self, set()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.hosts.add(self.headers["Host"])
                self.send_response(status if self.path == "/" else 204)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server.server_port

    def wait(self, port: int, containers=(("running", 0),), settle: float = 0.02,
             **extra) -> str | None:
        cfg = self.config("0123abcd", port_base=port - 7, **{"health_timeout": 0.1, **extra})
        self.inspected = 0

        def inspect(cfg, pr):
            self.inspected += 1
            return containers[min(self.inspected, len(containers)) - 1]

        with (mock.patch.object(reconcile, "inspect_container", side_effect=inspect),
              mock.patch.object(reconcile, "SETTLE", settle),
              mock.patch.object(reconcile, "PROBE_TIMEOUT", 0.05),
              mock.patch.object(reconcile.time, "sleep",
                                side_effect=lambda s: threading.Event().wait(s / 50))):
            return reconcile.wait_until_healthy(cfg, 7)

    def test_defaults_suit_configs_without_the_settings(self):
        cfg = self.config("0123abcd")
        self.assertEqual((cfg.health_path, cfg.health_timeout), ("/", 60))
        for path in ("", "healthz", "/a b", "/a\r\nX: y"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.config("0123abcd", health_path=path)

        for timeout in ("90", 0, -1, None, True):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                self.config("0123abcd", health_timeout=timeout)

    def test_sends_the_preview_hostname(self):
        self.wait(self.serve(200))
        self.assertEqual(self.hosts, {"demo-pr-7.preview.example.test"})

    def test_removed_container_ends_the_wait(self):
        self.assertEqual(self.wait(self.serve(500), [("running", 0), ("missing", 0)],
                                   health_timeout=60), reconcile.GONE)

    def test_success_and_redirects_are_healthy(self):
        for status in (200, 302):
            with self.subTest(status=status):
                self.assertIsNone(self.wait(self.serve(status)))

    def test_errors_are_not_healthy(self):
        for status in (404, 500, 502):
            with self.subTest(status=status):
                self.assertIn(f"HTTP {status}", self.wait(self.serve(status)))

    def test_uses_the_configured_path(self):
        self.assertIsNone(self.wait(self.serve(500), health_path="/healthz"))

    def test_hung_app_times_out(self):
        listener = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)  # never accepts
        self.addCleanup(listener.server_close)
        self.assertIn("no response", self.wait(listener.server_port))

    def test_crash_loop_ends_the_wait_early(self):
        problem = self.wait(self.serve(500), [("running", n) for n in range(9)],
                            health_timeout=60)
        self.assertEqual(problem, "the app keeps crashing")

    def test_answering_between_crashes_is_not_healthy(self):
        problem = self.wait(self.serve(200), [("running", n) for n in range(9)])
        self.assertEqual(problem, "the app keeps crashing")

    def test_crashing_soon_after_answering_is_not_healthy(self):
        problem = self.wait(self.serve(200), [("running", n) for n in (0, 0, 0, 1, 2, 3)],
                            settle=60)
        self.assertEqual(problem, "the app keeps crashing")

    def test_earlier_restarts_do_not_count(self):
        self.assertIsNone(self.wait(self.serve(200), [("running", 9)]))


class ReconcileTest(ReconcilerTestCase):
    SHA, OLD = "a" * 40, "b" * 40

    def reconcile(self, container: tuple[str, str] | None, problem: str | None = None,
                  state: dict | None = None, started: bool = True,
                  restarts: int = 0, built: str = SHA) -> None:
        """One run with PR 7 at SHA; container is (sha, state) of what is there already."""
        cfg = self.config("0123abcd")
        if state is not None:
            (self.dir / "state.json").write_text(json.dumps(state))
        actual = {7: {"sha": container[0], "state": container[1]}} if container else {}
        patches = {
            "open_prs": mock.Mock(return_value={7: {"sha": self.SHA, "branch": "b"}}),
            "running_previews": mock.Mock(return_value=actual),
            "build_image": mock.Mock(return_value=("tag", built)),
            "start_container": mock.Mock(return_value=started),
            "wait_until_healthy": mock.Mock(
                **({"side_effect": problem} if isinstance(problem, type)
                   else {"return_value": problem})),
            "inspect_container": mock.Mock(return_value=("running", restarts)),
            "stop_container": mock.Mock(),
            "upsert_comment": mock.Mock(),
            "try_run": mock.Mock(),
        }
        self.mocks = patches
        with (mock.patch.multiple(reconcile, **patches),
              mock.patch.object(reconcile.subprocess, "run")):
            reconcile.reconcile(cfg)

    def saved(self) -> dict:
        return json.loads((self.dir / "state.json").read_text())

    def comment(self) -> str:
        self.mocks["upsert_comment"].assert_called_once()
        return self.mocks["upsert_comment"].call_args.args[2]

    def assert_left_alone(self):
        for name in ("build_image", "wait_until_healthy", "upsert_comment"):
            self.mocks[name].assert_not_called()

    def test_healthy_app_is_deployed_and_then_left_alone(self):
        self.reconcile(None)
        self.assertIn("Deployed `aaaaaaa`", self.comment())
        self.assertEqual(self.saved(), {"failed": {}, "healthy": {"7": self.SHA},
                                        "restarts": {"7": 0}})
        self.reconcile((self.SHA, "running"))
        self.assert_left_alone()

    def test_failed_app_is_stopped_and_stays_failed(self):
        self.reconcile((self.OLD, "running"), "the app keeps crashing",
                       {"failed": {}, "healthy": {"7": self.OLD}})
        self.assertIn("is down: the app keeps crashing", self.comment())
        self.assertIn("docker logs pp-demo-pr7", self.comment())
        self.assertNotIn("Deployed", self.comment())
        self.mocks["stop_container"].assert_called_once()
        self.assertEqual(self.saved()["failed"], {"7": self.SHA})
        self.assertEqual(self.saved()["healthy"], {})
        for state in ("exited", "running"):  # running: stopping it didn't work
            with self.subTest(state=state):
                self.reconcile((self.SHA, state))
                self.assert_left_alone()
                self.assertEqual(self.saved()["failed"], {"7": self.SHA})

    def test_new_push_after_a_failure_is_deployed(self):
        self.reconcile((self.OLD, "exited"), state={"failed": {"7": self.OLD}})
        self.assertEqual(self.saved()["failed"], {})
        self.assertEqual(self.saved()["healthy"], {"7": self.SHA})

    def test_run_cut_short_during_the_check_is_checked_again(self):
        # Same SHA as an earlier healthy container, which must not vouch for the new one.
        with self.assertRaises(KeyboardInterrupt):
            self.reconcile(None, KeyboardInterrupt, {"failed": {}, "healthy": {"7": self.SHA}})
        self.reconcile((self.SHA, "running"), "the app keeps crashing")
        self.mocks["build_image"].assert_not_called()
        self.assertIn("is down", self.comment())

    def test_running_preview_from_an_older_version_is_checked_not_rebuilt(self):
        self.reconcile((self.SHA, "running"), state={"failed": {}})
        self.mocks["build_image"].assert_not_called()
        self.assertEqual(self.saved()["healthy"], {"7": self.SHA})

    def test_app_that_starts_crashing_later_is_checked_again(self):
        self.reconcile((self.SHA, "restarting"), "the app keeps crashing",
                       {"failed": {}, "healthy": {"7": self.SHA}})
        self.mocks["build_image"].assert_not_called()
        self.assertEqual(self.saved()["failed"], {"7": self.SHA})
        self.assertEqual(self.saved()["healthy"], {})

    def test_app_that_answers_between_crashes_fails_on_a_later_run(self):
        for state in ("running", "restarting"):
            with self.subTest(state=state):
                self.reconcile(None, state={}, restarts=1)
                self.reconcile((self.SHA, state), restarts=2)  # one crash is forgiven
                self.assertEqual(self.saved()["failed"], {})
                self.reconcile((self.SHA, state), restarts=4)
                self.assertIn("is down: the app keeps crashing", self.comment())
                self.mocks["stop_container"].assert_called_once()
                self.assertEqual(self.saved()["failed"], {"7": self.SHA})

    def test_container_removed_during_the_check_is_deployed_again(self):
        self.reconcile(None, reconcile.GONE)
        self.mocks["upsert_comment"].assert_not_called()
        self.assertEqual(self.saved()["failed"], {})
        self.reconcile(None)
        self.mocks["build_image"].assert_called_once()

    def test_push_during_the_run_is_recorded_as_the_commit_built(self):
        self.reconcile(None, built="c" * 40)
        self.assertEqual(self.mocks["start_container"].call_args.args[2], "c" * 40)
        self.assertIn("Deployed `ccccccc`", self.comment())
        self.assertEqual(self.saved()["healthy"], {"7": "c" * 40})

    def test_container_that_cannot_start_is_not_checked(self):
        self.reconcile(None, started=False)
        self.mocks["wait_until_healthy"].assert_not_called()
        self.assertIn("port 15007 already in use", self.comment())
        self.assertEqual(self.saved()["failed"], {"7": self.SHA})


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

    def test_failed_app_is_named_and_not_linked(self):
        for state in ("exited", "running"):
            with self.subTest(state=state):
                page = self.publish(self.container(self.SHA, state), {"7": self.SHA})
                self.assertIn("app failed to start", page)
                self.assertNotIn("Open preview", page)

    def test_container_that_never_ran_is_not_blamed_on_the_app(self):
        page = self.publish(self.container(self.SHA, "created"), {"7": self.SHA})
        self.assertIn("deploy failed", page)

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

    def list_only(self) -> Config:
        path = self.dir / "tool.json"
        path.write_text(json.dumps({
            "project": "tool", "repo": "example/tool", "preview": False,
            "caddy_dir": str(self.dir), "state_dir": str(self.dir)}))
        (self.dir / "index.json").write_text(json.dumps({
            "host": "index.preview.example.test", "index_key": "indexkey",
            "dir": str(self.dir)}))
        return Config(str(path))

    def reconcile_list_only(self, containers: dict) -> tuple[str, mock.Mock]:
        prs = [{"number": n, "title": f"PR {n}", "headRefOid": self.SHA, "headRefName": "b",
                "isCrossRepository": n == 8} for n in (7, 8)]
        with (mock.patch.object(reconcile, "run", return_value=mock.Mock(stdout=json.dumps(prs))),
              mock.patch.object(reconcile, "running_previews", return_value=containers),
              mock.patch.object(reconcile, "try_run", return_value=mock.Mock(stdout="PUBLIC\n")),
              mock.patch.object(reconcile.subprocess, "run"),
              mock.patch.object(reconcile, "build_image") as build,
              mock.patch.object(reconcile, "upsert_comment") as comment,
              mock.patch.object(reconcile, "remove_preview") as remove):
            reconcile.reconcile(self.list_only())
        build.assert_not_called()
        comment.assert_not_called()
        return (self.dir / "www" / "index.html").read_text(), remove

    def test_project_without_previews_only_lists_prs(self):
        page, remove = self.reconcile_list_only({})
        remove.assert_not_called()
        for pr in (7, 8):  # 8 is from a fork
            self.assertIn(f"https://github.com/example/tool/pull/{pr}", page)
        for text in ("not deployed", "Open preview", "link is in the PR comment"):
            self.assertNotIn(text, page)

    def test_turning_previews_off_tears_them_down(self):
        _, remove = self.reconcile_list_only(self.container(self.SHA))
        self.assertEqual(remove.call_args.args[1], 7)

    def test_fork_prs_are_skipped_when_there_are_previews(self):
        prs = [{"number": 8, "title": "t", "headRefOid": self.SHA, "headRefName": "b",
                "isCrossRepository": True}]
        with mock.patch.object(reconcile, "run", return_value=mock.Mock(stdout=json.dumps(prs))):
            self.assertEqual(reconcile.open_prs(self.config("0123abcd")), {})

    def test_no_index_config_means_no_page(self):
        self.assertEqual(self.publish({}, index=False), "")
        self.assertFalse((self.dir / "00-index.caddy").exists())


if __name__ == "__main__":
    unittest.main()

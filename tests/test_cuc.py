import gzip
import io
import json
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from tronclass_picker.api import Api, PROFILE_PATHS
from tronclass_picker.client import AuthExpired, HttpClient, NetworkError, TronClassError
from tronclass_picker.config import Config, DEFAULT_BASE_URL, load
from tronclass_picker import login
from tronclass_picker.login import persist_cookie, wait_for_login
from tronclass_picker.reminders import ReminderHistory
from tronclass_picker.server import State


class TestCUCIntegration(unittest.TestCase):
    def test_default_tenant_and_reminder_config(self):
        self.assertEqual(Config().base_url, "https://courses.cuc.edu.cn")
        cfg = load(Path(__file__).resolve().parents[1] / "config.example.json")
        self.assertEqual(cfg.base_url, DEFAULT_BASE_URL)
        self.assertEqual(cfg.reminders.hours, [24, 2])

    def test_read_todos_with_cuc_assignment_link(self):
        http = Mock(base_url=DEFAULT_BASE_URL)
        http.get_json.return_value = {"data": {"todoList": [{
            "activityId": 9, "courseId": 42, "courseName": "传媒导论",
            "title": "阅读报告", "type": "homework", "endTime": "2026-12-05T16:00:00+08:00",
        }]}}
        todo, = Api(http).todos(strict=True)
        self.assertEqual(todo["course"], "传媒导论")
        self.assertEqual(todo["url"], DEFAULT_BASE_URL + "/course/42/learning-activity#/9")
        self.assertTrue(todo["due_ts"])

    def test_cuc_course_query_uses_post_and_paginates(self):
        http = Mock(base_url=DEFAULT_BASE_URL)
        http.query_json.side_effect = [
            {"courses": [{"id": 1, "name": "第一门课"}], "total": 2},
            {"courses": [{"id": 2, "name": "第二门课"}], "total": 2},
        ]
        self.assertEqual([row["id"] for row in Api(http).courses()], ["1", "2"])
        self.assertEqual(
            [call.args for call in http.query_json.call_args_list],
            [("/api/my-courses", {"page": 1, "page_size": 100}),
             ("/api/my-courses", {"page": 2, "page_size": 100})],
        )

    def test_unexpected_json_is_not_an_empty_todo_list(self):
        http = Mock(base_url=DEFAULT_BASE_URL)
        http.get_json.return_value = {"message": "unavailable"}
        with self.assertRaises(TronClassError):
            Api(http).todos(strict=True)
        http.get_json.return_value = {"data": {"todo_list": []}}
        self.assertEqual(Api(http).todos(strict=True), [])

    def test_activity_detail_reads_cuc_description_inside_data(self):
        http = Mock(base_url=DEFAULT_BASE_URL)
        http.get_json.return_value = {
            "title": "视频作业", "description": "", "uploads": [],
            "data": {"description": "<p>请提交视频。</p>", "uploads": [{"id": 8, "name": "说明.pdf"}]},
        }
        detail = Api(http).activity_detail("9")
        self.assertEqual(detail["body"], "<p>请提交视频。</p>")
        self.assertEqual(detail["attachments"][0]["name"], "说明.pdf")

    def test_session_check_uses_the_platform_api(self):
        context = Mock(pages=[Mock()])
        public = Mock(status=200, ok=True)
        public.json.return_value = {"message": "public"}
        profile = Mock(status=200, ok=True)
        profile.json.return_value = {"data": {"id": 42, "displayName": "同学"}}
        context.request.get.side_effect = [public, profile]
        self.assertTrue(wait_for_login(context, DEFAULT_BASE_URL, timeout=1))
        self.assertEqual(
            [call.args[0] for call in context.request.get.call_args_list],
            [DEFAULT_BASE_URL + path for path in PROFILE_PATHS[:2]],
        )
        public.dispose.assert_called_once()
        profile.dispose.assert_called_once()

    def test_session_is_saved_with_user_only_access(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text('{"reminders": {"hours": [12]}}', encoding="utf-8")
            persist_cookie(path, "example=value")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["auth"]["cookie"], "example=value")
            self.assertEqual(data["reminders"]["hours"], [12])

    def test_todo_board_distinguishes_empty_from_logged_out(self):
        state = State(Config(), Path("config.json"), auto_scan=False)
        with patch.object(state, "_fetch_todos", return_value=[]) as fetch:
            self.assertEqual(state.live_todos(), [])
            self.assertEqual(state.live_todos(), [])
            fetch.assert_called_once()
        self.assertTrue(state.snapshot()["todosSynced"])
        with (
            patch.object(state, "reload"),
            patch.object(state, "_fetch_todos", side_effect=AuthExpired),
            patch.object(login, "renew", return_value=False),
        ):
            with self.assertRaises(AuthExpired):
                state.live_todos(ttl=0)
        self.assertIn("登录已失效", state.snapshot()["todoError"])


class TestSessionRenewal(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cfg = Config()
        self.cfg.paths.output = directory.name
        self.path = Path(directory.name) / "config.json"
        self.cfg.auth.cookie = "site=old"
        persist_cookie(self.path, self.cfg.auth.cookie)
        self.state = State(self.cfg, self.path, auto_scan=False)

    def test_expired_todos_are_retried_after_browser_renewal(self):
        todos = [{"id": "9"}]
        self.state.account_id = "42"
        with (
            patch.object(self.state, "_fetch_todos", side_effect=[AuthExpired, AuthExpired, todos]),
            patch.object(login, "renew", return_value=True) as renew,
        ):
            self.assertEqual(self.state.live_todos(), todos)
        self.assertEqual(renew.call_args.args[2], "42")
        self.assertEqual(self.state.snapshot()["todoError"], "")

    def test_frequent_refreshes_do_not_reopen_the_browser(self):
        with (
            patch.object(self.state, "_fetch_todos", side_effect=AuthExpired),
            patch.object(login, "renew", return_value=False) as renew,
        ):
            for _ in range(3):
                with self.assertRaises(AuthExpired):
                    self.state.live_todos(ttl=0)
            renew.assert_called_once()
        self.assertEqual(self.state.snapshot()["phase"], "auth_expired")

    def test_silent_renewal_uses_existing_profile_and_official_sign_in(self):
        (self.cfg.output_dir / ".browser").mkdir()
        page = Mock()
        context = Mock(pages=[page])
        context.cookies.return_value = [{"name": "site", "value": "new"}]
        pw = Mock(Error=RuntimeError, sync_playwright=lambda: nullcontext(Mock()))
        with (
            patch.dict(sys.modules, {"playwright.sync_api": pw}),
            patch.object(login, "_open_browser", return_value=context) as browser,
            patch.object(login, "_browser_profile", side_effect=[{}, {"id": 42}]),
        ):
            self.assertTrue(login.renew(self.cfg, self.path, "42"))
        self.assertTrue(browser.call_args.kwargs["headless"])
        self.assertEqual(page.goto.call_args.args[0], DEFAULT_BASE_URL + "/login?next=/user/index")
        context.close.assert_called_once()
        self.assertEqual(load(self.path).auth.cookie, "site=new")

    def test_silent_renewal_preserves_session_when_identity_is_unverified_or_changed(self):
        (self.cfg.output_dir / ".browser").mkdir()
        context = Mock(pages=[Mock()])
        pw = Mock(Error=RuntimeError, sync_playwright=lambda: nullcontext(Mock()))
        for profile in ({}, {"id": 99}):
            with (
                self.subTest(profile=profile),
                patch.dict(sys.modules, {"playwright.sync_api": pw}),
                patch.object(login, "_open_browser", return_value=context),
                patch.object(login, "_browser_profile", return_value=profile),
            ):
                self.assertFalse(login.renew(self.cfg, self.path, "42"))
        self.assertEqual(load(self.path).auth.cookie, "site=old")
        context.cookies.assert_not_called()

    def test_rotated_cookie_is_persisted_without_overwriting_a_newer_login(self):
        client = Mock()
        self.state.http = client
        client.todo_cookie_header.return_value = "site=rotated"
        self.state._save_rotated_cookie(client)
        self.assertEqual(load(self.path).auth.cookie, "site=rotated")
        persist_cookie(self.path, "site=manual")
        client.todo_cookie_header.return_value = "site=stale-rotation"
        self.state._save_rotated_cookie(client)
        self.assertEqual(load(self.path).auth.cookie, "site=manual")

    def test_login_required_alert_is_sent_once_per_outage(self):
        self.state.todo_error = "登录已失效"
        with patch("tronclass_picker.server.notify") as notify:
            self.state._alert_expired_session()
            self.state._alert_expired_session()
            notify.assert_called_once()
            with patch.object(self.state, "_fetch_todos", return_value=[]):
                self.state.live_todos(ttl=0)
            self.state.todo_error = "登录已失效"
            self.state._alert_expired_session()
            self.assertEqual(notify.call_count, 2)


class TestCompressedCUCResponses(unittest.TestCase):
    def setUp(self):
        cfg = Config()
        cfg.network.retries = 1
        self.client = HttpClient(cfg)

    def response(self, body, headers):
        response = io.BytesIO(body)
        response.headers = headers
        response.geturl = lambda: DEFAULT_BASE_URL + "/api/profile"
        return response

    def test_compressed_profile_with_or_without_content_encoding(self):
        body = gzip.compress('{"id": 42, "name": "同学"}'.encode())
        for headers in (
            {"Content-Type": "application/json", "Content-Encoding": "gzip"},
            {"Content-Type": "application/json"},
        ):
            with self.subTest(headers=headers):
                with patch.object(self.client, "_open", return_value=self.response(body, headers)):
                    self.assertEqual(self.client.get_json("/api/profile")["name"], "同学")

    def test_corrupt_gzip_is_reported_without_binary_text(self):
        response = self.response(b"\x1f\x8b\x08", {"Content-Encoding": "gzip"})
        with patch.object(self.client, "_open", return_value=response):
            with self.assertRaisesRegex(NetworkError, "gzip 数据不完整"):
                self.client.get_json("/api/profile")


class TestMacReminders(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / ".reminders.json"
        self.todo = {
            "type": "homework", "id": "9", "course_id": "42", "course": "传媒导论",
            "title": "阅读报告", "due_ts": "2026-12-05T18:00:00",
        }

    @patch("tronclass_picker.reminders.notify")
    def test_both_windows_and_restart_deduplication(self, notify):
        history = ReminderHistory(self.path)
        history.check([self.todo], "cuc:42", [24, 2], datetime(2026, 12, 4, 18))
        notify.assert_called_once()
        history = ReminderHistory(self.path)
        history.check([self.todo], "cuc:42", [24, 2], datetime(2026, 12, 5, 15))
        self.assertEqual(notify.call_count, 1)
        history.check([self.todo], "cuc:42", [24, 2], datetime(2026, 12, 5, 16))
        history.check([self.todo], "cuc:42", [24, 2], datetime(2026, 12, 5, 17))
        self.assertEqual(notify.call_count, 2)

    @patch("tronclass_picker.reminders.notify")
    def test_late_start_only_fires_most_urgent_window(self, notify):
        history = ReminderHistory(self.path)
        now = datetime(2026, 12, 5, 17)
        history.check([self.todo, self.todo | {"id": "10", "type": "quiz"}], "cuc:42", [24, 2], now)
        notify.assert_called_once()
        self.assertIn("2 小时", notify.call_args.args[1])

    @patch("tronclass_picker.reminders.notify")
    def test_failed_dispatch_retries_and_overdue_items_are_skipped(self, notify):
        history = ReminderHistory(self.path)
        notify.side_effect = [subprocess.TimeoutExpired("osascript", 10), None]
        now = datetime(2026, 12, 5, 17)
        history.check([self.todo], "cuc:42", [24, 2], now)
        self.assertFalse(history.sent)
        history.check([self.todo], "cuc:42", [24, 2], now)
        history.check([self.todo], "cuc:42", [24, 2], datetime(2026, 12, 5, 18))
        self.assertEqual(notify.call_count, 2)

"""Тести send_to_telegram без мережі і без справжньої БД.
Запуск: python -m unittest discover -s tests
"""
import io
import os
import sys
import types
import unittest
from contextlib import redirect_stdout
from unittest import mock

os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ["BOT_TOKEN"] = "123:SECRET"
# scrapper імпортує subscribers, який читає ці змінні один раз; ті самі значення, що в test_subscribers
os.environ["ADMIN_CHAT_ID"] = "1"
os.environ.pop("SUBSCRIBER_EXCLUDED_COMPANIES", None)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# playwright потрібен лише для логіну на сайт; у тестах його може не бути
if "playwright" not in sys.modules:
    pw = types.ModuleType("playwright")
    pw_async = types.ModuleType("playwright.async_api")
    pw_async.async_playwright = None
    sys.modules["playwright"], sys.modules["playwright.async_api"] = pw, pw_async

import requests  # noqa: E402
import scrapper  # noqa: E402


def resp(payload):
    r = mock.Mock()
    r.json.return_value = payload
    r.text = str(payload)
    return r


class SendToTelegramTests(unittest.TestCase):
    def send(self, side_effect):
        out = io.StringIO()
        with mock.patch.object(scrapper.requests, "post", side_effect=side_effect) as post, \
                mock.patch.object(scrapper.time, "sleep") as sleep, redirect_stdout(out):
            ok = scrapper.send_to_telegram("hi", "-100")
        return ok, post, sleep, out.getvalue()

    def test_retries_after_connection_reset(self):
        ok, post, _, _ = self.send([requests.ConnectionError("reset"), resp({"ok": True, "result": {}})])
        self.assertTrue(ok)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args.kwargs["timeout"], scrapper.TG_TIMEOUT)

    def test_transient_failure_returns_false_and_hides_token(self):
        err = requests.ConnectionError("Max retries exceeded with url: /bot123:SECRET/sendMessage")
        ok, post, _, out = self.send([err] * scrapper.TG_ATTEMPTS)
        self.assertFalse(ok)
        self.assertEqual(post.call_count, scrapper.TG_ATTEMPTS)
        self.assertNotIn("SECRET", out)

    def test_rate_limit_waits_retry_after(self):
        ok, _, sleep, _ = self.send([
            resp({"ok": False, "error_code": 429, "parameters": {"retry_after": 7}}),
            resp({"ok": True, "result": {}}),
        ])
        self.assertTrue(ok)
        sleep.assert_called_once_with(8)

    def test_permanent_rejection_is_not_retried(self):
        ok, post, _, _ = self.send([resp({"ok": False, "error_code": 400, "description": "Bad Request"})])
        self.assertTrue(ok)  # повтор нічого не змінить: позиція записується в БД
        self.assertEqual(post.call_count, 1)

    def test_server_error_is_retried_then_gives_up(self):
        ok, post, _, _ = self.send([resp({"ok": False, "error_code": 502, "description": "Bad Gateway"})] * 3)
        self.assertFalse(ok)
        self.assertEqual(post.call_count, 3)


class AdminAlertTests(unittest.TestCase):
    def setUp(self):
        self.sent = []
        scrapper._alerts.clear()
        scrapper._failing.clear()
        scrapper._scrape_failures = 0
        self.patches = [
            mock.patch.object(scrapper, "ADMIN_ALERT_CHAT", "-100admin"),
            mock.patch.object(scrapper, "send_to_telegram", side_effect=lambda m, c: self.sent.append((c, m)) or True),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_single_failure_is_not_reported(self):
        scrapper.scrape_failed("sinch", "502")
        scrapper.scrape_succeeded()
        self.assertEqual(self.sent, [])

    def test_repeated_failures_alert_once_then_recover(self):
        for _ in range(5):
            scrapper.scrape_failed("scrape", "OperationalError")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], "-100admin")
        self.assertIn("OperationalError", self.sent[0][1])
        scrapper.scrape_succeeded()
        scrapper.scrape_succeeded()
        self.assertEqual(len(self.sent), 2)
        self.assertTrue(self.sent[1][1].startswith("✅"))

    def test_cooldown_reports_suppressed_count(self):
        with mock.patch.object(scrapper.time, "time", return_value=1000.0):
            scrapper.admin_alert("delivery", "x")
            scrapper.admin_alert("delivery", "x")
            scrapper.admin_alert("delivery", "x")
        with mock.patch.object(scrapper.time, "time", return_value=1000.0 + scrapper.ALERT_COOLDOWN + 1):
            scrapper.admin_alert("delivery", "x")
        self.assertEqual(len(self.sent), 2)
        self.assertIn("ще 2", self.sent[1][1])

    def test_no_admin_chat_sends_nothing(self):
        with mock.patch.object(scrapper, "ADMIN_ALERT_CHAT", ""):
            scrapper.admin_alert("scrape", "x")
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()

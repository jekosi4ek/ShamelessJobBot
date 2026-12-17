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


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Email alerts when the ADR premium reaches an integer percent.

Covers crossings in both directions, multi-level jumps, process startup,
jitter inside the hysteresis band, and a move on to the next integer.
The sender is replaced. SMTP constructors refuse to connect unless a test
installs its own fake server.
"""

from __future__ import annotations

import inspect
import io
import json
import os
import re
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from email import message_from_string
from email.header import decode_header
from pathlib import Path
from unittest.mock import patch

ENV_KEYS = (
    "ALERT_ENABLED",
    "ALERT_TO",
    "ALERT_LOW",
    "ALERT_HIGH",
    "ALERT_LOW_RESET",
    "ALERT_HIGH_RESET",
    "ALERT_COOLDOWN_MINUTES",
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_USER",
    "SMTP_PASSWORD",
    "SMTP_SSL",
)

for _key in ENV_KEYS:
    os.environ.pop(_key, None)

import server  # noqa: E402

ROOT = Path(__file__).resolve().parent


class _FixedDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 17, 9, 30, 5)


class _SmtpForbidden:
    def __init__(self, *args, **kwargs):
        raise AssertionError("SMTP must not be contacted")


class AlertLevelTests(unittest.TestCase):
    def setUp(self):
        for key in ENV_KEYS:
            os.environ.pop(key, None)
        self._config_path = server.ALERT_CONFIG_PATH
        server.ALERT_CONFIG_PATH = ROOT / "alert_config.json.absent"
        self.assertFalse(server.ALERT_CONFIG_PATH.exists())
        self.sent: list[dict] = []
        self.fail_levels: set[int] = set()
        self._real_send = server.send_alert_email
        server.send_alert_email = self._capture
        self._smtp_ssl = server.smtplib.SMTP_SSL
        self._smtp = server.smtplib.SMTP
        server.smtplib.SMTP_SSL = _SmtpForbidden
        server.smtplib.SMTP = _SmtpForbidden
        self._reset_state()

    def tearDown(self):
        server.send_alert_email = self._real_send
        server.smtplib.SMTP_SSL = self._smtp_ssl
        server.smtplib.SMTP = self._smtp
        server.ALERT_CONFIG_PATH = self._config_path
        legacy = ROOT / "alert_config.json.legacy"
        if legacy.exists():
            legacy.unlink()
        self._reset_state()
        for key in ENV_KEYS:
            os.environ.pop(key, None)

    def _capture(self, cfg, level, direction, premium, skhy, skhynix):
        if level in self.fail_levels:
            raise RuntimeError(f"451 temporary alerts@example.com level {level}")
        self.sent.append(
            {
                "level": level,
                "direction": direction,
                "premium": premium,
                "skhy": skhy,
                "skhynix": skhynix,
                "enabled": cfg.get("enabled"),
            }
        )

    def _reset_state(self):
        with server._cache_lock:
            server._alert_state.update(
                {
                    "prev_premium": None,
                    "held_levels": {},
                    "last_sent_at": 0.0,
                    "last_error": None,
                    "last_ok_at": 0.0,
                    "last_premium": None,
                    "last_level": None,
                    "last_direction": None,
                }
            )
        self.sent.clear()

    def _check(self, premium: float):
        before = len(self.sent)
        with patch.object(server, "calc_premium", lambda _skhy, _skhynix: premium):
            server.check_email_alert(1.0, 1.0)
        return [(row["level"], row["direction"]) for row in self.sent[before:]]

    def _enable(self):
        real = server.load_alert_config

        def _load():
            cfg = dict(real())
            cfg["enabled"] = True
            return cfg

        return patch.object(server, "load_alert_config", _load)

    def test_crossed_integers_include_exact_landings_and_both_directions(self):
        self.assertEqual(
            server.integer_levels_crossed(36.2, 37.0),
            [(37, "up")],
        )
        self.assertEqual(
            server.integer_levels_crossed(36.2, 39.1),
            [(37, "up"), (38, "up"), (39, "up")],
        )
        self.assertEqual(
            server.integer_levels_crossed(39.1, 36.2),
            [(39, "down"), (38, "down"), (37, "down")],
        )
        self.assertEqual(server.integer_levels_crossed(37.0, 37.4), [])
        self.assertEqual(server.integer_levels_crossed(37.4, 37.0), [(37, "down")])
        self.assertEqual(server.integer_levels_crossed(37.0, 36.8), [])
        self.assertEqual(server.integer_levels_crossed(36.8, 36.2), [])
        self.assertEqual(
            server.integer_levels_crossed(-1.2, 0.4),
            [(-1, "up"), (0, "up")],
        )
        self.assertEqual(
            server.integer_levels_crossed(0.4, -1.2),
            [(0, "down"), (-1, "down")],
        )

    def test_startup_and_flat_samples_do_not_alert(self):
        with self._enable():
            for premium in (36.4, 37.0, 36.8, 39.1):
                self._reset_state()
                self.assertEqual(self._check(premium), [], premium)
                self.assertEqual(self._check(premium), [], premium)
                with server._cache_lock:
                    self.assertEqual(server._alert_state["prev_premium"], premium)
                    self.assertIsNone(server._alert_state["last_level"])

            self._reset_state()
            self.assertEqual(self._check(36.4), [])
            self.assertEqual(self._check(36.8), [])
            self.assertEqual(self._check(36.2), [])
            self.assertEqual(self.sent, [])

    def test_up_and_down_crossings_send_one_email_per_level(self):
        with self._enable():
            self.assertEqual(self._check(36.2), [])
            self.assertEqual(self._check(37.0), [(37, "up")])
            self.assertEqual(self.sent[0]["premium"], 37.0)

            self._reset_state()
            self.assertEqual(self._check(36.2), [])
            self.assertEqual(self._check(39.1), [(37, "up"), (38, "up"), (39, "up")])
            self.assertEqual(
                [row["premium"] for row in self.sent],
                [39.1, 39.1, 39.1],
            )

            self._reset_state()
            self.assertEqual(self._check(39.1), [])
            self.assertEqual(
                self._check(36.2),
                [(39, "down"), (38, "down"), (37, "down")],
            )

            self._reset_state()
            self.assertEqual(self._check(37.4), [])
            self.assertEqual(self._check(36.2), [(37, "down")])

    def test_jitter_does_not_repeat_and_the_next_integer_still_alerts(self):
        with self._enable():
            steps = (
                (36.40, []),
                (37.05, [(37, "up")]),
                (36.92, []),
                (37.08, []),
                (36.96, []),
                (38.05, [(38, "up")]),
                (37.90, []),
                (37.70, [(38, "down")]),
                (36.80, [(37, "down")]),
            )
            for premium, expected in steps:
                self.assertEqual(self._check(premium), expected, premium)

            self._reset_state()
            self.assertEqual(self._check(36.40), [])
            self.assertEqual(self._check(37.05), [(37, "up")])
            self.assertEqual(self._check(36.90), [])
            self.assertEqual(self._check(39.10), [(38, "up"), (39, "up")])

            self._reset_state()
            self.assertEqual(self._check(36.40), [])
            self.assertEqual(self._check(37.05), [(37, "up")])
            self.assertEqual(self._check(36.70), [(37, "down")])

            self._reset_state()
            self.assertEqual(self._check(36.40), [])
            self.assertEqual(self._check(37.05), [(37, "up")])
            self.assertEqual(self._check(36.80), [(37, "down")])

            self._reset_state()
            self.assertEqual(self._check(36.40), [])
            self.assertEqual(self._check(37.05), [(37, "up")])
            self.assertEqual(self._check(36.81), [])

            self._reset_state()
            self.assertEqual(self._check(36.40), [])
            self.assertEqual(self._check(37.05), [(37, "up")])
            self.assertEqual(self._check(38.00), [(38, "up")])

    def test_different_integer_is_not_held_back_by_a_recent_send(self):
        with self._enable():
            self.assertEqual(self._check(36.2), [])
            self.assertEqual(self._check(37.1), [(37, "up")])
            with server._cache_lock:
                sent_at = float(server._alert_state["last_sent_at"])
                self.assertGreater(sent_at, 0.0)
            self.assertEqual(self._check(38.2), [(38, "up")])
            with server._cache_lock:
                self.assertGreaterEqual(
                    float(server._alert_state["last_sent_at"]),
                    sent_at,
                )
                self.assertEqual(server._alert_state["last_level"], 38)
                self.assertEqual(server._alert_state["last_direction"], "up")

    def test_disabled_alerts_do_not_fire_and_reenable_anchors(self):
        self.assertEqual(self._check(30), [])
        self.assertEqual(self._check(80), [])
        self.assertEqual(self.sent, [])

        with self._enable():
            self.assertEqual(self._check(36.2), [])
            self.assertEqual(self._check(37.4), [(37, "up")])
        self.assertEqual(self._check(80), [])
        with server._cache_lock:
            self.assertIsNone(server._alert_state["prev_premium"])
        with self._enable():
            self.assertEqual(self._check(80), [])
            self.assertEqual(self._check(81.4), [(81, "up")])

    def test_failed_send_retries_remaining_levels_without_duplicating(self):
        with self._enable():
            self.fail_levels = {38}
            self.assertEqual(self._check(36.2), [])
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(self._check(39.1), [(37, "up")])
            self.assertNotIn("@", buf.getvalue())
            self.assertIn("[redacted]", buf.getvalue())
            with server._cache_lock:
                self.assertEqual(server._alert_state["prev_premium"], 37.0)
                self.assertEqual(server._alert_state["last_level"], 37)
            status = server.alert_status_payload()
            self.assertNotIn("@", json.dumps(status))
            self.assertIn("[redacted]", status["last_error"])

            self.fail_levels.clear()
            self.assertEqual(self._check(39.1), [(38, "up"), (39, "up")])

            self._reset_state()
            self.fail_levels = {37}
            self.assertEqual(self._check(36.2), [])
            self.assertEqual(self._check(39.1), [])
            with server._cache_lock:
                self.assertEqual(server._alert_state["prev_premium"], 36.2)
            self.fail_levels.clear()
            self.assertEqual(
                self._check(39.1),
                [(37, "up"), (38, "up"), (39, "up")],
            )

    def test_real_quotes_use_the_same_crossings(self):
        with self._enable():
            anchor = server.calc_premium(1362, 10000)
            jumped = server.calc_premium(1391, 10000)
            self.assertGreater(anchor, 36)
            self.assertLess(anchor, 37)
            self.assertGreater(jumped, 39)
            self.assertLess(jumped, 40)
            before = len(self.sent)
            server.check_email_alert(1362, 10000)
            self.assertEqual(self.sent[before:], [])
            server.check_email_alert(1391, 10000)
            self.assertEqual(
                [(row["level"], row["direction"]) for row in self.sent[before:]],
                [(37, "up"), (38, "up"), (39, "up")],
            )
            self.assertEqual(self.sent[-1]["skhy"], 1391)
            self.assertEqual(self.sent[-1]["skhynix"], 10000)

    def test_legacy_band_settings_do_not_change_the_rule(self):
        path = ROOT / "alert_config.json.legacy"
        path.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "to": "alerts@example.com",
                    "low_threshold": 38,
                    "high_threshold": 44,
                    "low_reset": 38.5,
                    "high_reset": 43.5,
                    "cooldown_minutes": 30,
                    "smtp": {
                        "host": "smtp.example.com",
                        "port": 465,
                        "ssl": True,
                        "user": "smtp-user@example.com",
                        "password": "not-a-real-secret",
                    },
                }
            ),
            encoding="utf-8",
        )
        server.ALERT_CONFIG_PATH = path
        os.environ["ALERT_LOW"] = "10"
        os.environ["ALERT_HIGH"] = "44"
        os.environ["ALERT_COOLDOWN_MINUTES"] = "30"
        cfg = server.load_alert_config()
        self.assertTrue(cfg["enabled"])
        self.assertNotIn("low_threshold", cfg)
        self.assertNotIn("high_threshold", cfg)
        self.assertNotIn("cooldown_minutes", cfg)
        self.assertEqual(self._check(36.2), [])
        self.assertEqual(self._check(36.8), [])
        self.assertEqual(self._check(37.05), [(37, "up")])
        status = server.alert_status_payload()
        self.assertNotIn("low_threshold", status)
        self.assertNotIn("cooldown_minutes", status)
        self.assertEqual(status["rule"], "integer_level")

    def test_email_names_level_direction_premium_and_time(self):
        os.environ["ALERT_TO"] = "alerts@example.com"
        os.environ["SMTP_HOST"] = "smtp.example.com"
        os.environ["SMTP_PORT"] = "465"
        os.environ["SMTP_SSL"] = "true"
        os.environ["SMTP_USER"] = "smtp-user@example.com"
        os.environ["SMTP_PASSWORD"] = "not-a-real-secret"
        cfg = server.load_alert_config()
        sent: dict = {}

        class _CaptureSmtp:
            def __init__(self, host, port, context=None, timeout=None):
                sent["init"] = (host, port)

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def login(self, user, password):
                sent["login"] = (user, password)

            def sendmail(self, from_addr, to_addrs, msg):
                sent["mail"] = (from_addr, list(to_addrs), msg)

        server.smtplib.SMTP_SSL = _CaptureSmtp
        server.send_alert_email = self._real_send
        with patch("server.datetime", _FixedDateTime):
            server.send_alert_email(cfg, 37, "up", 37.12, 137.12, 1000.0)
        parsed = message_from_string(sent["mail"][2])
        subject = "".join(
            part.decode(charset or "utf-8") if isinstance(part, bytes) else part
            for part, charset in decode_header(parsed["Subject"])
        )
        body = parsed.get_payload(decode=True).decode("utf-8")
        self.assertEqual(sent["init"], ("smtp.example.com", 465))
        self.assertEqual(sent["login"], ("smtp-user@example.com", "not-a-real-secret"))
        self.assertEqual(sent["mail"][0], "smtp-user@example.com")
        self.assertEqual(sent["mail"][1], ["alerts@example.com"])
        self.assertEqual(subject, "[SKHY警报] 溢价上涨到达 37%（当前 37.12%）")
        self.assertIn("时间：2026-12-17 09:30:05", body)
        self.assertIn("方向：上涨", body)
        self.assertIn("到达关卡：37%", body)
        self.assertIn("当前溢价：37.12%", body)
        self.assertIn("整数百分比关卡", body)
        self.assertNotIn("偏低", body)
        self.assertNotIn("38%", subject)

        sent.clear()
        with patch("server.datetime", _FixedDateTime):
            server.send_alert_email(cfg, 36, "down", 35.8, 135.8, 1000.0)
        parsed = message_from_string(sent["mail"][2])
        subject = "".join(
            part.decode(charset or "utf-8") if isinstance(part, bytes) else part
            for part, charset in decode_header(parsed["Subject"])
        )
        body = parsed.get_payload(decode=True).decode("utf-8")
        self.assertEqual(subject, "[SKHY警报] 溢价下跌到达 36%（当前 35.80%）")
        self.assertIn("方向：下跌", body)
        self.assertIn("到达关卡：36%", body)
        self.assertIn("当前溢价：35.80%", body)

    def test_public_status_dashboard_and_examples_hide_the_mailbox(self):
        status = server.alert_status_payload()
        self.assertFalse(status["enabled"])
        self.assertEqual(status["rule"], "integer_level")
        self.assertEqual(status["step_percent"], 1)
        self.assertEqual(status["hysteresis"], 0.2)
        self.assertFalse(status["smtp_configured"])
        self.assertIsNone(status["last_level"])
        self.assertNotIn("to", status)
        self.assertNotIn("low_threshold", status)
        self.assertNotIn("high_threshold", status)
        self.assertNotIn("cooldown_minutes", status)
        self.assertNotIn("@", json.dumps(status))

        example = json.loads(
            (ROOT / "alert_config.example.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            set(example),
            {"enabled", "to", "smtp"},
        )
        self.assertTrue(example["enabled"])
        self.assertEqual(example["to"], "alerts@example.com")
        self.assertEqual(example["smtp"]["user"], "smtp-user@example.com")
        self.assertEqual(example["smtp"]["password"], "")
        self.assertEqual(example["smtp"]["host"], "smtp.163.com")
        self.assertNotIn("low_threshold", example)

        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("上涨到达", html)
        self.assertIn("下跌到达", html)
        self.assertIn('src="app.js?v=20261217-integer-levels"', html)
        self.assertIn('href="styles.css?v=20261217-integer-levels"', html)
        self.assertNotIn("emailRuleLow", html)
        self.assertNotIn("emailRuleHigh", html)
        self.assertNotIn("38% – 44%", html)
        self.assertNotIn("安全区间", html)
        self.assertNotIn("emailAlertTo", html)
        self.assertNotIn("收件", html)

        js = (ROOT / "app.js").read_text(encoding="utf-8")
        self.assertIn("s.hysteresis", js)
        self.assertIn("s.last_direction", js)
        self.assertIn("每到达一个整数百分比发邮件", js)
        self.assertNotIn("low_threshold", js)
        self.assertNotIn("emailAlertTo", js)
        self.assertNotIn("s.to", js)
        self.assertNotIn("安全区间", js)

        src = (ROOT / "server.py").read_text(encoding="utf-8")
        self.assertNotIn("ALERT_LOW", src)
        self.assertNotIn("ALERT_COOLDOWN", src)
        self.assertNotIn('cfg.get("low_threshold"', src)
        self.assertNotIn('cfg.get("cooldown_minutes"', src)
        self.assertIn("integer percent levels", src)
        main_src = inspect.getsource(server.main)
        self.assertNotIn('cfg.get("to")', main_src)
        self.assertNotIn("cfg.get('to')", main_src)

        email_re = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
        allowed_domains = {"example.com", "example.org"}
        skip_dirs = {".git", "__pycache__"}
        skip_names = {"alert_config.json", "watchdog.log"}
        for path in ROOT.rglob("*"):
            if not path.is_file() or skip_dirs.intersection(path.parts):
                continue
            if path.name in skip_names:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for addr in email_re.findall(text):
                domain = addr.rsplit("@", 1)[1].lower()
                self.assertIn(
                    domain,
                    allowed_domains,
                    f"{path.relative_to(ROOT)} contains {addr}",
                )

        os.environ["ALERT_ENABLED"] = "true"
        os.environ["ALERT_TO"] = "alerts@example.com"
        os.environ["SMTP_HOST"] = "smtp.example.com"
        os.environ["SMTP_USER"] = "smtp-user@example.com"
        os.environ["SMTP_PASSWORD"] = "not-a-real-secret"
        cfg = server.load_alert_config()
        self.assertEqual(cfg["to"], "alerts@example.com")
        status = server.alert_status_payload()
        encoded = json.dumps(status)
        self.assertNotIn("alerts@example.com", encoded)
        self.assertNotIn("smtp-user@example.com", encoded)
        self.assertNotIn("@", encoded)
        self.assertTrue(status["enabled"])
        self.assertTrue(status["smtp_configured"])
        self.assertEqual(status["rule"], "integer_level")

        with server._cache_lock:
            server._alert_state["last_error"] = (
                "550 refused alerts@example.com via smtp-user@example.com"
            )
        status = server.alert_status_payload()
        self.assertNotIn("@", json.dumps(status))
        self.assertEqual(
            status["last_error"],
            "550 refused [redacted] via [redacted]",
        )


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Safe-band email alerts: quiet from 40% through 45%, reset at 40.5 and 44.5.

Bounds are exclusive for sending (premium < 40 or premium > 45) and the reset
points are inclusive (low latch clears at >= 40.5, high latch clears at <= 44.5).
That is the rule used before the integer-level alerts. Runs with
alert_config.json and ALERT_*/SMTP_* environment absent. The sender is
replaced, and SMTP constructors refuse to connect.
"""

from __future__ import annotations

import json
import os
import re
import time
import unittest
from contextlib import redirect_stdout
from email import message_from_string
from email.header import decode_header
from io import StringIO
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


class _SmtpForbidden:
    def __init__(self, *args, **kwargs):
        raise AssertionError("SMTP must not be contacted")


class AlertBandTests(unittest.TestCase):
    def setUp(self):
        for key in ENV_KEYS:
            os.environ.pop(key, None)
        self._config_path = server.ALERT_CONFIG_PATH
        server.ALERT_CONFIG_PATH = ROOT / "alert_config.json.absent"
        self.assertFalse(server.ALERT_CONFIG_PATH.exists())
        self.sent: list[dict] = []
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
        for key in ENV_KEYS:
            os.environ.pop(key, None)
        self._reset_state()

    def _capture(self, cfg, kind, premium, skhy, skhynix):
        self.sent.append(
            {
                "kind": kind,
                "premium": premium,
                "low_threshold": "low_threshold" in cfg,
                "high_threshold": "high_threshold" in cfg,
                "low_reset": "low_reset" in cfg,
                "high_reset": "high_reset" in cfg,
                "skhy": skhy,
                "skhynix": skhynix,
            }
        )

    def _reset_state(self):
        with server._cache_lock:
            server._alert_state.update(
                {
                    "latched_low": False,
                    "latched_high": False,
                    "last_sent_at": 0.0,
                    "last_error": None,
                    "last_ok_at": 0.0,
                    "last_premium": None,
                    "last_kind": None,
                }
            )
        self.sent.clear()

    def _latches(self):
        with server._cache_lock:
            return (
                bool(server._alert_state["latched_low"]),
                bool(server._alert_state["latched_high"]),
                server._alert_state["last_error"],
            )

    def _expire_cooldown(self):
        with server._cache_lock:
            server._alert_state["last_sent_at"] = time.time() - 31 * 60

    def _check_premium(self, premium: float):
        """Drive check_email_alert with an exact premium (sender still mocked)."""
        before = len(self.sent)
        with patch.object(server, "calc_premium", lambda _skhy, _skhynix: premium):
            server.check_email_alert(1.0, 1.0)
        return self.sent[before:]

    def _check_quotes(self, skhy: float, skhynix: float):
        before = len(self.sent)
        premium = server.calc_premium(skhy, skhynix)
        server.check_email_alert(skhy, skhynix)
        return premium, self.sent[before:]

    def _enable_code_defaults(self):
        real = server.load_alert_config

        def _load():
            cfg = real()
            self.assertEqual(cfg, {"enabled": False})
            return {"enabled": True}

        return patch.object(server, "load_alert_config", _load)

    def test_effective_defaults_when_config_and_env_absent(self):
        self.assertEqual(server.ALERT_LOW_DEFAULT, 40)
        self.assertEqual(server.ALERT_HIGH_DEFAULT, 45)
        self.assertEqual(server.ALERT_COOLDOWN_MINUTES_DEFAULT, 30)

        cfg = server.load_alert_config()
        self.assertEqual(cfg, {"enabled": False})

        status = server.alert_status_payload()
        self.assertFalse(status["enabled"])
        self.assertNotIn("to", status)
        self.assertNotIn("rule", status)
        self.assertNotIn("step_percent", status)
        self.assertNotIn("last_level", status)
        self.assertEqual(status["low_threshold"], 40)
        self.assertEqual(status["high_threshold"], 45)
        self.assertEqual(status["low_reset"], 40.5)
        self.assertEqual(status["high_reset"], 44.5)
        self.assertEqual(status["cooldown_minutes"], 30)
        self.assertFalse(status["smtp_configured"])
        self.assertIsNone(status["last_kind"])

        # Alerts stay off, so extreme premiums do not mail and do not latch.
        low_premium, low_sent = self._check_quotes(130, 1000)
        high_premium, high_sent = self._check_quotes(200, 1000)
        self.assertLess(low_premium, 40)
        self.assertGreater(high_premium, 45)
        self.assertEqual(low_sent, [])
        self.assertEqual(high_sent, [])
        self.assertEqual(self._latches()[:2], (False, False))
        self.assertIsNone(self._latches()[2])
        with server._cache_lock:
            self.assertIsNone(server._alert_state["last_premium"])

    def test_exact_boundaries_hysteresis_and_cooldown(self):
        with self._enable_code_defaults():
            # Inclusive edges and the open middle do not alert. The first
            # sample outside the band does: startup has no anchor reading.
            for premium in (40, 40.5, 41, 42, 44, 44.5, 45):
                self.assertEqual(self._check_premium(premium), [], premium)
                self.assertEqual(self._latches()[:2], (False, False), premium)

            sent = self._check_premium(39.999)
            self.assertEqual([row["kind"] for row in sent], ["low"])
            self.assertEqual(sent[0]["premium"], 39.999)
            self.assertFalse(any(sent[0][key] for key in (
                "low_threshold",
                "high_threshold",
                "low_reset",
                "high_reset",
            )))
            self.assertEqual(self._latches()[:2], (True, False))

            # Low latch holds until the premium reaches low + 0.5.
            self.assertEqual(self._check_premium(40), [])
            self.assertEqual(self._latches()[:2], (True, False))
            self.assertEqual(self._check_premium(40.499999), [])
            self.assertEqual(self._latches()[:2], (True, False))
            self.assertEqual(self._check_premium(40.5), [])
            self.assertEqual(self._latches()[:2], (False, False))

            # Cooldown still blocks the next breach; the latch is not set
            # until a send actually happens.
            self.assertEqual(self._check_premium(39.999), [])
            self.assertEqual(self._latches()[:2], (False, False))
            self._expire_cooldown()
            self.assertEqual(
                [row["kind"] for row in self._check_premium(39.999)],
                ["low"],
            )
            self.assertEqual(self._latches()[:2], (True, False))

            self.assertEqual(self._check_premium(42), [])
            self.assertEqual(self._latches()[:2], (False, False))
            self._expire_cooldown()

            sent = self._check_premium(45.001)
            self.assertEqual([row["kind"] for row in sent], ["high"])
            self.assertEqual(self._latches()[:2], (False, True))
            self.assertEqual(self._check_premium(45), [])
            self.assertEqual(self._latches()[:2], (False, True))
            self.assertEqual(self._check_premium(44.500001), [])
            self.assertEqual(self._latches()[:2], (False, True))
            self.assertEqual(self._check_premium(44.5), [])
            self.assertEqual(self._latches()[:2], (False, False))

            self.assertEqual(self._check_premium(45.001), [])
            self._expire_cooldown()
            self.assertEqual(
                [row["kind"] for row in self._check_premium(45.001)],
                ["high"],
            )
            self.assertEqual(self._latches()[:2], (False, True))
            self.assertIsNone(self._latches()[2])

    def test_integer_crossings_inside_the_band_send_nothing(self):
        with self._enable_code_defaults():
            self.assertEqual(self._check_premium(41), [])
            self.assertEqual(
                [row["kind"] for row in self._check_premium(46)],
                ["high"],
            )
            # Falling through 44, 42 and 40 does not send an email per level.
            for premium in (44, 42, 40):
                self.assertEqual(self._check_premium(premium), [], premium)
            self.assertEqual(self._latches()[:2], (False, False))
            # 39 is a real low breach, held back only by the cooldown.
            self.assertEqual(self._check_premium(39), [])
            self.assertEqual(self._latches()[:2], (False, False))
            self._expire_cooldown()
            self.assertEqual(
                [row["kind"] for row in self._check_premium(39)],
                ["low"],
            )

    def test_cross_band_jump_sends_only_the_landing_side(self):
        with self._enable_code_defaults():
            self.assertEqual(
                [row["kind"] for row in self._check_premium(39)],
                ["low"],
            )
            self._expire_cooldown()
            sent = self._check_premium(46)
            self.assertEqual([row["kind"] for row in sent], ["high"])
            self.assertEqual(self._latches()[:2], (False, True))
            self.assertEqual(len(self.sent), 2)

    def test_cooldown_blocks_the_other_side_without_latching_it(self):
        with self._enable_code_defaults():
            self.assertEqual(
                [row["kind"] for row in self._check_premium(39)],
                ["low"],
            )
            self.assertEqual(self._check_premium(46), [])
            self.assertEqual(self._latches()[:2], (False, False))
            self.assertEqual(self._check_premium(46), [])
            self._expire_cooldown()
            self.assertEqual(
                [row["kind"] for row in self._check_premium(46)],
                ["high"],
            )
            self.assertEqual(self._latches()[:2], (False, True))

    def test_disabled_checks_leave_latches_and_do_not_anchor(self):
        with self._enable_code_defaults():
            self.assertEqual(
                [row["kind"] for row in self._check_premium(39)],
                ["low"],
            )
        self.assertEqual(self._check_premium(50), [])
        self.assertEqual(self._latches()[:2], (True, False))
        with server._cache_lock:
            self.assertEqual(server._alert_state["last_premium"], 39)
        with self._enable_code_defaults():
            self.assertEqual(self._check_premium(39), [])
            self.assertEqual(self._latches()[:2], (True, False))
            self.assertEqual(self._check_premium(50), [])
            self.assertEqual(self._latches()[:2], (False, False))

    def test_failed_send_does_not_latch_and_log_hides_mailbox(self):
        def boom(*_args, **_kwargs):
            raise RuntimeError(
                "550 refused alerts@example.com via smtp-user@example.com"
            )

        with self._enable_code_defaults():
            server.send_alert_email = boom
            buf = StringIO()
            with redirect_stdout(buf):
                self.assertEqual(self._check_premium(39), [])
            logged = buf.getvalue()
            self.assertNotIn("@", logged)
            self.assertIn("[redacted]", logged)
            self.assertEqual(self._latches()[:2], (False, False))
            status = server.alert_status_payload()
            self.assertNotIn("@", json.dumps(status))
            self.assertIn("[redacted]", status["last_error"])

            server.send_alert_email = self._capture
            self.assertEqual(
                [row["kind"] for row in self._check_premium(39)],
                ["low"],
            )
            self.assertEqual(self._latches()[:2], (True, False))
            self.assertIsNone(self._latches()[2])

    def test_real_quotes_use_the_same_band(self):
        with self._enable_code_defaults():
            premium, sent = self._check_quotes(140, 1000)
            self.assertLess(premium, 40)
            self.assertEqual([row["kind"] for row in sent], ["low"])

            premium, sent = self._check_quotes(702, 5000)
            self.assertGreaterEqual(premium, 40)
            self.assertLess(premium, 40.5)
            self.assertEqual(sent, [])
            self.assertEqual(self._latches()[:2], (True, False))

            premium, sent = self._check_quotes(281, 2000)
            self.assertEqual(premium, 40.5)
            self.assertEqual(sent, [])
            self.assertEqual(self._latches()[:2], (False, False))

            premium, sent = self._check_quotes(141, 1000)
            self.assertGreater(premium, 40.5)
            self.assertLess(premium, 44.5)
            self.assertEqual(sent, [])

            premium, sent = self._check_quotes(145, 1000)
            self.assertGreater(premium, 44.5)
            self.assertLessEqual(premium, 45)
            self.assertEqual(sent, [])
            self.assertEqual(self._latches()[:2], (False, False))

            self._expire_cooldown()
            premium, sent = self._check_quotes(1451, 10000)
            self.assertGreater(premium, 45)
            self.assertEqual([row["kind"] for row in sent], ["high"])
            self.assertEqual(self._latches()[:2], (False, True))
            self.assertEqual(sent[0]["skhy"], 1451)
            self.assertEqual(sent[0]["skhynix"], 10000)

            premium, sent = self._check_quotes(145, 1000)
            self.assertGreater(premium, 44.5)
            self.assertLessEqual(premium, 45)
            self.assertEqual(sent, [])
            self.assertEqual(self._latches()[:2], (False, True))

            premium, sent = self._check_quotes(141, 1000)
            self.assertLessEqual(premium, 44.5)
            self.assertGreater(premium, 40.5)
            self.assertEqual(sent, [])
            self.assertEqual(self._latches()[:2], (False, False))

    def test_env_overrides_replace_code_defaults(self):
        os.environ["ALERT_ENABLED"] = "true"
        os.environ["ALERT_LOW"] = "38"
        os.environ["ALERT_HIGH"] = "44"
        os.environ["ALERT_LOW_RESET"] = "38.5"
        os.environ["ALERT_HIGH_RESET"] = "43.5"
        os.environ["ALERT_COOLDOWN_MINUTES"] = "30"
        status = server.alert_status_payload()
        self.assertEqual(status["low_threshold"], 38)
        self.assertEqual(status["high_threshold"], 44)
        self.assertEqual(status["low_reset"], 38.5)
        self.assertEqual(status["high_reset"], 43.5)
        self.assertEqual(status["cooldown_minutes"], 30)
        # 40 is inside an overridden 38–44 band, and 37.9 is below it.
        self.assertEqual(self._check_premium(40), [])
        self.assertEqual(
            [row["kind"] for row in self._check_premium(37.9)],
            ["low"],
        )

    def test_missing_reset_follows_half_point_hysteresis(self):
        os.environ["ALERT_ENABLED"] = "true"
        os.environ["ALERT_LOW"] = "41"
        os.environ["ALERT_HIGH"] = "46"
        status = server.alert_status_payload()
        self.assertEqual(status["low_threshold"], 41)
        self.assertEqual(status["high_threshold"], 46)
        self.assertEqual(status["low_reset"], 41.5)
        self.assertEqual(status["high_reset"], 45.5)
        self.assertEqual(
            [row["kind"] for row in self._check_premium(40.9)],
            ["low"],
        )
        self.assertEqual(self._check_premium(41.4), [])
        self.assertEqual(self._latches()[:2], (True, False))
        self.assertEqual(self._check_premium(41.5), [])
        self.assertEqual(self._latches()[:2], (False, False))

    def test_example_dashboard_and_readme_match_defaults(self):
        example = json.loads(
            (ROOT / "alert_config.example.json").read_text(encoding="utf-8")
        )
        self.assertEqual(example["low_threshold"], 40)
        self.assertEqual(example["high_threshold"], 45)
        self.assertEqual(example["low_reset"], 40.5)
        self.assertEqual(example["high_reset"], 44.5)
        self.assertTrue(example["enabled"])
        self.assertEqual(example["cooldown_minutes"], 30)
        self.assertEqual(example["smtp"]["host"], "smtp.163.com")
        self.assertEqual(example["smtp"]["port"], 465)
        self.assertTrue(example["smtp"]["ssl"])
        self.assertEqual(example["smtp"]["password"], "")
        self.assertEqual(example["to"], "alerts@example.com")
        self.assertEqual(example["smtp"]["user"], "smtp-user@example.com")

        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('<strong id="emailRuleLow">&lt; 40%</strong>', html)
        self.assertIn('<strong id="emailRuleMid">40% – 45%</strong>', html)
        self.assertIn('<strong id="emailRuleHigh">&gt; 45%</strong>', html)
        self.assertIn("回到 40.5% / 44.5% 后解除锁定", html)
        self.assertIn('src="app.js?v=20261218-band-40-45"', html)
        self.assertNotIn("emailRuleUp", html)
        self.assertNotIn("emailRuleDown", html)
        self.assertNotIn("38% – 44%", html)
        self.assertNotIn("每 +2%", html)
        self.assertNotIn("emailAlertTo", html)
        self.assertNotIn("收件", html)

        js = (ROOT / "app.js").read_text(encoding="utf-8")
        self.assertIn("s.low_threshold ?? 40", js)
        self.assertIn("s.high_threshold ?? 45", js)
        self.assertIn("s.low_reset ?? low + 0.5", js)
        self.assertIn("s.high_reset ?? high - 0.5", js)
        self.assertIn("function chooseTimeAxis", js)
        self.assertIn("function formatAxisTick", js)
        self.assertNotIn("emailAlertTo", js)
        self.assertNotIn("s.to", js)
        self.assertNotIn("step_percent", js)
        self.assertNotIn("偶数关卡", js)

        src = (ROOT / "server.py").read_text(encoding="utf-8")
        self.assertIn('cfg.get("low_reset", float(low) + 0.5)', src)
        self.assertIn('cfg.get("high_reset", float(high) - 0.5)', src)
        self.assertIn("premium < low and not latched_low", src)
        self.assertIn("premium > high and not latched_high", src)
        self.assertNotIn("even_level", src)
        self.assertNotIn("ALERT_LEVEL_STEP", src)
        self.assertNotIn("38.5", src)
        self.assertNotIn("43.5", src)

        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("below 40%", readme)
        self.assertIn("above 45%", readme)
        self.assertIn("40.5%", readme)
        self.assertIn("44.5%", readme)
        self.assertIn("ALERT_COOLDOWN_MINUTES", readme)
        self.assertNotIn("even_level", readme)
        self.assertNotIn("step_percent", readme)

    def test_public_status_hides_mailbox_and_mail_still_sends(self):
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
        os.environ["SMTP_PORT"] = "465"
        os.environ["SMTP_SSL"] = "true"
        os.environ["SMTP_USER"] = "smtp-user@example.com"
        os.environ["SMTP_PASSWORD"] = "not-a-real-secret"
        cfg = server.load_alert_config()
        self.assertEqual(cfg["to"], "alerts@example.com")
        self.assertEqual(cfg["smtp"]["user"], "smtp-user@example.com")
        self.assertNotIn("low_threshold", cfg)
        self.assertNotIn("high_threshold", cfg)

        status = server.alert_status_payload()
        self.assertNotIn("to", status)
        self.assertTrue(status["enabled"])
        self.assertTrue(status["smtp_configured"])
        self.assertEqual(status["low_threshold"], 40)
        self.assertEqual(status["high_threshold"], 45)
        self.assertEqual(status["low_reset"], 40.5)
        self.assertEqual(status["high_reset"], 44.5)
        encoded = json.dumps(status)
        self.assertNotIn("alerts@example.com", encoded)
        self.assertNotIn("smtp-user@example.com", encoded)
        self.assertNotIn("@", encoded)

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

        class _FixedDateTime(server.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 18, 9, 30, 5)

        server.smtplib.SMTP_SSL = _CaptureSmtp
        server.send_alert_email = self._real_send
        with patch("server.datetime", _FixedDateTime):
            server.send_alert_email(cfg, "low", 30.0, 130.0, 1000.0)
        self.assertEqual(sent["init"], ("smtp.example.com", 465))
        self.assertEqual(
            sent["login"], ("smtp-user@example.com", "not-a-real-secret")
        )
        self.assertEqual(sent["mail"][0], "smtp-user@example.com")
        self.assertEqual(sent["mail"][1], ["alerts@example.com"])
        parsed = message_from_string(sent["mail"][2])
        subject = "".join(
            part.decode(charset or "utf-8") if isinstance(part, bytes) else part
            for part, charset in decode_header(parsed["Subject"])
        )
        body = parsed.get_payload(decode=True).decode("utf-8")
        self.assertEqual(subject, "[SKHY警报] 溢价偏低 30.00%（<40%）")
        self.assertIn("时间：2026-12-18 09:30:05", body)
        self.assertIn("ADR 溢价已跌破 40%（当前 30.00%）", body)
        self.assertIn("规则：溢价 < 40% 或 > 45% 报警", body)
        self.assertNotIn("偶数关卡", body)
        self.assertNotIn("到达关卡", body)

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

"""Tests für Datenquellen, Aktivitätserkennung und Auswahl (ohne Netzwerk, ohne GTK).

Die Clients (claude, codex) werden durch kleine Python-Skripte im PATH ersetzt.
"""

import json
import os
import stat
import sys
import tempfile
import textwrap
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import providers as p  # noqa: E402

ZERO_USD = {name: 0.0 for name in p.SPEND_PROVIDERS}
ZERO_TOKENS = {name: 0 for name in p.SPEND_PROVIDERS}


CLAUDE_USAGE = {
    "subscription_type": "pro",
    "rate_limits_available": True,
    "rate_limits": {
        "five_hour": {"utilization": 58, "resets_at": "2026-12-07T07:40:00.469008+00:00"},
        "seven_day": {"utilization": 46, "resets_at": "2026-12-12T01:00:00+00:00"},
        "seven_day_opus": None,
        "extra_usage": {"is_enabled": False},
    },
}
CODEX_WINDOWS = {
    "limitId": "codex", "planType": "plus",
    "primary": {"usedPercent": 29, "windowDurationMins": 300, "resetsAt": 1796617838},
    "secondary": {"usedPercent": 82, "windowDurationMins": 10080, "resetsAt": 1796890791},
}
CODEX_PLUS = {"rateLimits": CODEX_WINDOWS, "rateLimitsByLimitId": {"codex": CODEX_WINDOWS}}
CODEX_FREE = {"rateLimits": {
    "limitId": "codex", "planType": "free", "secondary": None,
    "primary": {"usedPercent": 1, "windowDurationMins": 43200, "resetsAt": 1798318276},
}}


def _rollout_line(ts, used, limit_id="codex"):
    return json.dumps({
        "timestamp": ts, "type": "event_msg",
        "payload": {"type": "token_count", "rate_limits": {
            "limit_id": limit_id, "plan_type": "plus",
            "primary": {"used_percent": used, "window_minutes": 300, "resets_at": 1792458598},
            "secondary": {"used_percent": 41.0, "window_minutes": 10080, "resets_at": 1792874734},
        }},
    })


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        env = mock.patch.dict(os.environ, {"PATH": str(self.bin)})
        env.start()
        self.addCleanup(env.stop)

    def fake_client(self, name, body):
        """Legt einen Client an; er schreibt argv und CODEX_HOME nach <name>.args."""
        path = self.bin / name
        path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(f'''
            import json, os, sys, time
            with open({str(self.bin / (name + ".args"))!r}, "w") as fh:
                json.dump({{"argv": sys.argv[1:], "codex_home": os.environ.get("CODEX_HOME"),
                           "api_key": "ANTHROPIC_API_KEY" in os.environ, "pid": os.getpid()}}, fh)
            def send(obj):
                sys.stdout.write(json.dumps(obj) + "\\n")
                sys.stdout.flush()
        ''') + textwrap.dedent(body))
        path.chmod(path.stat().st_mode | stat.S_IEXEC)

    def client_args(self, name):
        return json.loads((self.bin / (name + ".args")).read_text())


class ClientRequestTest(TempDirTest):
    def request(self, timeout=10.0):
        return p._client_request(["fake"], [{"id": 1}], lambda m: m.get("id") == 1, "Fake", timeout)

    def test_skips_noise_and_waits_for_answer_with_open_stdin(self):
        # Wie codex app-server: liest bis EOF, antwortet aber vorher
        self.fake_client("fake", """
            sys.stdout.write("kein json\\n")
            send({"type": "system"})
            line = sys.stdin.readline()
            send({"id": json.loads(line)["id"], "ok": True})
            sys.stdin.read()
        """)
        self.assertEqual(self.request(), {"id": 1, "ok": True})

    def test_answer_split_across_reads_after_large_output(self):
        self.fake_client("fake", """
            sys.stdout.write(json.dumps({"type": "noise", "data": "x" * 200_000}) + "\\n")
            sys.stdout.write('{"id": 1, "o')
            sys.stdout.flush()
            time.sleep(0.3)
            sys.stdout.write('k": true}\\n')
            sys.stdout.flush()
        """)
        self.assertEqual(self.request(), {"id": 1, "ok": True})

    def test_finds_client_in_local_bin_outside_path(self):
        local_bin = self.dir / ".local" / "bin"
        local_bin.parent.mkdir()
        self.bin.rename(local_bin)
        self.bin = local_bin
        self.fake_client("fake", "send({'id': 1})\n")
        with mock.patch.object(p, "HOME", self.dir), mock.patch.dict(os.environ, {"PATH": ""}):
            self.assertEqual(self.request(), {"id": 1})

    def test_exit_without_answer(self):
        self.fake_client("fake", "send({'id': 99})\n")
        with self.assertRaises(RuntimeError) as ctx:
            self.request()
        self.assertNotIsInstance(ctx.exception, p.NetworkError)

    def test_timeout_is_network_error(self):
        self.fake_client("fake", "time.sleep(30)\n")
        start = time.monotonic()
        with self.assertRaises(p.NetworkError):
            self.request(timeout=0.5)
        self.assertLess(time.monotonic() - start, 5)  # Client wird beendet, nicht abgewartet
        with self.assertRaises(ProcessLookupError):
            os.kill(self.client_args("fake")["pid"], 0)  # beendet und abgeholt, kein Zombie

    def test_missing_client(self):
        with mock.patch.object(p, "HOME", self.dir):
            with self.assertRaises(RuntimeError) as ctx:
                self.request()
        self.assertIn("nicht gefunden", str(ctx.exception))


# --------------------------------------------------------------------- Claude


class ClaudeParseTest(unittest.TestCase):
    def test_usage_and_plan(self):
        limits, plan = p.parse_claude_usage(CLAUDE_USAGE)
        self.assertEqual(plan, "pro")
        self.assertEqual([(l.key, l.percent) for l in limits], [("five_hour", 58.0), ("seven_day", 46.0)])
        self.assertEqual(limits[0].resets_at.tzinfo is not None, True)

    def test_utilization_is_percent_even_when_small(self):
        limits, _ = p.parse_claude_usage(
            {"rate_limits": {"five_hour": {"utilization": 1.0}, "seven_day": {"utilization": 0.0}}}
        )
        self.assertEqual([(l.key, l.percent) for l in limits], [("five_hour", 1.0), ("seven_day", 0.0)])

    def test_order_nulls_and_over_100(self):
        limits, _ = p.parse_claude_usage({"rate_limits": {
            "seven_day": {"utilization": 31}, "five_hour": {"utilization": 112.5},
            "seven_day_opus": None, "seven_day_sonnet": {"utilization": None}}})
        self.assertEqual([(l.key, l.percent) for l in limits], [("five_hour", 112.5), ("seven_day", 31.0)])

    def test_not_logged_in_and_empty(self):
        with self.assertRaises(p.AuthError):
            p.parse_claude_usage({"rate_limits_available": False, "rate_limits": None})
        for payload in ({}, {"rate_limits_available": True, "rate_limits": None},
                        {"rate_limits": {"five_hour": None}}, [], "x"):
            with self.subTest(payload=payload), self.assertRaises(RuntimeError) as ctx:
                p.parse_claude_usage(payload)
            self.assertNotIsInstance(ctx.exception, p.AuthError)

    def test_reset_parsing(self):
        self.assertEqual(p.parse_reset("2026-10-23T00:39:59+00:00").tzinfo, timezone.utc)
        self.assertIsNotNone(p.parse_reset("2026-10-23T00:39:59").tzinfo)
        self.assertEqual(p.parse_reset(1792711808000), p.parse_reset(1792711808))
        self.assertIsNone(p.parse_reset("kaputt"))


class ClaudeFetchTest(TempDirTest):
    def setUp(self):
        super().setUp()
        self.account = p.ClaudeAccount(projects=self.dir, credentials=self.dir / "cred.json")

    def claude_answers(self, response):
        self.fake_client("claude", f"""
            request = json.loads(sys.stdin.readline())
            send({{"type": "control_response",
                   "response": dict({response!r}, request_id=request["request_id"])}})
        """)

    def test_get_usage_without_hooks_or_session(self):
        self.claude_answers({"subtype": "success", "response": CLAUDE_USAGE})
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk"}):
            limits, plan = self.account.fetch()
        self.assertFalse(self.client_args("claude")["api_key"])  # Abo statt API-Key
        self.assertEqual((plan, [l.percent for l in limits]), ("pro", [58.0, 46.0]))
        argv = self.client_args("claude")["argv"]
        for flag in ("-p", "--safe-mode", "--no-session-persistence"):
            self.assertIn(flag, argv)

    def test_error_response(self):
        self.claude_answers({"subtype": "error", "error": "kaputt"})
        with self.assertRaises(RuntimeError) as ctx:
            self.account.fetch()
        self.assertIn("kaputt", str(ctx.exception))
        self.assertEqual(p.retry_delay(ctx.exception), p.ERROR_RETRY_SECONDS)

    def test_no_snapshot_offline(self):
        self.claude_answers({"subtype": "success",
                             "response": {"rate_limits_available": True, "rate_limits": None}})
        with self.assertRaises(p.NetworkError):
            self.account.fetch()

    def test_logged_out(self):
        self.claude_answers({"subtype": "success",
                             "response": {"rate_limits_available": False, "rate_limits": None}})
        with self.assertRaises(p.AuthError) as ctx:
            self.account.fetch()
        self.assertEqual(p.retry_delay(ctx.exception), p.AUTH_RETRY_SECONDS)


class ClaudeActivityTest(TempDirTest):
    def session(self, name, model, age):
        path = self.dir / "proj" / f"{name}.jsonl"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"message": {"model": model}}) + "\n"
                        + json.dumps({"message": {"model": "<synthetic>"}}) + "\n")
        os.utime(path, (time.time() - age, time.time() - age))
        return path.stat().st_mtime

    def test_ignores_non_claude_models(self):
        claude_mtime = self.session("a", "claude-opus-5-5", 300)
        self.session("b", "deepseek-flash", 10)  # claude-dsh im selben Ordner
        account = p.ClaudeAccount(projects=self.dir)
        self.assertEqual(account.scan_activity(), claude_mtime)

    def test_many_newer_dsh_sessions(self):
        claude_mtime = self.session("claude", "claude-opus-5-5", 600)
        for i in range(10):
            self.session(f"dsh{i}", "deepseek-flash", 10 + i)
        self.assertEqual(p.ClaudeAccount(projects=self.dir).scan_activity(), claude_mtime)

    def test_model_before_large_tool_output(self):
        path = self.dir / "proj" / "big.jsonl"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"message": {"model": "claude-opus-5-5"}}) + "\n"
                        + json.dumps({"toolUseResult": "x" * (600 * 1024)}) + "\n")
        self.assertEqual(p.ClaudeAccount(projects=self.dir).scan_activity(), path.stat().st_mtime)

    def test_model_split_by_read_block(self):
        path = self.dir / "proj" / "split.jsonl"
        path.parent.mkdir(exist_ok=True)
        # Der letzte Leseblock beginnt mitten im Modellnamen
        path.write_text(json.dumps({"message": {"model": "claude-opus-5-5"}}) + "\n"
                        + "x" * (p.TAIL_BYTES - 10))
        self.assertEqual(p.ClaudeAccount(projects=self.dir).scan_activity(), path.stat().st_mtime)

    def test_empty_model_does_not_hide_last_model(self):
        path = self.dir / "proj" / "empty.jsonl"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"message": {"model": "claude-opus-5-5"}}) + "\n"
                        + json.dumps({"message": {"model": ""}}) + "\n")
        self.assertEqual(p.ClaudeAccount(projects=self.dir).scan_activity(), path.stat().st_mtime)

    def test_search_for_model_stops_at_read_limit(self):
        path = self.dir / "proj" / "huge.jsonl"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"message": {"model": "claude-opus-5-5"}}) + "\n"
                        + "x" * (5 * 1024 * 1024))
        self.assertIsNone(p.ClaudeAccount(projects=self.dir).scan_activity())

    def test_none_without_claude(self):
        self.session("b", "deepseek-flash", 10)
        self.assertIsNone(p.ClaudeAccount(projects=self.dir).scan_activity())


# ---------------------------------------------------------------------- Codex


class CodexParseTest(unittest.TestCase):
    def test_plus(self):
        limits, plan = p.parse_codex_rate_limits(CODEX_PLUS)
        self.assertEqual(plan, "plus")
        self.assertEqual([(l.label, l.percent) for l in limits], [("5-Stunden-Limit", 29.0), ("Wochen-Limit", 82.0)])
        self.assertEqual(limits[0].resets_at.timestamp(), 1796617838)

    def test_free_30_days(self):
        limits, plan = p.parse_codex_rate_limits(CODEX_FREE)
        self.assertEqual((plan, [l.label for l in limits]), ("free", ["30-Tage-Limit"]))

    def test_prefers_codex_bucket(self):
        other = {"limitId": "code_review", "primary": {"usedPercent": 99, "windowDurationMins": 300}}
        limits, _ = p.parse_codex_rate_limits({"rateLimits": other, "rateLimitsByLimitId": {"codex": CODEX_WINDOWS}})
        self.assertEqual(limits[0].percent, 29.0)
        with self.assertRaises(RuntimeError):
            p.parse_codex_rate_limits({"rateLimits": other})

    def test_no_limits(self):
        for payload in ({}, {"rateLimits": {"primary": None}}, None):
            with self.assertRaises(RuntimeError):
                p.parse_codex_rate_limits(payload)

    def test_rollout_line(self):
        ts, limits, plan = p.parse_codex_rollout(_rollout_line("2026-10-19T21:08:21.789Z", 42.0).encode())
        self.assertEqual((plan, [l.percent for l in limits]), ("plus", [42.0, 41.0]))
        self.assertEqual(limits[0].label, "5-Stunden-Limit")
        self.assertGreater(ts, 0)
        self.assertIsNone(p.parse_codex_rollout(_rollout_line("2026-10-19T21:08:21Z", 1, "code_review").encode()))
        self.assertIsNone(p.parse_codex_rollout(b"{kaputt"))

    def test_labels(self):
        self.assertEqual([p.window_label(s) for s in (18000, 604800, 2592000, None)],
                         ["5-Stunden-Limit", "Wochen-Limit", "30-Tage-Limit", "Limit"])
        self.assertEqual([p.short_label(x) for x in ("5-Stunden-Limit", "Wochen-Limit", "30-Tage-Limit",
                                                       "Woche · Sonnet")], ["5 h", "Woche", "30 T", "Sonnet"])


class CodexAccountTest(TempDirTest):
    def setUp(self):
        super().setUp()
        self.home = self.dir / ".codex-b"
        self.home.mkdir()
        self.account = p.CodexAccount(self.home, "B")

    def codex_answers(self, reply):
        # Antwortet erst nach initialize/initialized, wie der echte app-server
        self.fake_client("codex", f"""
            for line in sys.stdin:
                message = json.loads(line)
                if message.get("method") == "initialize":
                    send({{"id": message["id"], "result": {{}}}})
                elif message.get("id") == 2:
                    send(dict({reply!r}, id=2))
        """)

    def test_fetch_uses_profile_home(self):
        self.codex_answers({"result": CODEX_PLUS})
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.dir / ".codex")}):
            limits, plan = self.account.fetch()
        self.assertEqual((plan, len(limits)), ("plus", 2))
        args = self.client_args("codex")
        self.assertEqual((args["argv"], args["codex_home"]), (["app-server"], str(self.home)))

    def test_errors(self):
        self.codex_answers({"error": {"code": -32600,
                                      "message": "codex account authentication required to read rate limits"}})
        with self.assertRaises(p.AuthError) as ctx:
            self.account.fetch()
        self.assertIn("Profil B", str(ctx.exception))
        self.codex_answers({"error": {"code": -32603, "message": "failed to fetch codex rate limits: "
                                      "error sending request for url (https://chatgpt.com/x)"}})
        with self.assertRaises(p.NetworkError):
            self.account.fetch()
        self.codex_answers({"error": {"code": -32603, "message": "failed to fetch codex rate limits"}})
        with self.assertRaises(RuntimeError) as ctx:
            self.account.fetch()
        self.assertNotIsInstance(ctx.exception, (p.AuthError, p.NetworkError))
        self.assertIn("failed to fetch", str(ctx.exception))

    def test_activity_and_live_limits(self):
        day = self.home / "sessions" / "2026" / "10" / "23"
        day.mkdir(parents=True)
        old = day / "rollout-old.jsonl"
        old.write_text(_rollout_line("2026-10-23T08:00:00Z", 10.0) + "\n")
        os.utime(old, (time.time() - 3600, time.time() - 3600))
        new = day / "rollout-new.jsonl"
        new.write_text(_rollout_line("2026-10-23T09:00:00Z", 20.0) + "\n"
                       + _rollout_line("2026-10-23T09:05:00Z", 25.0) + "\n"
                       + json.dumps({"type": "response_item"}) + "\n")
        self.assertEqual(self.account.scan_activity(), new.stat().st_mtime)
        ts, limits, plan = self.account.live_limits()
        self.assertEqual(limits[0].percent, 25.0)
        self.assertIsNone(self.account.live_limits())  # unverändert -> nichts Neues

    def test_quick_scan_between_full_scans(self):
        """Zwischen vollständigen Scans: neueste zwei Tagesordner + zuletzt gefundene Datei."""
        sessions = self.home / "sessions"
        t0 = time.time() - 7200

        def rollout(day, name, mtime):
            path = sessions / day / f"rollout-{name}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}\n")
            os.utime(path, (mtime, mtime))
            return path

        resumed = rollout("2026/09/01", "resumed", t0)
        older = rollout("2026/08/01", "older", t0 - 60)
        rollout("2026/10/22", "yesterday", t0 - 120)
        now = time.time()
        self.assertEqual(self.account.scan_activity(now), t0)  # vollständig: findet die alte Sitzung

        os.utime(resumed, (t0 + 600, t0 + 600))  # zuletzt gefundene Datei läuft weiter
        self.assertEqual(self.account.scan_activity(now + 10), t0 + 600)
        today = rollout("2026/10/23", "today", t0 + 900)  # neue Sitzung im neuesten Tagesordner
        self.assertEqual(self.account.scan_activity(now + 20), today.stat().st_mtime)

        self.account.live_limits()  # Stand der neuesten Sitzung gelesen

        # Alte Sitzung fortgesetzt: Aktivität und Live-Werte erst beim vollständigen Scan
        # (bewusst in Kauf genommen, siehe entscheidungen.md)
        older.write_text(_rollout_line(datetime.fromtimestamp(t0 + 1200, timezone.utc).isoformat(), 50.0) + "\n")
        os.utime(older, (t0 + 1200, t0 + 1200))
        self.assertEqual(self.account.scan_activity(now + 30), t0 + 900)
        self.assertIsNone(self.account.live_limits())
        self.assertEqual(self.account.scan_activity(now + p.FULL_SCAN_SECONDS), t0 + 1200)
        self.assertEqual(self.account.live_limits()[1][0].percent, 50.0)


# ------------------------------------------------------------ Konten/Auswahl


def _account(name, percent=None, activity=None):
    account = p.Account(name, name, name[0])
    if percent is not None:
        account.limits = [p.Limit("k", "Limit", percent, None)]
    account.activity = activity
    return account


class DisplayLimitTest(unittest.TestCase):
    def test_five_hour_preferred_else_next(self):
        claude = p.Account("claude", "Claude", "A")
        claude.limits = [p.Limit("seven_day", "Wochen-Limit", 92, None), p.Limit("five_hour", "5-Stunden-Limit", 20, None)]
        self.assertEqual((claude.display_percent(), claude.max_percent()), (20, 92))
        codex = p.Account("codex:.codex-b", "Codex B", "C")
        codex.limits = [p.Limit("primary", "5-Stunden-Limit", 3, None), p.Limit("secondary", "Wochen-Limit", 50, None)]
        self.assertEqual(codex.display_percent(), 3)
        free = p.Account("codex:.codex", "Codex A", "C")
        free.limits = [p.Limit("primary", "30-Tage-Limit", 1, None)]
        self.assertEqual(free.display_percent(), 1)
        self.assertIsNone(p.Account("x", "x", "x").display_percent())


class ChooseAccountTest(unittest.TestCase):
    def test_active_highest_usage_wins(self):
        now = 10_000.0
        claude = _account("claude", 30, now - 60)
        codex_a = _account("a", 80, now - 7200)  # nicht aktiv
        codex_b = _account("b", 55, now - 30)
        self.assertIs(p.choose_account([claude, codex_a, codex_b], now), codex_b)

    def test_compares_ring_limit_not_week(self):
        now = 10_000.0
        claude = _account("claude", None, now - 10)
        claude.limits = [p.Limit("five_hour", "5-Stunden-Limit", 10, None), p.Limit("seven_day", "Wochen-Limit", 95, None)]
        codex = _account("b", None, now - 10)
        codex.limits = [p.Limit("primary", "5-Stunden-Limit", 40, None), p.Limit("secondary", "Wochen-Limit", 5, None)]
        self.assertIs(p.choose_account([claude, codex], now), codex)

    def test_single_active(self):
        now = 10_000.0
        claude = _account("claude", 30, now - 60)
        codex_b = _account("b", 90, now - 3600)
        self.assertIs(p.choose_account([claude, codex_b], now), claude)

    def test_fallback_last_used_then_first(self):
        now = 10_000.0
        a = _account("a", 10, now - 5000)
        b = _account("b", 20, now - 4000)
        self.assertIs(p.choose_account([a, b], now), b)
        self.assertIs(p.choose_account([_account("x", 5), _account("y", 9)], now).id, "x")
        self.assertIsNone(p.choose_account([_account("x")], now))

    def test_active_without_data_ignored(self):
        now = 10_000.0
        self.assertEqual(p.choose_account([_account("a", None, now), _account("b", 3, now - 9000)], now).id, "b")


class AccountStateTest(unittest.TestCase):
    def test_error_pauses_automatic_refresh(self):
        account = _account("a")
        account.apply_error(RuntimeError("kaputt"), 0.0)
        self.assertEqual(account.retry_after, p.ERROR_RETRY_SECONDS)
        self.assertFalse(account.refresh_due(100, 60))
        self.assertTrue(account.refresh_due(p.ERROR_RETRY_SECONDS + 1, 60))
        account.apply_success([], 400.0)
        self.assertEqual((account.error, account.retry_after), (None, 0.0))

    def test_refresh_due_interval(self):
        account = _account("a", 5)
        account.last_update = 1000.0
        self.assertFalse(account.refresh_due(1059, 60))
        self.assertTrue(account.refresh_due(1060, 60))


class ApplyLiveTest(unittest.TestCase):
    def test_only_fresh_and_newer(self):
        now = 100_000.0
        account = _account("b")
        limits = [p.Limit("primary", "5-Stunden-Limit", 30, None)]
        self.assertFalse(account.apply_live((now - 4 * 86400, limits, "plus"), now))  # alt
        self.assertFalse(account.apply_live(None, now))
        self.assertTrue(account.apply_live((now - 20, limits, "plus"), now))
        self.assertEqual((account.last_update, account.plan), (now - 20, "plus"))
        self.assertFalse(account.apply_live((now - 20, limits, "plus"), now))  # schon übernommen
        account.last_update = now - 5  # Abruf war neuer
        self.assertFalse(account.apply_live((now - 10, limits, "plus"), now))


class ApplyLiveKeepsBackoffTest(unittest.TestCase):
    def test_live_values_do_not_lift_error_pause(self):
        now = 100_000.0
        account = _account("b", 5)
        account.apply_error(RuntimeError("kaputt"), now - 30)
        pause_until = account.retry_after
        limits = [p.Limit("primary", "5-Stunden-Limit", 30, None)]
        self.assertTrue(account.apply_live((now - 5, limits, "plus"), now))
        self.assertEqual((account.limits[0].percent, account.error), (30, None))
        self.assertFalse(account.is_stale())
        self.assertEqual(account.retry_after, pause_until)
        self.assertFalse(account.refresh_due(now, 60))
        self.assertTrue(account.refresh_due(pause_until + 1, 60))  # danach Abruf zur Bestätigung


class DiscoverAndCacheTest(TempDirTest):
    def test_discover_codex_profiles(self):
        for name, auth in ((".codex", True), (".codex-b", True), (".codex-c", False), (".codex-old.bak", True),
                           (".codex-old", True), (".codex-b2", True), (".codex-a", True)):
            (self.dir / name).mkdir()
            if auth:
                (self.dir / name / "auth.json").write_text("{}")
        found = [(a.name, a.short) for a in p.discover_accounts(self.dir)]
        self.assertEqual(found, [("Claude", "A"), ("Codex A", "C"), ("Codex B", "C")])

    def test_cache_roundtrip_and_legacy(self):
        path = self.dir / "usage.json"
        a = _account("claude", 22)
        a.last_update, a.plan = 123.0, "pro"
        b = _account("codex:.codex-b")
        p.save_cache([a, b], path)
        fresh = [_account("claude"), _account("codex:.codex-b")]
        p.restore_cache(fresh, path)
        self.assertEqual((fresh[0].limits[0].percent, fresh[0].last_update, fresh[0].plan), (22.0, 123.0, "pro"))
        self.assertEqual(fresh[1].limits, [])
        path.write_text(json.dumps({"ts": 5.0, "limits": [{"key": "five_hour", "label": "x", "percent": 9}]}))
        legacy = [_account("claude")]
        p.restore_cache(legacy, path)
        self.assertEqual(legacy[0].limits[0].percent, 9.0)


ECB_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01"
                 xmlns="http://www.gesmes.org/xml/2002-08-01">
  <Cube>
    <Cube time="2026-12-17">
      <Cube currency="USD" rate="1.0711"/>
      <Cube currency="CHF" rate="0.9310"/>
    </Cube>
  </Cube>
</gesmes:Envelope>
"""


def _epoch_ms(dt):
    return dt.timestamp() * 1000


def _claude_line(model, message_id, ts, usage, kind="assistant"):
    return json.dumps({
        "type": kind, "timestamp": ts,
        "message": {"id": message_id, "model": model, "usage": usage},
    })


class SpendMathTest(unittest.TestCase):
    def test_week_bounds_monday_to_sunday_local(self):
        start, end = p.week_bounds(datetime(2026, 12, 18, 9, 37))
        self.assertEqual((start.weekday(), start.hour, start.minute, start.second), (0, 0, 0, 0))
        self.assertEqual((start.date(), end.date()), (datetime(2026, 12, 14).date(),
                                                     datetime(2026, 12, 21).date()))
        self.assertEqual(p.week_start_timestamp(datetime(2026, 12, 20, 23, 59)), start.timestamp())
        self.assertGreater(p.week_start_timestamp(datetime(2026, 12, 21, 0, 0)), start.timestamp())

    def test_ecb_parse_and_conversion(self):
        self.assertEqual(p.parse_ecb_usd_rate(ECB_XML), ("2026-12-17", 1.0711))
        with self.assertRaises(ValueError):
            p.parse_ecb_usd_rate(b"<Envelope/>")
        with self.assertRaises(ValueError):
            p.parse_ecb_usd_rate(b"kein xml")
        spend = p.WeeklySpend(
            week_start=0.0, updated_at=0.0,
            usd={p.DEEPSEEK: 1.0711, p.OPENROUTER: 0.0}, usd_per_eur=1.0711,
        )
        self.assertAlmostEqual(spend.eur(p.DEEPSEEK), 1.0)
        self.assertAlmostEqual(spend.total_eur(), 1.0)
        self.assertEqual(spend.tokens, ZERO_TOKENS)
        self.assertEqual(spend.cache_tokens, ZERO_TOKENS)
        self.assertEqual(spend.token_total(), 0)
        no_rate = p.WeeklySpend(week_start=0.0, updated_at=0.0, usd={p.DEEPSEEK: 2.0})
        self.assertIsNone(no_rate.total_eur())
        self.assertIsNone(no_rate.eur(p.DEEPSEEK))

    def test_fx_cache_stale_and_retry(self):
        now = 1000.0
        fetched = p._resolve_fx(now, None, lambda url, timeout: ECB_XML)
        self.assertEqual((fetched["date"], fetched["usd_per_eur"]), ("2026-12-17", 1.0711))
        self.assertEqual((fetched["fetched_at"], fetched["attempt_at"]), (now, now))

        def no_network(*_args):
            raise AssertionError("frischer Kurs darf nicht neu geladen werden")

        fresh = p._resolve_fx(now + 60, fetched, no_network)
        self.assertEqual((fresh["usd_per_eur"], fresh["stale"], fresh["error"]), (1.0711, False, None))

        def offline(*_args):
            raise OSError("offline")

        stale = p._resolve_fx(now + p.FX_CACHE_SECONDS + 1, fetched, offline)
        self.assertEqual((stale["usd_per_eur"], stale["date"]), (1.0711, "2026-12-17"))
        self.assertTrue(stale["stale"])
        self.assertIn("offline", stale["error"])
        self.assertEqual(stale["fetched_at"], now)  # letzter erfolgreicher Abruf bleibt

        retry = p._resolve_fx(now + p.FX_CACHE_SECONDS + 2, stale, no_network)
        self.assertEqual((retry["usd_per_eur"], retry["stale"]), (1.0711, True))

        without_rate = p._resolve_fx(now, None, offline)
        self.assertIsNone(without_rate["usd_per_eur"])
        self.assertFalse(without_rate["stale"])
        self.assertIn("offline", without_rate["error"])

    def test_price_catalog_and_usage_cost(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "models.json"
            path.write_text(json.dumps({
                "deepseek": {"models": {"deepseek-flash": {"cost": {
                    "input": 0.15, "output": 0.6, "cache_read": 0.003,
                }}}},
                "openrouter": {"models": {
                    "vendor/model": {"cost": {
                        "input": 0.1, "output": 0.2, "cache_read": 0.01, "cache_write": 0.3,
                    }},
                    "kaputt": {"cost": {"input": "x"}},
                }},
            }))
            prices = p.load_price_catalog(path)
        self.assertIsNone(p._lookup_price(prices, p.OPENROUTER, "kaputt"))
        self.assertIsNone(p._lookup_price(prices, p.DEEPSEEK, "unbekannt"))
        self.assertAlmostEqual(
            p.usage_cost_usd((1_000_000, 1_000_000, 1_000_000, 1_000_000),
                             p._lookup_price(prices, p.OPENROUTER, "vendor/model")),
            0.1 + 0.2 + 0.01 + 0.3,
        )
        # Ohne Katalog gilt der eingebaute DeepSeek-Fallback
        self.assertIsNotNone(p._lookup_price(p.load_price_catalog(Path("/nicht/da")),
                                             p.DEEPSEEK, "deepseek-flash"))

    def test_opencode_provider_map_and_parse(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "opencode.json"
            config.write_text(json.dumps({"providers": {
                "favourite-models": {"name": "Favourite Models · OpenRouter",
                                     "settings": {"baseURL": "https://openrouter.ai/api/v1",
                                                  "apiKey": "wird ignoriert"}},
                "custom-ds": {"settings": {"baseURL": "https://api.deepseek.com"}},
                "opencode": {"name": "OpenCode"},
            }}))
            mapping = p.load_opencode_provider_map(config)
        self.assertEqual(mapping["deepseek"], p.DEEPSEEK)
        self.assertEqual(mapping["openrouter"], p.OPENROUTER)
        self.assertEqual(mapping["favourite-models"], p.OPENROUTER)
        self.assertEqual(mapping["custom-ds"], p.DEEPSEEK)
        self.assertEqual(mapping["opencode"], p.OPENCODE)

        stats = {"models": [
            {"model": {"id": "deepseek-flash", "providerID": "deepseek"}, "cost": 0.4,
             "tokens": {"input": 100, "output": 10, "reasoning": 5,
                        "cache": {"read": 1000, "write": 20}}},
            {"model": {"id": "deepseek-v4-pro", "providerID": "deepseek"}, "cost": 0.2,
             "tokens": {"input": 200, "output": 20, "reasoning": 0}},
            {"model": {"id": "x/y", "providerID": "openrouter"}, "cost": 0.1,
             "tokens": {"input": 30, "output": 3, "reasoning": 2,
                        "cache": {"read": 300}}},
            {"model": {"id": "model", "providerID": "favourite-models"}, "cost": 0.05,
             "tokens": {"input": 7, "output": 1}},
            {"model": {"id": "deepseek-v4.1-flash-free", "providerID": "opencode"},
             "cost": 0.0,
             "tokens": {"input": 500, "output": 50, "reasoning": 25,
                        "cache": {"read": 5000, "write": 10}}},
            {"model": {"id": "gpt-5.4", "providerID": "opencode"}, "cost": 0.03,
             "tokens": {"input": 1000, "output": 100}},
            {"model": {"id": "kaputt", "providerID": "openrouter"}, "cost": None,
             "tokens": {"input": 9, "output": 1}},
            {"model": {"id": "zen-unbekannt", "providerID": "opencode"}, "cost": None,
             "tokens": {"input": 5, "output": 5}},
            {"model": {"id": "fremd", "providerID": "unbekannt"}, "cost": 0.0,
             "tokens": {"input": 999, "output": 999}},
        ]}
        costs, tokens, cache_tokens, unpriced = p.parse_opencode_usage(stats, mapping)
        self.assertAlmostEqual(costs[p.DEEPSEEK], 0.6)
        self.assertAlmostEqual(costs[p.OPENROUTER], 0.15)
        self.assertAlmostEqual(costs[p.OPENCODE], 0.03)
        self.assertEqual(tokens, {p.DEEPSEEK: 335, p.OPENROUTER: 53, p.OPENCODE: 1685})
        self.assertEqual(cache_tokens,
                         {p.DEEPSEEK: 1020, p.OPENROUTER: 300, p.OPENCODE: 5010})
        self.assertEqual(unpriced, ["OpenRouter · openrouter/kaputt",
                                    "OpenCode · opencode/zen-unbekannt"])
        with self.assertRaises(ValueError):
            p.parse_opencode_usage({"models": "x"}, mapping)

    def test_opencode_stats_command_and_errors(self):
        now = datetime(2026, 12, 18, 10, 0)  # Freitag -> 5 Tage ab Montag
        proc = mock.Mock(returncode=0, stdout='{"models": []}', stderr="")
        with mock.patch.object(p, "_find_optional_client", return_value="/bin/opencode"), \
                mock.patch.object(p.subprocess, "run", return_value=proc) as run:
            self.assertEqual(p._run_opencode_stats(now.timestamp()), {"models": []})
        self.assertEqual(run.call_args.args[0][1:],
                         ["stats", "--days", "5", "--json", "--cost", "--models"])
        with mock.patch.object(p, "_find_optional_client", return_value=None):
            self.assertIsNone(p._run_opencode_stats(now.timestamp()))
        bad = mock.Mock(returncode=0, stdout="kein json", stderr="")
        with mock.patch.object(p, "_find_optional_client", return_value="/bin/opencode"), \
                mock.patch.object(p.subprocess, "run", return_value=bad):
            with self.assertRaises(RuntimeError):
                p._run_opencode_stats(now.timestamp())


class ClaudeDshTokensTest(TempDirTest):
    def test_dedup_week_filter_and_models(self):
        path = self.dir / "proj" / "session.jsonl"
        path.parent.mkdir()
        usage = {"input_tokens": 100, "output_tokens": 50,
                 "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 20}
        path.write_text("\n".join([
            _claude_line("deepseek-flash", "m1", "2026-12-17T22:24:29.267Z", usage),
            _claude_line("deepseek-flash", "m1", "2026-12-17T22:24:29.498Z", usage),
            _claude_line("claude-opus-5-5", "c1", "2026-12-17T22:24:29Z", usage),
            _claude_line("deepseek-flash", "m2", "2026-12-13T22:00:00Z", usage),
            _claude_line("deepseek/deepseek-v4-pro", "m3", "2026-12-16T12:00:00Z",
                         {"input_tokens": 7, "output_tokens": 3}),
            "{kaputt",
        ]) + "\n")
        start, end = p.week_bounds(datetime(2026, 12, 18, 9, 37))
        os.utime(path, (start.timestamp() + 60, start.timestamp() + 60))
        cache = {}
        tokens = p.scan_claude_tokens(self.dir, start.timestamp(), end.timestamp(), cache)
        self.assertEqual(tokens[(p.DEEPSEEK, "deepseek-flash")], [100, 50, 1000, 20])
        self.assertEqual(tokens[(p.OPENROUTER, "deepseek/deepseek-v4-pro")], [7, 3, 0, 0])
        self.assertEqual(len(tokens), 2)

        # unverändert: Cache; danach Änderung -> neu gelesen
        cache_entry = cache[("claude", str(path))]
        path.write_text(path.read_text() + _claude_line(
            "deepseek-flash", "m4", "2026-12-18T08:00:00Z",
            {"input_tokens": 5, "output_tokens": 6}) + "\n")
        os.utime(path, (start.timestamp() + 120, start.timestamp() + 120))
        tokens = p.scan_claude_tokens(self.dir, start.timestamp(), end.timestamp(), cache)
        self.assertNotEqual(cache[("claude", str(path))][0], cache_entry[0])
        self.assertEqual(tokens[(p.DEEPSEEK, "deepseek-flash")], [105, 56, 1000, 20])

    def test_slash_model_without_marker_text(self):
        path = self.dir / "proj" / "openrouter.jsonl"
        path.parent.mkdir()
        path.write_text(_claude_line(
            "z-ai/glm-5.3-flash", "r1", "2026-12-17T12:00:00Z",
            {"input_tokens": 11, "output_tokens": 7},
        ) + "\n")
        start, end = p.week_bounds(datetime(2026, 12, 18, 9, 37))
        os.utime(path, (start.timestamp() + 60, start.timestamp() + 60))
        tokens = p.scan_claude_tokens(self.dir, start.timestamp(), end.timestamp())
        self.assertEqual(tokens, {(p.OPENROUTER, "z-ai/glm-5.3-flash"): [11, 7, 0, 0]})


class DshTokensTest(TempDirTest):
    def dsh_events(self, start):
        def event(provider, model, usage, ts, kind="assistant/message"):
            return json.dumps({"type": kind, "time": ts, "data": {
                "message": {"source": {"provider": provider, "model": model}},
                "usage": usage,
            }}).encode()
        inside = _epoch_ms(start + timedelta(hours=12))
        outside = _epoch_ms(start - timedelta(hours=1))
        return b"\n".join([
            event("deepseek-official", "deepseek-v4-flash",
                  {"inputTokens": 1000, "outputTokens": 500, "cacheReadTokens": 200,
                   "cacheWriteTokens": 0, "reasoningTokens": 300}, inside),
            event("openrouter-glm", "z-ai/glm-5.3-flash",
                  {"inputTokens": 10, "outputTokens": 20}, inside),
            event("favoriten", "xiaomi/mimo-v2.6-pro",
                  {"inputTokens": 1, "outputTokens": 2, "cacheReadTokens": 3}, inside),
            event("deepseek-official", "deepseek-v4-flash",
                  {"inputTokens": 999, "outputTokens": 999}, outside),
            event("deepseek-official", "deepseek-v4-flash",
                  {"inputTokens": 999, "outputTokens": 999}, inside, kind="user/message"),
        ])

    def test_parse_and_scan(self):
        start, end = p.week_bounds(datetime(2026, 12, 18, 9, 37))
        data = self.dsh_events(start)
        tokens = p.parse_dsh_tokens(data, start.timestamp(), end.timestamp())
        self.assertEqual(tokens[(p.DEEPSEEK, "deepseek-v4-flash")], [1000, 500, 200, 0])
        self.assertEqual(tokens[(p.OPENROUTER, "z-ai/glm-5.3-flash")], [10, 20, 0, 0])
        self.assertEqual(tokens[(p.OPENROUTER, "xiaomi/mimo-v2.6-pro")], [1, 2, 3, 0])

        sessions = self.dir / "sessions" / "proj"
        sessions.mkdir(parents=True)
        path = sessions / "session.v4.jsonl.zstd"
        path.write_bytes(b"ersatz")
        os.utime(path, (start.timestamp() + 3600, start.timestamp() + 3600))
        legacy = sessions / "session.jsonl.zstd"  # alte Generation darf nicht doppelt zählen
        legacy.write_bytes(b"alt")
        os.utime(legacy, (start.timestamp() + 7200, start.timestamp() + 7200))
        errors = []
        with mock.patch.object(p, "_read_zstd", return_value=data) as read:
            tokens = p.scan_dsh_tokens(self.dir / "sessions", start.timestamp(),
                                       end.timestamp(), errors=errors)
        read.assert_called_once_with(path)
        self.assertEqual((tokens[(p.DEEPSEEK, "deepseek-v4-flash")], errors),
                         ([1000, 500, 200, 0], []))

        with mock.patch.object(p, "_read_zstd", side_effect=RuntimeError("zstd fehlt")):
            tokens = p.scan_dsh_tokens(self.dir / "sessions", start.timestamp(),
                                       end.timestamp(), errors=errors)
        self.assertEqual((tokens, errors), ({}, ["zstd fehlt"]))

        with mock.patch.object(p, "_read_zstd", side_effect=RuntimeError("zstd fehlt")):
            self.assertEqual(p.scan_dsh_tokens(self.dir / "sessions", start.timestamp(),
                                               end.timestamp()), {})

    def test_provider_precedence(self):
        self.assertEqual(
            p._dsh_provider("deepseek-official", "deepseek/deepseek-chat"), p.DEEPSEEK)
        self.assertEqual(p._dsh_provider("custom", "z-ai/glm-5.3-flash"), p.OPENROUTER)

    def test_inherited_seed_prefix_is_ignored(self):
        start, end = p.week_bounds(datetime(2026, 12, 18, 9, 37))
        inside = _epoch_ms(start + timedelta(hours=12))

        def assistant(seq, inp, outp):
            return json.dumps({
                "type": "assistant/message", "seq": seq, "time": inside,
                "data": {
                    "message": {"source": {"provider": "deepseek-official",
                                           "model": "deepseek-v4-flash"}},
                    "usage": {"inputTokens": inp, "outputTokens": outp},
                },
            })

        def end_seed(seq, inherited):
            data = {"inherited": True} if inherited else {}
            return json.dumps({"type": "session/end-seed", "seq": seq,
                               "time": inside, "data": data})
        data = "\n".join([
            json.dumps({"type": "session", "version": 4, "id": "child",
                        "createdAt": inside, "isSeeded": True}),
            assistant(0, 100, 10),          # vom Eltern-Elternteil geerbt
            end_seed(1, True),              # kopierter älterer Marker
            assistant(2, 200, 20),          # vom Elternlog geerbt
            end_seed(3, True),              # tatsächliche Fork-Grenze
            assistant(4, 7, 3),             # eigener Turn
            end_seed(5, False),
        ]).encode()
        tokens = p.parse_dsh_tokens(data, start.timestamp(), end.timestamp())
        self.assertEqual(tokens, {(p.DEEPSEEK, "deepseek-v4-flash"): [7, 3, 0, 0]})


class WeeklySpendFetchTest(TempDirTest):
    def make_fixture(self, now_dt):
        start, end = p.week_bounds(now_dt)
        config = self.dir / "opencode.json"
        config.write_text(json.dumps({"providers": {
            "favourite-models": {"settings": {"baseURL": "https://openrouter.ai/api/v1"}},
        }}))
        prices = self.dir / "prices.json"
        prices.write_text(json.dumps({
            "deepseek": {"models": {"deepseek-flash": {"cost": {
                "input": 0.15, "output": 0.6, "cache_read": 0.003,
            }}}},
            "openrouter": {"models": {"z-ai/glm-5.3-flash": {"cost": {
                "input": 0.1, "output": 0.2, "cache_read": 0.01,
            }}}},
        }))
        projects = self.dir / "projects" / "proj"
        projects.mkdir(parents=True)
        claude_file = projects / "s.jsonl"
        claude_file.write_text(_claude_line(
            "deepseek-flash", "m1", "2026-12-17T22:24:29Z",
            {"input_tokens": 1_000_000, "output_tokens": 1_000_000,
             "cache_read_input_tokens": 1_000_000},
        ) + "\n")
        os.utime(claude_file, (start.timestamp() + 60, start.timestamp() + 60))
        dsh_dir = self.dir / "dsh"
        dsh_dir.mkdir()
        dsh_file = dsh_dir / "session.jsonl"
        dsh_file.write_text(json.dumps({
            "type": "assistant/message",
            "time": _epoch_ms(start + timedelta(hours=12)),
            "data": {
                "message": {"source": {"provider": "openrouter-glm",
                                       "model": "z-ai/glm-5.3-flash"}},
                "usage": {"inputTokens": 1_000_000, "outputTokens": 1_000_000,
                          "cacheReadTokens": 1_000_000},
            },
        }) + "\n")
        os.utime(dsh_file, (start.timestamp() + 120, start.timestamp() + 120))
        cache = self.dir / "spend.json"
        cache.write_text(json.dumps({"fx": {
            "date": "2026-12-17", "usd_per_eur": 2.0,
            "fetched_at": now_dt.timestamp() - 100,
            "attempt_at": now_dt.timestamp() - 100,
        }}))
        stats = {"models": [
            {"model": {"id": "deepseek-flash", "providerID": "deepseek"}, "cost": 0.5,
             "tokens": {"input": 100, "output": 10, "reasoning": 5,
                        "cache": {"read": 1000, "write": 20}}},
            {"model": {"id": "glm", "providerID": "favourite-models"}, "cost": 0.25,
             "tokens": {"input": 30, "output": 3, "reasoning": 2,
                        "cache": {"read": 300, "write": 0}}},
            {"model": {"id": "deepseek-v4.1-flash-free", "providerID": "opencode"},
             "cost": 0.02,
             "tokens": {"input": 500, "output": 50, "reasoning": 25,
                        "cache": {"read": 5000, "write": 10}}},
        ]}
        return {
            "cache_path": cache, "opencode_config": config, "price_path": prices,
            "claude_projects": self.dir / "projects", "dsh_sessions": dsh_dir,
            "opencode_stats": stats,
        }

    def test_bundles_sources_converts_and_caches(self):
        now_dt = datetime(2026, 12, 18, 10, 0)
        fixture = self.make_fixture(now_dt)

        def no_network(*_args):
            raise AssertionError("frischer FX-Cache darf nicht geladen werden")

        spend = p.fetch_weekly_spend(now_dt, fetcher=no_network, **fixture)
        self.assertEqual(spend.week_start, p.week_bounds(now_dt)[0].timestamp())
        self.assertAlmostEqual(spend.by_source["OpenCode"][p.DEEPSEEK], 0.5)
        self.assertAlmostEqual(spend.by_source["OpenCode"][p.OPENROUTER], 0.25)
        self.assertAlmostEqual(spend.by_source["OpenCode"][p.OPENCODE], 0.02)
        self.assertAlmostEqual(spend.by_source["claude-dsh"][p.DEEPSEEK], 0.15 + 0.6 + 0.003)
        self.assertAlmostEqual(spend.by_source["dsh"][p.OPENROUTER], 0.1 + 0.2 + 0.01)
        self.assertAlmostEqual(spend.usd[p.DEEPSEEK], 0.5 + 0.753)
        self.assertAlmostEqual(spend.usd[p.OPENROUTER], 0.25 + 0.31)
        self.assertAlmostEqual(spend.usd[p.OPENCODE], 0.02)
        self.assertEqual((spend.usd_per_eur, spend.fx_date, spend.fx_stale), (2.0, "2026-12-17", False))
        self.assertAlmostEqual(spend.total_eur(), (0.5 + 0.753 + 0.25 + 0.31 + 0.02) / 2.0)
        self.assertEqual((spend.errors, spend.unpriced), ({}, []))
        self.assertEqual(spend.tokens,
                         {p.DEEPSEEK: 2_000_115, p.OPENROUTER: 2_000_035, p.OPENCODE: 575})
        self.assertEqual(spend.cache_tokens,
                         {p.DEEPSEEK: 1_001_020, p.OPENROUTER: 1_000_300, p.OPENCODE: 5010})
        self.assertEqual(spend.token_total(), 4_000_725)

        cache = fixture["cache_path"]
        p.save_spend(spend, cache)
        restored = p.restore_spend(cache, now_dt)
        self.assertIsNotNone(restored)
        self.assertAlmostEqual(restored.usd[p.DEEPSEEK], spend.usd[p.DEEPSEEK])
        self.assertAlmostEqual(restored.usd[p.OPENCODE], 0.02)
        self.assertAlmostEqual(restored.usd_per_eur, 2.0)
        self.assertAlmostEqual(restored.by_source["dsh"][p.OPENROUTER], 0.31)
        self.assertEqual(restored.tokens, spend.tokens)
        self.assertEqual(restored.cache_tokens, spend.cache_tokens)
        self.assertIsNone(p.restore_spend(cache, now_dt + timedelta(days=8)))

    def test_partial_errors_and_unpriced(self):
        now_dt = datetime(2026, 12, 18, 10, 0)
        fixture = self.make_fixture(now_dt)
        fixture["opencode_stats"] = {}
        projects = self.dir / "projects" / "proj"
        (projects / "unknown.jsonl").write_text(_claude_line(
            "deepseek-unbekannt", "u1", "2026-12-17T22:24:29Z",
            {"input_tokens": 10, "output_tokens": 5},
        ) + "\n")
        os.utime(projects / "unknown.jsonl", (fixture["cache_path"].stat().st_mtime,
                                              fixture["cache_path"].stat().st_mtime))
        spend = p.fetch_weekly_spend(now_dt, fetcher=lambda *_: ECB_XML, **fixture)
        self.assertIn("OpenCode", spend.errors)
        self.assertEqual(spend.by_source["OpenCode"], ZERO_USD)
        self.assertIn(f"{p.DEEPSEEK} · deepseek-unbekannt", spend.unpriced)
        self.assertAlmostEqual(spend.usd[p.DEEPSEEK], 0.753)  # andere Quellen zählen weiter
        self.assertEqual(spend.tokens,
                         {p.DEEPSEEK: 2_000_015, p.OPENROUTER: 2_000_000, p.OPENCODE: 0})
        self.assertEqual(spend.cache_tokens[p.DEEPSEEK], 1_000_000)
        self.assertEqual(spend.cache_tokens[p.OPENROUTER], 1_000_000)

    def test_restore_legacy_cache_without_tokens(self):
        now_dt = datetime(2026, 12, 18, 10, 0)
        start, _end = p.week_bounds(now_dt)
        path = self.dir / "spend.json"
        path.write_text(json.dumps({
            "week_start": start.timestamp(), "updated_at": now_dt.timestamp(),
            "usd": {p.DEEPSEEK: 1.0, p.OPENROUTER: 0.2}, "by_source": {},
            "fx": {"date": "2026-12-17", "usd_per_eur": 1.0},
        }))
        spend = p.restore_spend(path, now_dt)
        self.assertIsNotNone(spend)
        self.assertEqual(spend.usd[p.OPENCODE], 0.0)
        self.assertEqual(spend.tokens, ZERO_TOKENS)
        self.assertEqual(spend.cache_tokens, ZERO_TOKENS)

    def test_restore_ignores_non_finite_and_invalid_cache_numbers(self):
        now_dt = datetime(2026, 12, 18, 10, 0)
        start, _end = p.week_bounds(now_dt)
        path = self.dir / "spend.json"
        path.write_text(json.dumps({
            "week_start": start.timestamp(), "updated_at": now_dt.timestamp(),
            "usd": {p.DEEPSEEK: 1.0, p.OPENROUTER: 0.2, p.OPENCODE: float("nan")},
            "tokens": {p.DEEPSEEK: float("nan"), p.OPENROUTER: float("inf"),
                       p.OPENCODE: 10 ** 400},
            "cache_tokens": {p.DEEPSEEK: float("-inf"), p.OPENROUTER: True,
                             p.OPENCODE: "5"},
            "fx": {"date": "2026-12-17", "usd_per_eur": 1.0},
        }))
        spend = p.restore_spend(path, now_dt)
        self.assertIsNotNone(spend)
        self.assertEqual(spend.usd, {p.DEEPSEEK: 1.0, p.OPENROUTER: 0.2, p.OPENCODE: 0.0})
        self.assertEqual(spend.tokens, ZERO_TOKENS)
        self.assertEqual(spend.cache_tokens, ZERO_TOKENS)

    def test_missing_rate_falls_back_to_usd(self):
        now_dt = datetime(2026, 12, 18, 10, 0)
        fixture = self.make_fixture(now_dt)
        fixture["cache_path"] = self.dir / "kein-cache.json"

        def offline(*_args):
            raise OSError("offline")

        spend = p.fetch_weekly_spend(now_dt, fetcher=offline, **fixture)
        self.assertIsNone(spend.usd_per_eur)
        self.assertIn("offline", spend.fx_error)
        self.assertAlmostEqual(spend.usd[p.DEEPSEEK], 0.5 + 0.753)
        self.assertIn("offline", p.fetch_weekly_spend(
            now_dt, fetcher=offline, **fixture).fx_error)


if __name__ == "__main__":
    unittest.main()

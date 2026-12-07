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
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import providers as p  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()

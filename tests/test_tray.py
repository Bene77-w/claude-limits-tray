"""Tests für Symbol, Tooltip und Menü (ohne laufendes Tray)."""

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import claude_limits_tray as clt  # noqa: E402
import providers as p  # noqa: E402

ZERO_USD = {name: 0.0 for name in p.SPEND_PROVIDERS}
ZERO_TOKENS = {name: 0 for name in p.SPEND_PROVIDERS}


class PresentationTest(unittest.TestCase):
    def test_levels_and_duration(self):
        self.assertEqual([clt._level(x) for x in (0, 69.9, 70, 89.9, 90, 130)],
                         ["ok", "ok", "hot", "hot", "crit", "crit"])
        self.assertEqual([clt._duration(s) for s in (5, 125, 7300, 90000)], ["5 s", "2 Min", "2 Std", "1 T"])

    def test_icon_states_differ(self):
        def alpha_max(img):
            return img.getchannel("A").getextrema()[1]

        empty = clt.render_icon(None, 32)
        self.assertGreater(alpha_max(empty), 0)
        self.assertNotEqual(empty.tobytes(), clt.render_icon(0, 32).tobytes())
        self.assertGreater(alpha_max(clt.render_icon(40, 32)), alpha_max(clt.render_icon(40, 32, stale=True)))
        self.assertNotEqual(clt.render_icon(40, 22, letter="A").tobytes(),
                            clt.render_icon(40, 22, letter="B").tobytes())

    def test_ring_color_follows_highest_limit(self):
        def has_color(img, rgb):
            return any(px[:3] == rgb and px[3] == 255 for px in img.getdata())

        plain = clt.render_icon(20, 32)
        warned = clt.render_icon(20, 32, level_percent=92)  # 5 h bei 20 %, Woche bei 92 %
        self.assertTrue(has_color(plain, clt.LEVEL_RGB["ok"]))
        self.assertTrue(has_color(warned, clt.LEVEL_RGB["crit"]))
        self.assertFalse(has_color(warned, clt.LEVEL_RGB["ok"]))
        self.assertTrue(has_color(clt.render_icon(75, 32), clt.LEVEL_RGB["hot"]))

    def test_pixmaps_format(self):
        for size, _h, data in clt.icon_pixmaps(75, letter="C"):
            self.assertEqual(len(data), size * size * 4)

    def test_account_summary(self):
        account = p.Account("codex:.codex-b", "Codex B", "B")
        self.assertEqual(clt.account_summary(account), "Codex B: lädt …")
        account.plan = "plus"
        account.limits = [p.Limit("primary", "5-Stunden-Limit", 72, None), p.Limit("secondary", "Wochen-Limit", 40, None)]
        self.assertEqual(clt.account_summary(account), "Codex B · Plus: 5 h 72 % · Woche 40 %")
        soon = datetime.now(timezone.utc) + timedelta(hours=2, minutes=5, seconds=30)
        account.limits.append(p.Limit("x", "Woche · Sonnet", 3, soon))
        self.assertTrue(clt.account_summary(account).endswith("Sonnet 3 % (↻ 2 Std 5 Min)"))
        account.error = "HTTP 500"
        self.assertTrue(clt.account_summary(account).endswith("(veraltet)"))

    def test_menu_props(self):
        self.assertEqual(clt.menu_item_props(3)["type"], "separator")
        self.assertEqual(dict(clt.menu_item_props(1, ["label"])), {"label": "Fenster öffnen"})

    def test_spend_formatting_and_summary(self):
        spend = p.WeeklySpend(
            week_start=0, updated_at=0,
            usd={p.DEEPSEEK: 1.0711, p.OPENROUTER: 0.0, p.OPENCODE: 0.0},
            tokens={p.DEEPSEEK: 3_400_000, p.OPENROUTER: 700_000,
                    p.OPENCODE: 35_800_000},
            cache_tokens={p.DEEPSEEK: 270_000_000, p.OPENROUTER: 5_000_000,
                          p.OPENCODE: 33_000_000},
            usd_per_eur=1.0711, fx_date="2026-12-17",
        )
        self.assertEqual(clt.spend_amount_text(spend), "1,00 €")
        self.assertEqual(clt.spend_amount_text(spend, p.DEEPSEEK), "1,00 €")
        self.assertEqual(clt.spend_amount_text(spend, p.OPENROUTER), "0,00 €")
        self.assertEqual(clt.spend_amount_text(spend, p.OPENCODE), "0,00 €")
        self.assertEqual(clt.SPEND_MAX_EUR, 3.50)
        self.assertEqual(clt.spend_bar_fractions(spend),
                         {p.DEEPSEEK: 1.0 / 3.50, p.OPENROUTER: 0.0, p.OPENCODE: 0.0})
        mixed = p.WeeklySpend(week_start=0, updated_at=0,
                              usd={p.DEEPSEEK: 1.75, p.OPENROUTER: 0.35},
                              usd_per_eur=1.0)
        fractions = clt.spend_bar_fractions(mixed)
        self.assertAlmostEqual(fractions[p.DEEPSEEK], 0.5)
        self.assertAlmostEqual(fractions[p.OPENROUTER], 0.1)
        self.assertAlmostEqual(fractions[p.OPENCODE], 0.0)
        self.assertAlmostEqual(sum(fractions.values()), 0.6)
        over = p.WeeklySpend(week_start=0, updated_at=0,
                             usd={p.DEEPSEEK: 3.0, p.OPENROUTER: 1.0},
                             usd_per_eur=1.0)
        fractions = clt.spend_bar_fractions(over)
        self.assertAlmostEqual(sum(fractions.values()), 1.0)
        self.assertAlmostEqual(fractions[p.DEEPSEEK], 0.75)
        self.assertAlmostEqual(fractions[p.OPENROUTER], 0.25)
        self.assertAlmostEqual(fractions[p.OPENCODE], 0.0)
        self.assertEqual(clt.spend_bar_fractions(None), ZERO_USD)
        self.assertEqual(clt.spend_bar_fractions(p.WeeklySpend(week_start=0, updated_at=0)), ZERO_USD)
        token_fractions = clt.token_bar_fractions(spend)
        self.assertAlmostEqual(token_fractions[p.DEEPSEEK], 3_400_000 / 39_900_000)
        self.assertAlmostEqual(token_fractions[p.OPENROUTER], 700_000 / 39_900_000)
        self.assertAlmostEqual(token_fractions[p.OPENCODE], 35_800_000 / 39_900_000)
        self.assertAlmostEqual(sum(token_fractions.values()), 1.0)
        self.assertEqual(clt.token_bar_fractions(None), ZERO_USD)
        self.assertEqual(clt.token_bar_fractions(p.WeeklySpend(week_start=0, updated_at=0)), ZERO_USD)
        empty = p.WeeklySpend(week_start=0, updated_at=0, tokens=ZERO_TOKENS)
        self.assertEqual(clt.token_bar_fractions(empty), ZERO_USD)
        self.assertEqual(clt.spend_summary(spend), "Wochenausgabe: 1,00 €")
        spend.errors = {"OpenCode": "kaputt"}
        self.assertTrue(clt.spend_summary(spend).endswith("(unvollständig)"))
        spend.fx_stale = True
        self.assertTrue(clt.spend_summary(spend).endswith(
            "(unvollständig, Kurs veraltet)"))
        spend.errors, spend.fx_stale = {}, False

        no_rate = p.WeeklySpend(week_start=0, updated_at=0,
                                usd={p.DEEPSEEK: 1.0, p.OPENROUTER: 0.0})
        self.assertEqual(clt.spend_amount_text(no_rate), "1,00 $")
        self.assertEqual(clt.spend_summary(no_rate), "Wochenausgabe: 1,00 $ (ECB-Kurs fehlt)")
        self.assertEqual(clt.spend_summary(None), "Wochenausgabe: lädt …")
        self.assertEqual(clt.spend_summary(None, "kaputt"), "Wochenausgabe: Fehler: kaputt")
        tiny = p.WeeklySpend(week_start=0, updated_at=0,
                             usd={p.DEEPSEEK: 0.001, p.OPENROUTER: 0.0})
        self.assertEqual(clt.spend_amount_text(tiny), "< 0,01 $")

        self.assertEqual(set(clt.SPEND_RGB), {p.DEEPSEEK, p.OPENROUTER, p.OPENCODE})
        self.assertNotEqual(clt.SPEND_RGB[p.DEEPSEEK], clt.SPEND_RGB[p.OPENROUTER])
        self.assertNotIn(clt.SPEND_RGB[p.OPENCODE],
                         (clt.SPEND_RGB[p.DEEPSEEK], clt.SPEND_RGB[p.OPENROUTER]))
        self.assertEqual(clt.token_text(0), "0")
        self.assertEqual(clt.token_text(-5), "0")
        self.assertEqual(clt.token_text(999), "999")
        self.assertEqual([clt.token_text(v) for v in (
            1_000, 1_500, 39_999, 99_950, 359_476, 999_949, 999_950, 999_999,
            1_000_000, 3_400_000, 35_800_000, 999_949_999, 999_950_000,
            1_260_000_000,
        )], ["1k", "1,5k", "40k", "100k", "359k", "999k", "1 Mio", "1 Mio",
             "1 Mio", "3,4 Mio", "35,8 Mio", "999,9 Mio", "1 Mrd", "1,3 Mrd"])
        self.assertEqual(clt.spend_bar_tooltip(spend),
                         "DeepSeek 1,00 € · OpenRouter 0,00 € · OpenCode Zen 0,00 €\n"
                         "Maximum: 3,50 €")
        self.assertEqual(clt.spend_bar_tooltip(None), "Maximum: 3,50 €")
        self.assertEqual(
            clt.spend_token_tooltip(spend),
            "ohne Cache: DeepSeek 3,4 Mio · OpenRouter 700k · OpenCode Zen 35,8 Mio\n"
            "Cache: DeepSeek 270 Mio · OpenRouter 5 Mio · OpenCode Zen 33 Mio",
        )
        self.assertEqual(
            [clt.PROVIDER_DISPLAY[name] for name in p.SPEND_PROVIDERS],
            ["DeepSeek", "OpenRouter", "OpenCode Zen"],
        )
        self.assertEqual(clt.spend_token_summary(spend), "Tokens: 39,9 Mio")
        self.assertEqual(clt.spend_token_summary(None), "Tokens: lädt …")
        self.assertNotIn("geschätzt", clt.spend_summary(spend))
        self.assertNotIn("Kurs vom", clt.CSS)

    def test_reset_text_shows_countdown_only(self):
        reset_at = datetime.now(timezone.utc) + timedelta(hours=2, minutes=10, seconds=30)
        limit = p.Limit("primary", "5-Stunden-Limit", 30, reset_at)
        text = clt._reset_text(limit)
        self.assertEqual(text, f"Wird zurückgesetzt in {clt._countdown(reset_at)}")
        self.assertNotIn("·", text)
        self.assertNotIn(clt._local_time(reset_at), text)
        self.assertEqual(clt._reset_text(p.Limit("primary", "5 h", 30, None)),
                         "Reset-Zeitpunkt unbekannt")

    def test_single_refresh_status_for_all_accounts(self):
        from types import SimpleNamespace

        def account(last_update=None, error=None, refreshing=False, retry_after=0.0):
            return SimpleNamespace(
                last_update=last_update, error=error,
                refreshing=refreshing, retry_after=retry_after,
            )

        now = 1000.0
        accounts = [account(last_update=900.0), account(last_update=980.0)]
        self.assertEqual(clt.overall_status_text(accounts, now), "Aktualisiert vor 20 s")
        self.assertEqual(clt.footer_text(accounts, now),
                         "Aktualisiert vor 20 s · Automatisch alle 60 s")
        accounts[1].error = "HTTP 500"
        accounts[1].retry_after = now + 30
        self.assertEqual(clt.overall_status_text(accounts, now),
                         "Aktualisiert vor 20 s · Nächster Versuch in 30 s")
        accounts[0].error = "HTTP 500"
        self.assertEqual(clt.overall_status_text(accounts, now),
                         "Werte von vor 20 s · Nächster Versuch in 30 s")
        accounts[0].refreshing = True
        self.assertEqual(clt.overall_status_text(accounts, now), "Aktualisiere …")
        self.assertEqual(clt.overall_status_text([], now), "")
        self.assertEqual(clt.footer_text([], now), "Automatisch alle 60 s")
        self.assertEqual(clt.overall_status_text([], now, spend_refreshing=True),
                         "Aktualisiere …")
        self.assertEqual(clt.footer_text([], now, spend_refreshing=True),
                         "Aktualisiere … · Automatisch alle 60 s")

    def test_spend_status_reflects_refresh(self):
        spend = p.WeeklySpend(week_start=0, updated_at=940.0)
        self.assertEqual(clt.spend_status_text(spend, True, 1000.0), "lädt …")
        self.assertEqual(clt.spend_status_text(spend, False, 1000.0),
                         "Aktualisiert vor 1 Min")
        self.assertEqual(clt.spend_status_text(None, False, 1000.0), "")

    def test_manual_refresh_shows_spend_loading(self):
        from types import SimpleNamespace
        from unittest import mock

        app = SimpleNamespace(
            demo=False, _spend_refreshing=False, spend=None, _spend_file_cache={},
            _tick=mock.Mock(), _run_async=mock.Mock(), _apply_spend=object(),
        )
        clt.LimitsApp.refresh_spend(app)
        self.assertTrue(app._spend_refreshing)
        app._tick.assert_called_once_with()
        app._run_async.assert_called_once()


class TimerTest(unittest.TestCase):
    """Takt: sekündlich nur bei offenem Fenster, sonst alle ACTIVITY_SCAN_SECONDS."""

    def test_schedule_switches_interval(self):
        from types import SimpleNamespace
        from unittest import mock

        visible = [False]
        app = SimpleNamespace(
            win=SimpleNamespace(get_visible=lambda: visible[0]), _timer_seconds=0, _periodic=lambda: True
        )
        with mock.patch.object(clt.GLib, "timeout_add_seconds", side_effect=[11, 12, 13]) as add:
            self.assertTrue(clt.LimitsApp._schedule(app))  # Start: 10-s-Takt
            self.assertFalse(clt.LimitsApp._schedule(app))  # unverändert: kein zweiter Timer
            visible[0] = True
            self.assertTrue(clt.LimitsApp._schedule(app))  # Fenster offen: 1 s
            visible[0] = False
            self.assertTrue(clt.LimitsApp._schedule(app))  # wieder zu: 10 s
        self.assertEqual([c.args[0] for c in add.call_args_list], [clt.ACTIVITY_SCAN_SECONDS, 1, clt.ACTIVITY_SCAN_SECONDS])
        self.assertEqual(app._timer_id, 13)


if __name__ == "__main__":
    unittest.main()

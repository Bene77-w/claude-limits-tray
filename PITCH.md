# Claude Limits Tray — Pitch

## Problem

Wer Claude- und ChatGPT/Codex-Abos intensiv nutzt, muss für die Frage „Wie viel ist
noch übrig?" regelmäßig die Nutzungsseiten im Browser oder `/status` öffnen. Das
unterbricht den Arbeitsfluss und passiert meist erst dann, wenn ein Limit schon greift.
Zusätzlich fehlt ein Überblick, was die laufende Woche bei den DeepSeek-,
OpenRouter- und OpenCode-Zen-Zugängen ungefähr gekostet hat und wie viele Tokens
dabei durch sie liefen, ohne dafür verschiedene Abrechnungsportale zu öffnen.

## Lösung

Ein Tray-Symbol in der Cinnamon-Leiste, das den Verbrauch permanent sichtbar macht:
Das Symbol zeigt das gerade benutzte Abo (Buchstabe A = Anthropic/Claude, C = Codex),
bei mehreren gleichzeitig das am stärksten ausgelastete; der Ring zeigt dessen
5-Stunden-Limit (sonst das nächstlängere) und färbt sich orange ab 70 % bzw. rot ab 90 %,
sobald irgendein Limit dieses Abos die Schwelle erreicht. Ein Linksklick öffnet ein kleines Fenster mit allen Abos: Plan, Limits, Prozent,
Reset-Countdown und Reset-Uhrzeit. Dazu zeigt Fenster und Tooltip die geschätzten
Ausgaben der laufenden Kalenderwoche (Mo–So) in Euro und die Token-Mengen,
gebündelt nach DeepSeek, OpenRouter und OpenCode Zen. Kein Browser, kein Kontextwechsel.

## Funktionsumfang (Scope)

**Enthalten**

- Abos: Claude (Claude-Code-Login) und jedes Codex-Profil (`~/.codex` = A, `~/.codex-b` = B)
- Tray-Symbol als StatusNotifierItem mit Ringdiagramm (5-h-Limit, sonst nächstlängeres) und
  Buchstabe; grün, orange ab 70 %, rot ab 90 % (höchstes Limit des Abos)
- Auswahl: Aktivität in den letzten 10 min; mehrere aktiv → höchster Wert im Ring-Limit;
  keins → zuletzt genutzt
- Tooltip ohne Klick: alle Abos mit Limits und Reset-Countdown, angezeigtes mit ▸
- Popup-Fenster (Balkenfarbe je Limit nach denselben Schwellen): je Abo Plan, Status („im Tray“, „aktiv“, „genutzt vor …“), Balken je Limit,
  Prozent, „Wird zurückgesetzt in …" (nur Countdown); eine gemeinsame Aktualisierungsanzeige unten
- Linksklick öffnet, Mittelklick aktualisiert, Rechtsklick zeigt Menü
- Menü: Fenster öffnen, Aktualisieren, Beenden
- Automatische Aktualisierung: 60 s bei offenem Fenster, sonst 5 min je Abo; Codex zusätzlich
  live aus den Sitzungsprotokollen
- Cache je Abo in `~/.cache/claude-limits-tray/usage.json` — Werte sind nach Neustart sofort da
- Wochenausgaben (Mo–So) in € und Token-Mengen im Bereich „Andere": zweite Zeile
  „Tokenusage" mit Gesamttokens ohne Cache der getrackten Dienste (DeepSeek, OpenRouter,
  OpenCode Zen); Quellen OpenCode, claude-dsh (Claude-Projektprotokolle) und dsh
  (komprimierte Sitzungen); Anzeige in Fenster und Tooltip
- Gemeinsamer Ausgabenbalken bis 3,50 € und eigener, zu 100 % gefüllter Token-Anteilsbalken
  mit denselben Anbieterfarben und Farblegende (DeepSeek, OpenRouter, OpenCode Zen);
  Anbieterwerte und Cache-Tokens stehen im Tooltip von Balken bzw. Tokenusage-Zeile
- Wochenausgaben sind geschätzt aus lokalen Nutzungsdaten und Listenpreisen
  (`~/.cache/opencode/models.json` plus DeepSeek-/Free-Fallback), kein Provider-Billing;
  unbekannte Modelle werden als Hinweis gemeldet statt geschätzt
- Umrechnung mit ECB-Tageskurs (12 h gecacht, 10 min Retry, veralteter Kurs markiert,
  sonst USD-Fallback); Quellen-, Preis- und FX-Fehler als Hinweise in der Oberfläche
- Ausgaben-Cache `~/.cache/claude-limits-tray/spend.json`, nur für die aktuelle Kalenderwoche,
  inklusive Token-Zählern
- Fehlerbehandlung: nicht angemeldet, Client fehlt, Zeitüberschreitung, Fehlermeldung des Clients
- Einzelinstanz: ein zweiter Start öffnet nur das bestehende Fenster
- Start/Stopp per `usage-tray start|stop|status` (kein Autostart), `--demo` und `--print`
  als Test-/Diagnosewege
- Timer bei geschlossenem Fenster nur alle 10 s, Symbol-Pixmaps zwischengespeichert

**Nicht enthalten**

- Windows/macOS (reine Linux-/X11-Umsetzung, getestet unter Cinnamon)
- Eigene Token-Erneuerung — abgelaufene Tokens erneuern Claude Code bzw. Codex selbst
- Exakte Provider-Abrechnung oder Verbrauch außerhalb von OpenCode, Claude-Projekten und dsh
- Verlaufsdiagramme, Benachrichtigungen bei Schwellwerten
- Mehrere Claude-Logins gleichzeitig (es zählt der aktuelle Claude-Code-Login)
- Schreiben von Einstellungen in die Claude- oder Codex-Konfiguration

## Bearbeitete und erzeugte Dateien

| Datei | Zeilen | Zweck |
|---|---:|---|
| `~/Projekte/claude-limits-tray/claude_limits_tray.py` | 1256 | Tray-Item, Menü, Fenster, Ausgaben-/Tokenanzeige |
| `~/Projekte/claude-limits-tray/providers.py` | 1630 | Claude/Codex-Abruf, Aktivitätserkennung, Auswahl, Cache, Wochenausgaben/Tokens/FX/Preise |
| `~/Projekte/claude-limits-tray/tests/` | — | Unit-Tests (Abruf über Fake-Clients, Fehlerpfade, Auswahl, Icon, Timer-Takt) |
| `~/Projekte/claude-limits-tray/README.md` | — | Installation, Bedienung, Datenquelle, Fehlerfälle |
| `~/Projekte/claude-limits-tray/usage-tray` | — | Befehl `start`/`stop`/`status` (findet die Instanz über D-Bus) |
| `~/Projekte/claude-limits-tray/install.sh` / `uninstall.sh` | — | Befehl `usage-tray` einrichten bzw. entfernen |
| `~/.local/bin/usage-tray` | — | Symlink auf `usage-tray` (installiert) |
| `~/.cache/claude-limits-tray/usage.json` | — | Laufzeit-Cache der letzten Werte |
| `~/.cache/claude-limits-tray/spend.json` | — | Laufzeit-Cache der Wochenausgaben, Tokens und des ECB-Kurses |
| `~/.cache/claude-limits-tray/tray.log` | — | Ausgaben des letzten `usage-tray start` |

## Technik

- Reines Python 3 mit GTK3, `dbus-python` und Pillow — keine zusätzlichen Pakete
- Das Tray-Symbol wird direkt als StatusNotifierItem über D-Bus bereitgestellt
  (`org.kde.StatusNotifierItem` plus minimales `com.canonical.dbusmenu`);
  ein AppIndicator-Paket ist nicht nötig
- Datenquelle Claude: Control-Request `get_usage` an `claude -p --safe-mode
  --no-session-persistence` im stream-json-Modus (wie das Agent SDK, z. B. in T3 Code)
- Datenquelle Codex: JSON-RPC `account/rateLimits/read` an `codex app-server` mit
  `CODEX_HOME` des Profils; Live-Werte und Aktivität aus
  `<profil>/sessions/**/rollout-*.jsonl`
- Aktivität Claude: Sitzungen in `~/.claude/projects/` mit Claude-Modell (claude-dsh zählt nicht)
- Datenquelle Wochenausgaben/Tokens: `opencode stats --days N --json --cost --models`
  für die Kalenderwoche (Kosten und Tokens je Modell, inklusive OpenCode Zen;
  Custom-Provider über Name/baseURL in `~/.config/opencode/opencode.json` zugeordnet,
  API-Keys ignoriert); Assistant-Usage aus `~/.claude/projects/**/*.jsonl`
  dedupliziert nach `message.id`; `assistant/message` aus
  `~/.dsh/sessions/**/*.jsonl.zstd` via `zstd -dc` (je Sitzung nur die neueste
  Formatgeneration, geerbte Fork-Prefixes vor `session/end-seed` ignoriert); Preise aus
  lokalem OpenCode-Modellcache; Tokens ohne Cache, Cache getrennt im Tooltip
- Die App hält und sendet keine Login-Tokens; Anmeldung und Token-Erneuerung bleiben bei
  Claude Code bzw. Codex. Einzige eigene Netzwerkanfrage ist der ECB-Tageskurs
  (`eurofxref-daily.xml`, höchstens alle 12 h); Ausgaben selbst werden lokal geschätzt
- Aufbau: `providers.py` (Daten, ohne GTK) und `claude_limits_tray.py` (Oberfläche)
- Abruf läuft in einem Hintergrund-Thread, die Oberfläche bleibt bedienbar
- Fenster ist rahmenlos, abgerundet, öffnet neben dem Mauszeiger innerhalb der
  Arbeitsfläche (also nie hinter der Leiste)

## Status

23.10.2026: Prototyp überarbeitet (Token-Wahl, Prozent-Umrechnung, 429-Backoff,
Panel-Neustart, Fokus) und um Codex-Abos erweitert (Branch `feature/codex-abos`,
Review-Anker `c492ca5`). Das Symbol zeigt das gerade benutzte Abo; bei mehreren
das mit dem höchsten Verbrauch. Review (Konformität + Logik) mit Befunden
behoben. 42 Unit-Tests; live geprüft mit echten Daten
(Claude Pro, Codex A Free, Codex B Plus) und End-to-End mit simuliertem
Codex-Profil auf eigenem D-Bus.

14.11.2026: Befehl `usage-tray start|stop|status` statt Autostart; Timer bei
geschlossenem Fenster 10 s statt 1 s; Symbol-Pixmaps gecacht; Codex-Archiv nur
alle 5 min vollständig gescannt (Branch `usage-tray-cli`, Review-Anker `b020e9a`).
Gemessen über 120 s bei geschlossenem Fenster (b020e9a → 6e608a0): Kontextwechsel
126 → 33, CPU-Ticks 16 → 10, RAM unverändert ~61 MB; Scan 8,3 → 2,8 ms. Final
Review abgenommen (`docs/reviews/usage-tray-cli/`); 44 Unit-Tests.

18.12.2026: Wochenausgaben (Mo–So) in € nach DeepSeek/OpenRouter aus OpenCode,
claude-dsh und dsh ergänzt, mit ECB-Kurs, Preis-Fallback, Cache und Fehlerhinweisen
(Branch `feature/wochenausgaben`, Ausgangscommit `8611732`). Review-Befunde zu
dsh-Formatgenerationen und geerbten Fork-Prefixes behoben; 62 Unit-Tests; live mit
lokalen Daten geprüft (Woche ~1,45 € geschätzt aus 1,55 USD).

20.12.2026: Token-Mengen je Anbieter (DeepSeek, OpenRouter, OpenCode Zen) neben den
Ausgaben ergänzt; Tokens ohne Cache, Cache im Zeilen-Tooltip, gemeinsame
Anbieterlegende statt separater Balken (Branch `feature/token-tracking`, Ausgangscommit
`c2636db`). Review-Befunde behoben (OpenCode-Zen-Kosten zählen mit, Tooltip auf der
ganzen Zeile, nicht-finite Cache-Werte, Rundung bei 1 Mrd); 64 Unit-Tests; live
geprüft (Woche ~2,00 € geschätzt; 3,5 Mio/0,7 Mio/4,2 Mio Tokens ohne Cache, rund
268 Mio/18k/77 Mio Cache-Tokens).

20.12.2026: Oberfläche auf das Wesentliche reduziert: Bereich „Andere" mit zweiter
Zeile „Tokenusage" und Gesamttokens statt Anbieterzeilen (Anbieter- und Cache-Werte
im Tooltip), eine gemeinsame Aktualisierungsanzeige für alle Abos, Reset nur als
„Wird zurückgesetzt in …" ohne Datum/Uhrzeit; 66 Unit-Tests. Danach Ausgabenbalken
wieder direkt unter Wochenausgabe und eigener Token-Anteilsbalken zu 100 % unter
Tokenusage. Farblegende im Bereich Andere ergänzt (Grau = OpenCode Zen).

## Nächste Schritte (optional)

1. Optionale Desktop-Benachrichtigung ab 80 % / 100 %
2. Kleine Verlaufsgrafik der letzten 24 h aus dem Cache
3. Paketierung als `.deb`

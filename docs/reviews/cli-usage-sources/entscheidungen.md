# Entscheidungen cli-usage-sources

Auftrag: Limits nicht mehr über die undokumentierten Endpunkte (`/api/oauth/usage`, `/backend-api/wham/usage`) mit selbst gelesenem Token abfragen, sondern wie T3 Code über die Schnittstellen der Clients. Ausgangscommit `1d693f0`, Branch `cli-usage-sources`.

## Implementierungsentscheidungen

| Entscheidung/Annahme | Begründung | Bezug |
|---|---|---|
| Claude: `get_usage` direkt im stream-json-Protokoll von `claude -p` statt über das Agent SDK | Das SDK spricht genau dieses Protokoll; ein Python-/Node-Paket als Abhängigkeit brächte nichts dazu. Live geprüft mit Claude Code 2.1.337 | `providers.py` `CLAUDE_COMMAND`, `ClaudeAccount.fetch` |
| `--safe-mode` und `--no-session-persistence` | Ohne sie liefen bei jeder Abfrage die SessionStart-Hooks und MCP-Server des Users; eine Sitzungsdatei würde die Aktivitätserkennung verfälschen. `--bare` scheidet aus, weil es OAuth nicht liest | `CLAUDE_COMMAND` |
| Codex: `codex app-server`, `initialize` → `initialized` → `account/rateLimits/read`, stdin bis zur Antwort offen | app-server endet sofort bei EOF, ohne offene Anfragen zu beantworten (live geprüft, codex-cli 0.174.0) | `_client_request`, `CODEX_MESSAGES` |
| `CODEX_HOME` immer explizit je Profil setzen | Der User hat `CODEX_HOME=~/.codex-b` global gesetzt; ohne Überschreiben fragte jedes Profil Codex B ab | `CodexAccount.fetch` |
| 429-Backoff (`RateLimitError`, Streak, Sperre der manuellen Aktualisierung) entfernt | Die Clients geben keinen HTTP-Status weiter, es gibt kein Signal mehr dafür. Claude Code teilt einen Snapshot über alle Prozesse, fragt den Server höchstens einmal je 60 s und pausiert bei 429 selbst; häufiges Aktualisieren erzeugt dort also keine Serveraufrufe. Codex fragt bei jedem Abruf; ein eigener Backoff des app-servers ist nicht belegt, Fehler pausieren hier 3 min (offline 1 min) – bei Abruf alle 5 min bzw. 60 s mit offenem Fenster ausreichend | `retry_delay`, `Account` |
| Codex-Fehler mit „authentication required“ → `AuthError`, sonst `RuntimeError` mit Clientmeldung | Einziger stabil erkennbarer Fall; die Meldung des Clients wird angezeigt | `CodexAccount.fetch` |
| Offline → `NetworkError` (Neuversuch nach 60 s): Codex-Meldung „error sending request“, Claude `rate_limits: null` bei `rate_limits_available: true`, Zeitüberschreitung (30 s) | Beide Clients antworten offline sofort statt zu hängen (Review, mit `unshare -rn` geprüft) | `_client_request`, `parse_claude_usage`, `CodexAccount.fetch` |
| Claude-Werte aus dem Snapshot von Claude Code gelten als frisch | Die Antwort von `get_usage` enthält kein Alter; Claude Code liefert den Snapshot offline bis zu 1 h. In README dokumentiert; ein eigener Altersschätzer wäre Raten | `ClaudeAccount.fetch`, README |
| `get_usage` mit `skip_behaviors: true` | Sonst liest Claude Code bei jedem Abruf alle Transkripte der letzten 7 Tage (gemessen 1,6 → 0,85 s CPU) | `CLAUDE_USAGE_REQUEST` |
| `ANTHROPIC_API_KEY` für `claude -p` entfernen | Mit gesetztem Key nutzte `-p` den Key statt des Abo-Logins und meldete „kein Abo“ | `ClaudeAccount.fetch` |
| Beenden: nach Antwort 5 s auf Ende per EOF warten, sonst sofort SIGTERM, nach 5 s SIGKILL an die Prozessgruppe | Claude Code schreibt beim Beenden seinen Snapshot; ein hängender Client soll den Abruf nicht verlängern | `_client_request` |
| `~/.local/bin` zusätzlich zum `PATH` durchsuchen | Dort installieren beide Clients; beim Start über Desktop-Autostart fehlt es oft im `PATH` | `_find_client` |
| Tests mit Fake-Clients (Python-Skripte im `PATH`) statt Mock von `_client_request` | prüft echte Prozess-, stdin- und Timeout-Behandlung | `tests/test_providers.py` |

## Reviewbefunde

Review: Generalist (Opus, high), Anker `1d693f0..8289c2b`, Runde 1. Keine kritischen oder hohen Befunde.

| Befund | Schweregrad | Umgang | Begründung/Belege |
|---|---|---|---|
| Claude zeigt offline bis 1 h alte Snapshot-Werte als frisch | MITTEL | teilweise behoben | `rate_limits: null` → `NetworkError` mit Hinweis; Alter selbst nicht erkennbar, in README dokumentiert |
| Offline-Pfad `NetworkError` griff praktisch nie | MITTEL | behoben | Codex „error sending request“ → `NetworkError`; Test ergänzt |
| `skip_behaviors` fehlt | MITTEL | behoben | live geprüft: `rate_limits` unverändert, `behaviors: null` |
| 2 s bis SIGKILL knapp, kein `killpg` | MITTEL | behoben | siehe Entscheidung zum Beenden; Test prüft, dass kein Prozess bleibt |
| Subprozess erbt gesamte Umgebung | MITTEL | teilweise behoben | `ANTHROPIC_API_KEY` entfernt (Test). `CLAUDECODE`/`CLAUDE_CODE_*` bleiben: Prüfer fand keine Wirkung, und `CLAUDE_CODE_OAUTH_TOKEN` muss erhalten bleiben |
| Testlücken (zerstückelte Zeile, >64 KiB, `~/.local/bin`, Restprozess) | MITTEL | behoben | vier Fälle ergänzt |
| Codex-Antwort nur über `id == 2` | NIEDRIG | behoben | zusätzlich `"method" not in m` |
| stderr verworfen | NIEDRIG | akzeptiert | Meldung nennt den Client; `--print` reicht zur Diagnose |
| redundanter Fallback `or "Unbekannter Fehler"` | NIEDRIG | behoben | |
| PITCH.md veraltet | NIEDRIG | behoben | |

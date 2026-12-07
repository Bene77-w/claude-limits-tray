# Entscheidungen cli-usage-sources

Auftrag: Limits nicht mehr über die undokumentierten Endpunkte (`/api/oauth/usage`, `/backend-api/wham/usage`) mit selbst gelesenem Token abfragen, sondern wie T3 Code über die Schnittstellen der Clients. Ausgangscommit `1d693f0`, Branch `cli-usage-sources`.

## Implementierungsentscheidungen

| Entscheidung/Annahme | Begründung | Bezug |
|---|---|---|
| Claude: `get_usage` direkt im stream-json-Protokoll von `claude -p` statt über das Agent SDK | Das SDK spricht genau dieses Protokoll; ein Python-/Node-Paket als Abhängigkeit brächte nichts dazu. Live geprüft mit Claude Code 2.1.337 | `providers.py` `CLAUDE_COMMAND`, `ClaudeAccount.fetch` |
| `--safe-mode` und `--no-session-persistence` | Ohne sie liefen bei jeder Abfrage die SessionStart-Hooks und MCP-Server des Users; eine Sitzungsdatei würde die Aktivitätserkennung verfälschen. `--bare` scheidet aus, weil es OAuth nicht liest | `CLAUDE_COMMAND` |
| Codex: `codex app-server`, `initialize` → `initialized` → `account/rateLimits/read`, stdin bis zur Antwort offen | app-server endet sofort bei EOF, ohne offene Anfragen zu beantworten (live geprüft, codex-cli 0.174.0) | `_client_request`, `CODEX_MESSAGES` |
| `CODEX_HOME` immer explizit je Profil setzen | Der User hat `CODEX_HOME=~/.codex-b` global gesetzt; ohne Überschreiben fragte jedes Profil Codex B ab | `CodexAccount.fetch` |
| 429-Backoff (`RateLimitError`, Streak, Sperre der manuellen Aktualisierung) entfernt | Die Clients geben keinen HTTP-Status weiter, es gibt kein Signal mehr dafür. Claude Code liefert offline/gesperrt zwischengespeicherte Werte; jeder andere Fehler pausiert 3 min | `retry_delay`, `Account` |
| Codex-Fehler mit „authentication required“ → `AuthError`, sonst `RuntimeError` mit Clientmeldung | Einziger stabil erkennbarer Fall; die Meldung des Clients wird angezeigt | `CodexAccount.fetch` |
| Zeitüberschreitung (30 s) → `NetworkError` | Ein hängender Client wartet praktisch nur auf das Netz; Neuversuch nach 60 s | `_client_request` |
| `~/.local/bin` zusätzlich zum `PATH` durchsuchen | Dort installieren beide Clients; beim Start über Desktop-Autostart fehlt es oft im `PATH` | `_find_client` |
| Tests mit Fake-Clients (Python-Skripte im `PATH`) statt Mock von `_client_request` | prüft echte Prozess-, stdin- und Timeout-Behandlung | `tests/test_providers.py` |

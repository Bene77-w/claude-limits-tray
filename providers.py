"""Datenquellen der Tray-App: Claude- und Codex-Abos.

Ohne GTK/D-Bus, damit Abruf, Aktivitätserkennung und Auswahl testbar bleiben.
Die Limits kommen über die offiziellen Schnittstellen der Clients: Claude Code
(`get_usage` im stream-json-Modus) und `codex app-server`
(`account/rateLimits/read`). Die App liest und sendet selbst keine Tokens.
"""

from __future__ import annotations

import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME = Path.home()
CLAUDE_CREDENTIALS = HOME / ".claude" / ".credentials.json"
CLAUDE_PROJECTS = HOME / ".claude" / "projects"
CACHE_FILE = HOME / ".cache" / "claude-limits-tray" / "usage.json"
CLIENT_NAME = "claude-limits-tray"
CLIENT_VERSION = "1.3"
FETCH_TIMEOUT = 30.0            # Start des Clients plus Abfrage

ACTIVE_SECONDS = 600            # so lange gilt ein Abo nach der letzten Nutzung als "in Benutzung"
NETWORK_RETRY_SECONDS = 60      # offline oder Client antwortet nicht rechtzeitig
ERROR_RETRY_SECONDS = 180       # Fehlermeldung des Clients, kaputte Antwort
AUTH_RETRY_SECONDS = 300        # nicht angemeldet (Dateiänderung löst früher aus)
TAIL_BYTES = 256 * 1024         # so viel vom Ende einer Sitzungsdatei wird gelesen
FULL_SCAN_SECONDS = 300         # Abstand vollständiger Scans des Codex-Sitzungsarchivs

# Reihenfolge und Beschriftung der Claude-Limits
CLAUDE_LIMIT_KEYS = [
    ("five_hour", "5-Stunden-Limit"),
    ("seven_day", "Wochen-Limit"),
    ("seven_day_sonnet", "Woche · Sonnet"),
    ("seven_day_opus", "Woche · Opus"),
    ("seven_day_oauth_apps", "Woche · Apps"),
    ("seven_day_cowork", "Woche · Cowork"),
]


# ---------------------------------------------------------------- Datenmodell


@dataclass
class Limit:
    key: str
    label: str
    percent: float
    resets_at: datetime | None


class AuthError(RuntimeError):
    """Der Client ist nicht (mehr) angemeldet."""


class NetworkError(RuntimeError):
    """Der Client erreicht seinen Server nicht oder antwortet nicht rechtzeitig."""


def retry_delay(exc: Exception) -> int:
    """Wartezeit bis zum nächsten automatischen Versuch nach einem Fehler."""
    if isinstance(exc, AuthError):
        return AUTH_RETRY_SECONDS
    if isinstance(exc, NetworkError):
        return NETWORK_RETRY_SECONDS
    return ERROR_RETRY_SECONDS


def _epoch_seconds(value: float) -> float:
    # Claude Code speichert Zeitpunkte in Millisekunden
    return value / 1000.0 if value > 1e11 else float(value)


def parse_reset(value):
    if not value:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(_epoch_seconds(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    # Ohne Zeitzone als UTC werten, sonst scheitert der Vergleich mit "jetzt"
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def window_label(seconds: float | None) -> str:
    """Beschriftung eines Limit-Fensters aus seiner Länge."""
    if not seconds:
        return "Limit"
    hours = round(seconds / 3600)
    if hours == 168:
        return "Wochen-Limit"
    if hours < 48:
        return f"{hours}-Stunden-Limit"
    return f"{round(hours / 24)}-Tage-Limit"


def short_label(label: str) -> str:
    """Kurzform für den Tooltip: "5-Stunden-Limit" -> "5 h"."""
    label = label.split(" · ")[-1]
    return (
        label.replace("-Stunden-Limit", " h")
        .replace("-Tage-Limit", " T")
        .replace("Wochen-Limit", "Woche")
    )


def _find_client(name: str) -> str:
    """Pfad des Clients; ~/.local/bin auch dann, wenn es im PATH der Sitzung fehlt."""
    path = os.pathsep.join(filter(None, (os.environ.get("PATH"), str(HOME / ".local" / "bin"))))
    exe = shutil.which(name, path=path)
    if exe is None:
        raise RuntimeError(f"`{name}` nicht gefunden – ist der Client installiert?")
    return exe


def _client_request(cmd: list[str], messages: list[dict], is_answer, label: str,
                    timeout: float = FETCH_TIMEOUT, env: dict | None = None):
    """Startet einen Client im JSON-Zeilen-Modus, schickt `messages` und liefert
    die erste Antwortzeile, für die `is_answer` wahr ist.

    stdin bleibt bis zur Antwort offen, weil `codex app-server` bei EOF sofort
    endet. Nach der Antwort endet der Client selbst (EOF), sonst und bei
    Fehlern per SIGTERM, zuletzt SIGKILL für seine ganze Prozessgruppe; er
    läuft nie über die Abfrage hinaus.
    """
    try:
        proc = subprocess.Popen(
            [_find_client(cmd[0]), *cmd[1:]],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=HOME, env=env, start_new_session=True,
        )
    except OSError as exc:
        raise RuntimeError(f"{label} ließ sich nicht starten: {type(exc).__name__}") from None
    answered = False
    try:
        try:
            proc.stdin.write(b"".join(json.dumps(m).encode() + b"\n" for m in messages))
            proc.stdin.flush()
        except OSError:
            raise RuntimeError(f"{label} wurde ohne Antwort beendet.") from None
        deadline = time.monotonic() + timeout
        buffer = b""
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not sel.select(remaining):
                    raise NetworkError(f"{label} antwortet nicht (Zeitüberschreitung).")
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    raise RuntimeError(f"{label} wurde ohne Antwort beendet.")
                *lines, buffer = (buffer + chunk).split(b"\n")
                for line in lines:
                    try:
                        message = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(message, dict) and is_answer(message):
                        answered = True
                        return message
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        # Claude Code schreibt beim Beenden noch seinen Limit-Snapshot: nach
        # einer Antwort Zeit lassen, einen hängenden Client sofort beenden
        for stop in ((None,) if answered else ()) + (proc.terminate,):
            if stop:
                stop()
            try:
                proc.wait(timeout=5)
                break
            except subprocess.TimeoutExpired:
                pass
        else:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        proc.stdout.close()


def _tail(path: Path, size: int = TAIL_BYTES) -> bytes:
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        fh.seek(max(0, fh.tell() - size))
        return fh.read()


def _last_match(path: Path, regex: re.Pattern, skip=(), limit: int = 16 * TAIL_BYTES):
    """Letzter Treffer von `regex` in der Datei, rückwärts in Blöcken gelesen.

    Große Tool-Ausgaben am Sitzungsende verdrängen die letzte Modellzeile oft
    aus einem einzelnen Block; darum bis `limit` Bytes weiterlesen.
    """
    with open(path, "rb") as fh:
        end = fh.seek(0, os.SEEK_END)
        start = end
        while start > 0 and end - start < limit:
            start = max(0, start - TAIL_BYTES)
            fh.seek(start)
            # Überlappung, damit ein Treffer an der Blockgrenze nicht verloren geht
            data = fh.read(min(end, start + TAIL_BYTES + 512) - start)
            hits = [m for m in regex.findall(data) if m not in skip]
            if hits:
                return hits[-1]
            end = start
    return None


def _newest(paths) -> tuple[float, Path] | None:
    best = None
    for path in paths:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if best is None or mtime > best[0]:
            best = (mtime, path)
    return best


def _mtime(path: Path | None) -> float | None:
    try:
        return path.stat().st_mtime if path else None
    except OSError:
        return None


# --------------------------------------------------------------------- Konten


class Account:
    """Ein Abo mit seinen zuletzt bekannten Limits und dem Abrufzustand."""

    def __init__(self, account_id: str, name: str, short: str):
        self.id = account_id
        self.name = name
        self.short = short  # Buchstabe im Tray-Symbol
        self.plan: str | None = None
        self.limits: list[Limit] = []
        self.last_update: float | None = None
        self.activity: float | None = None  # Zeitpunkt der letzten Nutzung
        self.error: str | None = None
        self.auth_failed = False
        self.cred_mtime: float | None = None
        self.retry_after = 0.0
        self.refreshing = False

    # --- von Unterklassen bereitgestellt -------------------------------
    def fetch(self) -> tuple[list[Limit], str | None]:
        raise NotImplementedError

    def credentials_path(self) -> Path | None:
        return None

    def scan_activity(self) -> float | None:
        return None

    def live_limits(self):
        """(Zeitpunkt, Limits, Plan) aus lokalen Protokollen, falls vorhanden."""
        return None

    # --- Zustand --------------------------------------------------------
    @property
    def title(self) -> str:
        return f"{self.name} · {self.plan.capitalize()}" if self.plan else self.name

    def max_percent(self) -> float | None:
        """Höchster Verbrauch über alle Limits - bestimmt die Warnfarbe im Tray."""
        return max((limit.percent for limit in self.limits), default=None)

    def display_limit(self) -> Limit | None:
        """Limit für den Ring: das 5-Stunden-Limit, sonst das nächstlängere."""
        for limit in self.limits:
            if limit.key == "five_hour" or limit.label == "5-Stunden-Limit":
                return limit
        return self.limits[0] if self.limits else None

    def display_percent(self) -> float | None:
        limit = self.display_limit()
        return limit.percent if limit else None

    def is_stale(self) -> bool:
        return bool(self.error and self.limits)

    def is_active(self, now: float) -> bool:
        return self.activity is not None and now - self.activity <= ACTIVE_SECONDS

    def apply_success(self, limits, now: float, plan: str | None = None):
        self.limits = limits
        self.plan = plan or self.plan
        self.last_update = now
        self.error = None
        self.auth_failed = False
        self.retry_after = 0.0

    def apply_live(self, live, now: float) -> bool:
        """Lokal protokollierte Limits übernehmen, wenn sie neu und frisch sind.

        Alte Protokolle (z. B. von vor Tagen) zeigen längst zurückgesetzte
        Werte - die kommen dann nur noch über den Abruf.
        """
        if not live:
            return False
        ts, limits, plan = live
        if now - ts > ACTIVE_SECONDS or (self.last_update is not None and ts <= self.last_update):
            return False
        # Nur die Werte übernehmen: eine Fehlerpause oder ein Auth-Fehler gilt
        # weiter für den Abruf, die Anzeige ist aber nicht mehr veraltet.
        self.limits = limits
        self.plan = plan or self.plan
        self.last_update = ts
        self.error = None
        return True

    def apply_error(self, exc: Exception, now: float):
        self.error = str(exc) or type(exc).__name__
        self.auth_failed = isinstance(exc, AuthError)
        self.cred_mtime = _mtime(self.credentials_path())
        # Bei Fehlern nicht im Minutentakt weiter anfragen
        self.retry_after = now + retry_delay(exc)

    def refresh_due(self, now: float, interval: float) -> bool:
        if self.auth_failed and _mtime(self.credentials_path()) != self.cred_mtime:
            return True  # Client hat den Token vermutlich erneuert
        if now < self.retry_after:
            return False
        if self.error or self.retry_after:
            return True  # Wartezeit nach dem Fehler ist abgelaufen
        return self.last_update is None or now - self.last_update >= interval


# --- Claude ----------------------------------------------------------------


CLAUDE_COMMAND = [
    "claude", "-p", "--safe-mode", "--no-session-persistence",
    "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
]
"""--safe-mode: keine Hooks, MCP-Server oder Plugins; --no-session-persistence:
keine Sitzungsdatei, die die Aktivitätserkennung als Nutzung werten würde.
Ohne Nutzernachricht schickt Claude Code keine Anfrage an ein Modell.

Claude Code teilt einen Limit-Snapshot über alle seine Prozesse, fragt den
Server höchstens einmal je Minute und pausiert bei 429 selbst. Offline liefert
es den Snapshot bis zu einer Stunde weiter, ohne sein Alter anzugeben."""
CLAUDE_USAGE_REQUEST = {
    "type": "control_request", "request_id": "usage",
    # ohne skip_behaviors liest Claude Code alle Transkripte der letzten 7 Tage
    "request": {"subtype": "get_usage", "skip_behaviors": True},
}


def parse_claude_usage(response) -> tuple[list[Limit], str | None]:
    """Antwort auf `get_usage`. `utilization` ist ein Prozentwert
    (0..100, über 100 möglich): 1.0 heißt 1 %."""
    if not isinstance(response, dict):
        raise RuntimeError("Unerwartete Antwort von Claude Code.")
    if response.get("rate_limits_available") is False:
        raise AuthError("Kein Claude-Abo angemeldet. Claude Code starten und /login ausführen.")
    data = response.get("rate_limits")
    if not isinstance(data, dict):
        # kein Snapshot jünger als eine Stunde und der Server nicht erreichbar
        raise NetworkError("Claude Code hat keine aktuellen Limits (offline?).")
    limits = []
    for key, label in CLAUDE_LIMIT_KEYS:
        entry = data.get(key)
        if not isinstance(entry, dict):
            continue
        try:
            pct = float(entry["utilization"])
        except (KeyError, TypeError, ValueError):
            continue
        limits.append(Limit(key, label, max(0.0, pct), parse_reset(entry.get("resets_at"))))
    if not limits:
        raise RuntimeError("Antwort enthielt keine Limit-Daten.")
    plan = response.get("subscription_type")
    return limits, plan if isinstance(plan, str) else None


def _is_claude_answer(message: dict) -> bool:
    response = message.get("response")
    return (message.get("type") == "control_response" and isinstance(response, dict)
            and response.get("request_id") == CLAUDE_USAGE_REQUEST["request_id"])


_MODEL_RE = re.compile(rb'"model":\s*"([^"]+)"')


class ClaudeAccount(Account):
    def __init__(self, projects: Path = CLAUDE_PROJECTS, credentials: Path = CLAUDE_CREDENTIALS):
        super().__init__("claude", "Claude", "A")  # A = Anthropic
        self.projects = projects
        self.credentials = credentials
        self._model_cache: dict[Path, tuple[float, str | None]] = {}

    def fetch(self, timeout: float = FETCH_TIMEOUT):
        # Ohne ANTHROPIC_API_KEY, sonst nutzt `claude -p` den Key statt des Abos
        env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
        answer = _client_request(
            CLAUDE_COMMAND, [CLAUDE_USAGE_REQUEST], _is_claude_answer, "Claude Code", timeout, env
        )["response"]
        if answer.get("subtype") != "success":
            raise RuntimeError(f"Claude Code: {answer.get('error') or 'Abfrage fehlgeschlagen'}")
        return parse_claude_usage(answer.get("response"))

    def credentials_path(self):
        # Ändert sich bei /login; nur das Änderungsdatum wird gelesen
        return self.credentials

    def _last_model(self, path: Path, mtime: float) -> str | None:
        cached = self._model_cache.get(path)
        if cached and cached[0] == mtime:
            return cached[1]
        try:
            found = _last_match(path, _MODEL_RE, skip=(b"<synthetic>",))
        except OSError:
            found = None
        model = found.decode(errors="replace") if found else None
        self._model_cache[path] = (mtime, model)
        return model

    def scan_activity(self, check: int = 50):
        """Letzte Claude-Code-Nutzung mit Claude-Modell.

        Sitzungen mit anderen Modellen (z. B. claude-dsh mit DeepSeek) zählen
        nicht, obwohl sie im selben Ordner liegen. Geprüft werden die neuesten
        `check` Sitzungen; das Ergebnis je Datei wird bis zur nächsten
        Änderung zwischengespeichert.
        """
        files = []
        for path in self.projects.glob("*/*.jsonl"):
            try:
                files.append((path.stat().st_mtime, path))
            except OSError:
                continue
        files.sort(reverse=True)
        for mtime, path in files[:check]:
            model = self._last_model(path, mtime)
            if model and model.startswith("claude"):
                return mtime
        return None


# --- Codex -----------------------------------------------------------------


def _codex_limit(key: str, window, pct_key: str, minutes_key: str, reset_key: str):
    if not isinstance(window, dict):
        return None
    try:
        pct = float(window[pct_key])
    except (KeyError, TypeError, ValueError):
        return None
    minutes = window.get(minutes_key)
    seconds = minutes * 60 if isinstance(minutes, (int, float)) else None
    return Limit(key, window_label(seconds), max(0.0, pct), parse_reset(window.get(reset_key)))


def parse_codex_rate_limits(result) -> tuple[list[Limit], str | None]:
    """Antwort von `account/rateLimits/read` (wie `/status` in Codex)."""
    by_id = result.get("rateLimitsByLimitId") if isinstance(result, dict) else None
    rate = by_id.get("codex") if isinstance(by_id, dict) else None
    if rate is None and isinstance(result, dict):
        rate = result.get("rateLimits")
    if not isinstance(rate, dict) or rate.get("limitId") not in (None, "codex"):
        raise RuntimeError("Antwort enthielt keine Limit-Daten.")
    limits = [
        limit
        for key in ("primary", "secondary")
        if (limit := _codex_limit(key, rate.get(key), "usedPercent", "windowDurationMins", "resetsAt"))
    ]
    if not limits:
        raise RuntimeError("Antwort enthielt keine Limit-Daten.")
    plan = rate.get("planType")
    return limits, plan if isinstance(plan, str) else None


CODEX_COMMAND = ["codex", "app-server"]
CODEX_MESSAGES = [
    {"id": 1, "method": "initialize",
     "params": {"clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION}}},
    {"method": "initialized"},
    {"id": 2, "method": "account/rateLimits/read"},
]


def parse_codex_rollout(line: bytes):
    """(Zeitpunkt, Limits, Plan) aus einer token_count-Zeile eines Codex-Rollouts."""
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    payload = entry.get("payload") if isinstance(entry, dict) else None
    rate = payload.get("rate_limits") if isinstance(payload, dict) else None
    if not isinstance(rate, dict) or rate.get("limit_id") not in (None, "codex"):
        return None
    ts = parse_reset(entry.get("timestamp"))
    if ts is None:
        return None
    limits = [
        limit
        for key in ("primary", "secondary")
        if (limit := _codex_limit(key, rate.get(key), "used_percent", "window_minutes", "resets_at"))
    ]
    if not limits:
        return None
    plan = rate.get("plan_type")
    return ts.timestamp(), limits, plan if isinstance(plan, str) else None


class CodexAccount(Account):
    def __init__(self, home: Path, profile: str):
        super().__init__(f"codex:{home.name}", f"Codex {profile}", "C")  # C = Codex, Profil im Namen
        self.home = home
        self.login_msg = f"Codex-Profil {profile} nicht angemeldet. Codex in diesem Profil starten und anmelden."
        self._newest: tuple[float, Path] | None = None
        self._live_seen: tuple[float, Path] | None = None
        self._full_scan_at = float("-inf")

    def fetch(self, timeout: float = FETCH_TIMEOUT):
        # CODEX_HOME immer setzen: ein geerbter Wert zeigte sonst auf ein anderes Profil
        answer = _client_request(
            CODEX_COMMAND, CODEX_MESSAGES, lambda m: m.get("id") == 2 and "method" not in m,
            f"Codex ({self.name})",
            timeout, env={**os.environ, "CODEX_HOME": str(self.home)},
        )
        error = answer.get("error")
        if error is not None:
            message = error.get("message") if isinstance(error, dict) else None
            if isinstance(message, str) and "authentication required" in message:
                raise AuthError(self.login_msg)
            if isinstance(message, str) and "error sending request" in message:
                raise NetworkError("Codex erreicht den Server nicht (offline?).")
            raise RuntimeError(f"Codex: {message or 'Abfrage fehlgeschlagen'}")
        return parse_codex_rate_limits(answer.get("result"))

    def credentials_path(self):
        return self.home / "auth.json"

    def scan_activity(self, now: float | None = None):
        """Codex hängt bei jeder Antwort an die Rollout-Datei der Sitzung an.

        Das Archiv (`sessions/JJJJ/MM/TT/`) wächst ohne Grenze. Darum nur alle
        FULL_SCAN_SECONDS alles prüfen, dazwischen die zwei neuesten
        Tagesordner plus die zuletzt gefundene Datei. Eine fortgesetzte ältere
        Sitzung fällt so spätestens beim nächsten vollständigen Scan auf.
        """
        now = time.time() if now is None else now
        sessions = self.home / "sessions"
        if now - self._full_scan_at >= FULL_SCAN_SECONDS:
            self._full_scan_at = now
            candidates = list(sessions.glob("*/*/*/rollout-*.jsonl"))
        else:
            days = sorted(sessions.glob("*/*/*"))[-2:]
            candidates = [f for day in days for f in day.glob("rollout-*.jsonl")]
            if self._newest:
                candidates.append(self._newest[1])
        self._newest = _newest(candidates)
        return self._newest[0] if self._newest else None

    def live_limits(self):
        """Neueste Limits aus der zuletzt geschriebenen Sitzung, ohne Netzwerk."""
        newest = self._newest
        if newest is None or newest == self._live_seen:
            return None
        self._live_seen = newest
        try:
            data = _tail(newest[1])
        except OSError:
            return None
        for line in reversed(data.splitlines()):
            if b'"rate_limits"' in line and (found := parse_codex_rollout(line)):
                return found
        return None


# ------------------------------------------------------------ Kontenauswahl


def discover_accounts(home: Path = HOME) -> list[Account]:
    """Claude plus jedes Codex-Profil (~/.codex = A, ~/.codex-b = B, ...)."""
    accounts: list[Account] = [ClaudeAccount()]
    used = set()
    for path in sorted(home.glob(".codex*")):
        if path.name == ".codex":
            profile = "A"
        elif path.name.startswith(".codex-") and len(path.name) == 8 and path.name[-1].isalpha():
            profile = path.name[-1].upper()  # ~/.codex-b = B; Backups wie .codex-old zählen nicht
        else:
            continue
        if profile in used or not (path.is_dir() and (path / "auth.json").is_file()):
            continue
        used.add(profile)
        accounts.append(CodexAccount(path, profile))
    return accounts


def choose_account(accounts: list[Account], now: float) -> Account | None:
    """Welches Abo das Tray-Symbol zeigt.

    In Benutzung (Aktivität in den letzten ACTIVE_SECONDS) hat Vorrang; bei
    mehreren gleichzeitig das mit dem höchsten Verbrauch im Ring-Limit
    (5 Stunden, sonst das nächstlängere). Ist keins aktiv, das zuletzt genutzte.
    """
    with_data = [a for a in accounts if a.limits]
    active = [a for a in with_data if a.is_active(now)]
    if active:
        return max(active, key=lambda a: a.display_percent() or 0.0)
    used = [a for a in with_data if a.activity is not None]
    if used:
        return max(used, key=lambda a: a.activity)
    return with_data[0] if with_data else None


# -------------------------------------------------------------------- Cache


def save_cache(accounts: list[Account], path: Path = CACHE_FILE):
    payload = {
        "accounts": {
            a.id: {
                "ts": a.last_update,
                "plan": a.plan,
                "limits": [
                    {
                        "key": l.key,
                        "label": l.label,
                        "percent": l.percent,
                        "resets_at": l.resets_at.isoformat() if l.resets_at else None,
                    }
                    for l in a.limits
                ],
            }
            for a in accounts
            if a.limits
        }
    }
    tmp = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload))
        os.replace(tmp, path)  # atomar: nie eine halb geschriebene Datei
    except OSError:
        pass


def restore_cache(accounts: list[Account], path: Path = CACHE_FILE):
    """Zuletzt geladene Werte übernehmen (überlebt Neustarts)."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    entries = data.get("accounts")
    if entries is None and "limits" in data:
        entries = {"claude": data}  # Format bis Version 1.1 (nur Claude)
    if not isinstance(entries, dict):
        return
    for account in accounts:
        entry = entries.get(account.id)
        try:
            account.limits = [
                Limit(e["key"], e["label"], float(e["percent"]), parse_reset(e.get("resets_at")))
                for e in entry["limits"]
            ]
            account.last_update = float(entry.get("ts") or 0.0) or None
            account.plan = entry.get("plan")
        except (KeyError, TypeError, ValueError):
            continue


# --------------------------------------------------------------------- Demo


class DemoAccount(Account):
    def __init__(self, account_id, name, short, plan, percents, active_ago):
        super().__init__(account_id, name, short)
        self._plan = plan
        self._percents = percents
        self._active_ago = active_ago

    def fetch(self):
        now = datetime.now(timezone.utc)
        resets = [timedelta(hours=2, minutes=17), timedelta(days=3, hours=4)]
        labels = ["5-Stunden-Limit", "Wochen-Limit"]
        return [
            Limit(f"demo{i}", labels[i], pct, now + resets[i]) for i, pct in enumerate(self._percents)
        ], self._plan

    def scan_activity(self):
        return None if self._active_ago is None else time.time() - self._active_ago


def demo_accounts() -> list[Account]:
    return [
        DemoAccount("claude", "Claude", "A", "pro", [34, 93], 120),
        DemoAccount("codex:.codex", "Codex A", "C", "free", [12], None),
        DemoAccount("codex:.codex-b", "Codex B", "C", "plus", [72, 40], 30),
    ]

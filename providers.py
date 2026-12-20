"""Datenquellen der Tray-App: Claude- und Codex-Limits sowie Wochenausgaben.

Ohne GTK/D-Bus, damit Abruf, Aktivitätserkennung, Auswahl und Ausgaben testbar
bleiben. Die Limits kommen über die offiziellen Schnittstellen der Clients:
Claude Code (`get_usage` im stream-json-Modus) und `codex app-server`
(`account/rateLimits/read`). Die App liest und sendet selbst keine Tokens;
für die geschätzten Wochenausgaben fragt sie nur den ECB-Tageskurs ab.
"""

from __future__ import annotations

import json
import math
import os
import re
import selectors
import shutil
import signal
import subprocess
import time
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME = Path.home()
CLAUDE_CREDENTIALS = HOME / ".claude" / ".credentials.json"
CLAUDE_PROJECTS = HOME / ".claude" / "projects"
OPENCODE_CONFIG = HOME / ".config" / "opencode" / "opencode.json"
PRICE_CACHE = HOME / ".cache" / "opencode" / "models.json"
DSH_SESSIONS = HOME / ".dsh" / "sessions"
CACHE_FILE = HOME / ".cache" / "claude-limits-tray" / "usage.json"
SPEND_CACHE_FILE = HOME / ".cache" / "claude-limits-tray" / "spend.json"
ECB_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
CLIENT_NAME = "claude-limits-tray"
CLIENT_VERSION = "1.3"
FETCH_TIMEOUT = 30.0            # Start des Clients plus Abfrage
FX_TIMEOUT = 10.0
FX_CACHE_SECONDS = 12 * 3600    # ECB veröffentlicht den Tageskurs werktags
FX_RETRY_SECONDS = 10 * 60      # nach einem Fehlschlag nicht sofort erneut fragen

DEEPSEEK = "DeepSeek"
OPENROUTER = "OpenRouter"
OPENCODE = "OpenCode"
SPEND_PROVIDERS = (DEEPSEEK, OPENROUTER, OPENCODE)
TOKEN_PROVIDERS = SPEND_PROVIDERS
SPEND_SOURCES = (OPENCODE, "claude-dsh", "dsh")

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


@dataclass
class WeeklySpend:
    """Geschätzte Ausgaben und Tokens der laufenden Kalenderwoche (Mo–So).

    Beides ist nach Anbieter gebündelt (DeepSeek, OpenRouter und OpenCode
    Zen); Tokens zählen ohne Cache (Cache steht separat in `cache_tokens`).
    """

    week_start: float
    updated_at: float
    usd: dict[str, float] = field(default_factory=lambda: {name: 0.0 for name in SPEND_PROVIDERS})
    by_source: dict[str, dict[str, float]] = field(default_factory=dict)
    tokens: dict[str, int] = field(default_factory=lambda: {name: 0 for name in TOKEN_PROVIDERS})
    cache_tokens: dict[str, int] = field(
        default_factory=lambda: {name: 0 for name in TOKEN_PROVIDERS}
    )
    usd_per_eur: float | None = None
    fx_date: str | None = None
    fx_fetched_at: float | None = None
    fx_attempt_at: float | None = None
    fx_stale: bool = False
    fx_error: str | None = None
    errors: dict[str, str] = field(default_factory=dict)
    unpriced: list[str] = field(default_factory=list)

    def total_usd(self) -> float:
        return sum(self.usd.get(name, 0.0) for name in SPEND_PROVIDERS)

    def eur(self, provider: str | None = None) -> float | None:
        if not self.usd_per_eur:
            return None
        usd = self.total_usd() if provider is None else self.usd.get(provider, 0.0)
        return usd / self.usd_per_eur

    def total_eur(self) -> float | None:
        return self.eur()

    def token_total(self, provider: str | None = None) -> int:
        if provider is None:
            return sum(self.tokens.get(name, 0) for name in TOKEN_PROVIDERS)
        return self.tokens.get(provider, 0)

    def cache_token_total(self, provider: str | None = None) -> int:
        if provider is None:
            return sum(self.cache_tokens.get(name, 0) for name in TOKEN_PROVIDERS)
        return self.cache_tokens.get(provider, 0)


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


def _find_optional_client(name: str) -> str | None:
    """Pfad des Clients; ~/.local/bin auch dann, wenn es im PATH der Sitzung fehlt."""
    path = os.pathsep.join(filter(None, (os.environ.get("PATH"), str(HOME / ".local" / "bin"))))
    return shutil.which(name, path=path)


def _find_client(name: str) -> str:
    exe = _find_optional_client(name)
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


# ------------------------------------------------------------------ Ausgaben


DEFAULT_PRICES = {
    # USD je Million Tokens, Fallback wenn der OpenCode-Modellcache fehlt
    DEEPSEEK: {
        "deepseek-flash": {"input": 0.15, "output": 0.6, "cache_read": 0.003},
        "deepseek-v4-flash": {"input": 0.15, "output": 0.6, "cache_read": 0.003},
        "deepseek-v4-flash-vision-exp": {"input": 0.15, "output": 0.6, "cache_read": 0.003},
        "deepseek-v4-pro": {"input": 0.66, "output": 1.98, "cache_read": 0.022},
    },
    OPENROUTER: {
        "openrouter/free": {"input": 0.0, "output": 0.0},
    },
}


def _short_text(value, limit: int = 140) -> str:
    text = " ".join(str(value).split())
    return (text or type(value).__name__)[:limit]


def _load_json(path: Path):
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(path: Path, payload):
    tmp = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, ensure_ascii=False))
        os.replace(tmp, path)  # atomar: nie eine halb geschriebene Datei
    except OSError:
        pass


def _local_naive(now=None) -> datetime:
    if now is None:
        return datetime.now()
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(now)
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now
        return datetime.fromtimestamp(now.timestamp())
    raise TypeError("now muss ein Zeitstempel oder datetime sein")


def week_bounds(now=None) -> tuple[datetime, datetime]:
    """Lokale Kalenderwoche: Montag 00:00 bis Montag 00:00 der Folgewoche."""
    local = _local_naive(now)
    monday = (local - timedelta(days=local.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return monday.astimezone(), (monday + timedelta(days=7)).astimezone()


def week_start_timestamp(now=None) -> float:
    return week_bounds(now)[0].timestamp()


# --- Wechselkurs (ECB) ------------------------------------------------------


def parse_ecb_usd_rate(xml_data) -> tuple[str, float]:
    """(Datum, USD je EUR) aus der täglichen ECB-Referenzkursliste."""
    try:
        root = ET.fromstring(xml_data)
    except ET.ParseError as exc:
        raise ValueError("ECB-Kurs nicht lesbar.") from exc
    for cube in root.iter():
        if not cube.tag.endswith("Cube"):
            continue
        date = cube.attrib.get("time")
        if not date:
            continue
        for child in cube:
            if not child.tag.endswith("Cube") or child.attrib.get("currency") != "USD":
                continue
            try:
                rate = float(child.attrib["rate"])
            except (KeyError, TypeError, ValueError):
                break
            if rate > 0:
                return date, rate
            break
    raise ValueError("ECB-Antwort enthält keinen USD-Kurs.")


def _fetch_url(url: str, timeout: float) -> bytes:
    request = urllib.request.Request(
        url, headers={"User-Agent": f"{CLIENT_NAME}/{CLIENT_VERSION}"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def _resolve_fx(now: float, previous: dict | None, fetcher=None) -> dict:
    """ECB-Kurs aus dem Cache nutzen oder höchstens alle FX_CACHE_SECONDS holen.

    Ohne aktuellen Kurs bleibt der zuletzt gespeicherte erhalten (als veraltet
    markiert). Schlägt der Abruf fehl, wird FX_RETRY_SECONDS gewartet.
    """
    rate = date = fetched_at = attempt_at = None
    error = None
    stale = False
    if isinstance(previous, dict):
        raw_rate = previous.get("usd_per_eur")
        if isinstance(raw_rate, (int, float)) and not isinstance(raw_rate, bool) and raw_rate > 0:
            rate = float(raw_rate)
        if isinstance(previous.get("date"), str):
            date = previous["date"]
        for key in ("fetched_at", "attempt_at"):
            value = previous.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if key == "fetched_at":
                    fetched_at = float(value)
                else:
                    attempt_at = float(value)
        if isinstance(previous.get("error"), str):
            error = previous["error"]
        stale = bool(previous.get("stale")) and rate is not None
    if rate is not None and fetched_at is not None and now - fetched_at < FX_CACHE_SECONDS:
        return {"date": date, "usd_per_eur": rate, "fetched_at": fetched_at,
                "attempt_at": attempt_at, "stale": False, "error": None}
    waiting = attempt_at is not None and now - attempt_at < FX_RETRY_SECONDS and bool(error)
    if waiting:
        stale = rate is not None
    else:
        attempt_at = now
        fetch = _fetch_url if fetcher is None else fetcher
        try:
            date, rate = parse_ecb_usd_rate(fetch(ECB_URL, FX_TIMEOUT))
        except Exception as exc:  # noqa: BLE001 - Beträge bleiben auch ohne Kurs nutzbar
            error = _short_text(exc) or "ECB-Kurs nicht verfügbar"
            stale = rate is not None
        else:
            fetched_at = attempt_at = now
            error = None
            stale = False
    return {"date": date, "usd_per_eur": rate, "fetched_at": fetched_at,
            "attempt_at": attempt_at, "stale": stale, "error": error}


# --- Modellpreise -----------------------------------------------------------


def _price_from_cost(cost) -> dict | None:
    if not isinstance(cost, dict):
        return None
    price = {}
    for key in ("input", "output", "cache_read", "cache_write"):
        value = cost.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            price[key] = float(value)
    return price if "input" in price and "output" in price else None


def load_price_catalog(path: Path | None = None) -> dict[str, dict[str, dict]]:
    """Preise (USD je Million Tokens) aus dem lokalen OpenCode-Modellcache."""
    prices = {
        provider: {model: dict(cost) for model, cost in models.items()}
        for provider, models in DEFAULT_PRICES.items()
    }
    data = _load_json(PRICE_CACHE if path is None else Path(path))
    if data is None:
        return prices
    for provider_id, provider_data in data.items():
        models = provider_data.get("models") if isinstance(provider_data, dict) else None
        if not isinstance(models, dict):
            continue
        provider_key = str(provider_id).strip().lower()
        if "openrouter" in provider_key:
            provider_key = OPENROUTER
        elif "deepseek" in provider_key:
            provider_key = DEEPSEEK
        target = prices.setdefault(provider_key, {})
        for model_id, model_data in models.items():
            cost = _price_from_cost(model_data.get("cost") if isinstance(model_data, dict) else None)
            if cost:
                target[str(model_id)] = cost
    return prices


def _lookup_price(prices: dict, provider: str, model: str) -> dict | None:
    return (prices.get(provider) or {}).get(model)


def usage_cost_usd(usage, price: dict) -> float:
    """USD-Kosten aus (input, output, cache_read, cache_write) und Listenpreis.

    `reasoning` ist in Modellkatalogen ein Output-Preis und in den Protokollen
    ein Teil von output – er wird daher nicht zusätzlich berechnet.
    """
    input_rate = price.get("input", 0.0)
    output_rate = price.get("output", 0.0)
    cache_read_rate = price.get("cache_read", input_rate)
    cache_write_rate = price.get("cache_write", input_rate)
    inp, outp, cache_read, cache_write = usage
    return (
        inp * input_rate + outp * output_rate
        + cache_read * cache_read_rate + cache_write * cache_write_rate
    ) / 1_000_000


# --- OpenCode ---------------------------------------------------------------


def load_opencode_provider_map(path: Path | None = None) -> dict[str, str]:
    """Provider-IDs den bekannten Anbietern zuordnen.

    Liest aus der OpenCode-Konfiguration nur Namen und Basis-URLs, um
    eigene OpenRouter-/DeepSeek-Provider zu erkennen; andere Felder
    (insbesondere API-Keys) werden weder gespeichert noch verwendet.
    """
    mapping = {
        "deepseek": DEEPSEEK,
        "openrouter": OPENROUTER,
        "opencode": OPENCODE,  # OpenCode Zen
    }
    data = _load_json(OPENCODE_CONFIG if path is None else Path(path))
    if data is None:
        return mapping
    for section in ("providers", "provider"):
        providers = data.get(section)
        if not isinstance(providers, dict):
            continue
        for provider_id, config in providers.items():
            if not isinstance(config, dict) or provider_id in mapping:
                continue
            settings = config.get("settings") if isinstance(config.get("settings"), dict) else {}
            options = config.get("options") if isinstance(config.get("options"), dict) else {}
            urls = [
                settings.get("baseURL"), settings.get("baseUrl"),
                options.get("baseURL"), options.get("baseUrl"),
                config.get("baseURL"), config.get("baseUrl"),
            ]
            base_text = " ".join(str(u).lower() for u in urls if isinstance(u, str))
            name = str(config.get("name") or "").lower()
            if "openrouter" in base_text or "openrouter" in name:
                mapping[str(provider_id)] = OPENROUTER
            elif "deepseek" in base_text or "deepseek" in name:
                mapping[str(provider_id)] = DEEPSEEK
    return mapping


def _run_opencode_stats(now: float, env: dict | None = None):
    """`opencode stats` für die laufende Kalenderwoche; None ohne OpenCode-CLI."""
    executable = _find_optional_client("opencode")
    if executable is None:
        return None
    days = datetime.fromtimestamp(now).weekday() + 1  # --days N beginnt N-1 Tage vor heute
    try:
        proc = subprocess.run(
            [executable, "stats", "--days", str(days), "--json", "--cost", "--models"],
            capture_output=True, text=True, timeout=FETCH_TIMEOUT, cwd=HOME, env=env,
        )
    except subprocess.TimeoutExpired:
        raise NetworkError("opencode stats antwortet nicht (Zeitüberschreitung).") from None
    except OSError as exc:
        raise RuntimeError(f"opencode stats ließ sich nicht starten: {type(exc).__name__}") from None
    if proc.returncode != 0:
        raise RuntimeError(f"opencode stats fehlgeschlagen (Exit {proc.returncode}).")
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        raise RuntimeError("opencode stats lieferte keine gültige Antwort.") from None
    if not isinstance(data, dict):
        raise RuntimeError("opencode stats lieferte keine gültige Antwort.")
    return data


def parse_opencode_usage(data, provider_map: dict[str, str] | None = None):
    """Kosten und Tokens aus `opencode stats --json --cost --models`.

    Liefert `(kosten, tokens, cache_tokens, ohne_preis)`: Kosten je Anbieter
    (inklusive OpenCode Zen), Tokens ohne Cache (Input + Output + Reasoning)
    und Cache-Tokens (Lesen + Schreiben) je Anbieter. Unbekannte Provider-IDs
    werden nicht zugeordnet.
    """
    costs = {name: 0.0 for name in SPEND_PROVIDERS}
    tokens = {name: 0 for name in TOKEN_PROVIDERS}
    cache_tokens = {name: 0 for name in TOKEN_PROVIDERS}
    unpriced: list[str] = []
    if not isinstance(data, dict):
        raise ValueError("opencode stats lieferte keine gültige Antwort.")
    models = data.get("models")
    if not isinstance(models, list):
        raise ValueError("opencode stats lieferte keine Modelldaten.")
    mapping = load_opencode_provider_map() if provider_map is None else provider_map
    for entry in models:
        if not isinstance(entry, dict):
            continue
        model = entry.get("model") if isinstance(entry.get("model"), dict) else {}
        provider_id = model.get("providerID")
        if not isinstance(provider_id, str):
            continue
        provider = mapping.get(provider_id)
        usage = entry.get("tokens")
        if provider in tokens and isinstance(usage, dict):
            cache = usage.get("cache") if isinstance(usage.get("cache"), dict) else {}
            tokens[provider] += (
                _token_count(usage.get("input"))
                + _token_count(usage.get("output"))
                + _token_count(usage.get("reasoning"))
            )
            cache_tokens[provider] += (
                _token_count(cache.get("read")) + _token_count(cache.get("write"))
            )
        if provider is None:
            continue
        cost = entry.get("cost")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0:
            costs[provider] += float(cost)
        else:
            unpriced.append(f"{provider} · {provider_id}/{model.get('id') or '?'}")
    return costs, tokens, cache_tokens, unpriced


# --- Claude-Projekte (claude-dsh) -------------------------------------------


def _token_count(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


def _add_tokens(target: dict, key: tuple[str, str], usage):
    entry = target.setdefault(key, [0, 0, 0, 0])
    for index in range(4):
        entry[index] += usage[index]


def _merge_tokens(target: dict, source: dict):
    for key, usage in source.items():
        _add_tokens(target, key, usage)


def _claude_provider(model: str) -> str | None:
    name = model.strip().lower()
    if not name or name.startswith("claude") or name == "<synthetic>":
        return None
    if "/" in name:
        return OPENROUTER
    if "deepseek" in name:
        return DEEPSEEK
    return None


_CLAUDE_MODEL_RE = re.compile(rb'"model"\s*:\s*"([^"\\]*)"')


def _has_spend_model(data: bytes) -> bool:
    """Schneller Vorcheck: kommt in der Datei ein nicht-Claude-Modell vor?"""
    for match in _CLAUDE_MODEL_RE.finditer(data):
        model = match.group(1).strip().lower()
        if model and not model.startswith(b"claude") and model != b"<synthetic>":
            return True
    return False


def _parse_claude_tokens(data: bytes, week_start: float, week_end: float) -> dict:
    if not _has_spend_model(data):
        return {}
    records = {}
    for line in data.splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("type") != "assistant":
            continue
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        model = message.get("model")
        usage = message.get("usage")
        if not isinstance(model, str) or not isinstance(usage, dict):
            continue
        provider = _claude_provider(model)
        if provider is None:
            continue
        timestamp = parse_reset(entry.get("timestamp"))
        if timestamp is None:
            continue
        key = message.get("id") or entry.get("uuid")
        if not isinstance(key, str) or not key:
            key = f"{timestamp.timestamp()}:{model}"
        if key in records:
            continue  # pro Antwort schreibt Claude Code mehrere Blöcke mit derselben usage
        tokens = (
            _token_count(usage.get("input_tokens")),
            _token_count(usage.get("output_tokens")),
            _token_count(usage.get("cache_read_input_tokens")),
            _token_count(usage.get("cache_creation_input_tokens")),
        )
        records[key] = (timestamp.timestamp(), provider, model.strip(), tokens)
    result = {}
    for timestamp, provider, model, tokens in records.values():
        if week_start <= timestamp < week_end:
            _add_tokens(result, (provider, model), tokens)
    return result


def scan_claude_tokens(projects: Path, week_start: float, week_end: float,
                       cache: dict | None = None) -> dict:
    result = {}
    projects = Path(projects)
    if not projects.is_dir():
        return result
    try:
        paths = sorted(projects.rglob("*.jsonl"))
    except OSError:
        return result
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            continue
        if stat.st_mtime < week_start:
            continue
        cache_key = ("claude", str(path))
        cached = cache.get(cache_key) if cache is not None else None
        if (cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size
                and cached[2] == week_start):
            _merge_tokens(result, cached[3])
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        per_file = _parse_claude_tokens(data, week_start, week_end)
        if cache is not None:
            cache[cache_key] = (stat.st_mtime_ns, stat.st_size, week_start, per_file)
        _merge_tokens(result, per_file)
    return result


# --- dsh --------------------------------------------------------------------


def _dsh_provider(provider: str, model: str = "") -> str | None:
    name = provider.strip().lower()
    if "openrouter" in name or "favorit" in name:
        return OPENROUTER
    if "deepseek" in name:
        return DEEPSEEK
    if "/" in model:  # eigene OpenRouter-Provider (z. B. favoriten) nutzen Vendor/Modell-IDs
        return OPENROUTER
    return None


_DSH_LOG_RE = re.compile(r"^session(?:\.v([1-9][0-9]*))?\.jsonl(\.zstd)?$")


def _select_dsh_logs(sessions: Path) -> list[Path]:
    """Je Sitzungsordner nur die neueste Formatgeneration lesen.

    dsh bewahrt ältere `session.jsonl(.zstd)`-Dateien neben migrierten
    `session.vN.jsonl(.zstd)` auf; beide enthalten denselben Verlauf, daher
    würde ein gemeinsames Einlesen die Kosten doppelt zählen.
    """
    try:
        candidates = sorted(
            set(sessions.rglob("*.jsonl.zstd")) | set(sessions.rglob("*.jsonl"))
        )
    except OSError:
        return []
    groups: dict[Path, list[Path]] = {}
    for path in candidates:
        groups.setdefault(path.parent, []).append(path)
    selected = []
    for files in groups.values():
        ranked = []
        for path in files:
            match = _DSH_LOG_RE.match(path.name)
            if match is None:
                continue
            version = int(match.group(1)) if match.group(1) else 0
            # Bei gleicher Generation (z. B. manuell entpackt) zstd bevorzugen
            ranked.append((version, 1 if match.group(2) else 0, path))
        if ranked:
            latest_version = max(version for version, _compressed, _path in ranked)
            latest = [item for item in ranked if item[0] == latest_version]
            latest.sort(key=lambda item: (item[1], item[2].name), reverse=True)
            selected.append(latest[0][2])
        else:
            selected.extend(files)  # ungewöhnliche Dateinamen (z. B. Test-Fixtures)
    return sorted(selected)


def parse_dsh_tokens(data: bytes, week_start: float, week_end: float) -> dict:
    result = {}
    lines = data.splitlines()
    cut = -1
    for index, line in enumerate(lines):
        if b"session/end-seed" not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        event_data = event.get("data") if isinstance(event, dict) else None
        if (isinstance(event, dict) and event.get("type") == "session/end-seed"
                and isinstance(event_data, dict) and event_data.get("inherited") is True):
            cut = index  # letzter Marker begrenzt den geerbten Fork-Prefix
    for line in lines[cut + 1:]:
        if b"assistant/message" not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "assistant/message":
            continue
        time_value = event.get("time")
        if isinstance(time_value, bool) or not isinstance(time_value, (int, float)):
            continue
        timestamp = _epoch_seconds(time_value)
        if not (week_start <= timestamp < week_end):
            continue
        event_data = event.get("data")
        if not isinstance(event_data, dict):
            continue
        message = event_data.get("message")
        source = message.get("source") if isinstance(message, dict) else None
        usage = event_data.get("usage")
        if not isinstance(source, dict) or not isinstance(usage, dict):
            continue
        raw_provider = source.get("provider")
        model = source.get("model")
        if not isinstance(raw_provider, str) or not isinstance(model, str) or not model:
            continue
        provider = _dsh_provider(raw_provider, model)
        if provider is None:
            continue
        tokens = (
            _token_count(usage.get("inputTokens")),
            _token_count(usage.get("outputTokens")),
            _token_count(usage.get("cacheReadTokens")),
            _token_count(usage.get("cacheWriteTokens")),
        )
        _add_tokens(result, (provider, model.strip()), tokens)
    return result


def _read_zstd(path: Path, timeout: float = 10.0) -> bytes:
    executable = shutil.which("zstd")
    if executable is None:
        raise RuntimeError("zstd nicht gefunden")
    try:
        proc = subprocess.run(
            [executable, "-dc", str(path)], capture_output=True, timeout=timeout
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"zstd: {type(exc).__name__}") from None
    if proc.returncode != 0:
        raise RuntimeError(f"zstd: Exit {proc.returncode}")
    return proc.stdout


def scan_dsh_tokens(sessions: Path, week_start: float, week_end: float,
                    cache: dict | None = None, errors: list[str] | None = None) -> dict:
    result = {}
    sessions = Path(sessions)
    if not sessions.is_dir():
        return result
    try:
        paths = _select_dsh_logs(sessions)
    except OSError:
        return result
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            continue
        if stat.st_mtime < week_start:
            continue
        cache_key = ("dsh", str(path))
        cached = cache.get(cache_key) if cache is not None else None
        if (cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size
                and cached[2] == week_start):
            _merge_tokens(result, cached[3])
            continue
        try:
            data = _read_zstd(path) if path.name.endswith(".jsonl.zstd") else path.read_bytes()
        except Exception as exc:  # noqa: BLE001 - andere Sitzungsdateien weiter auswerten
            if errors is not None:
                errors.append(_short_text(exc))
            continue
        per_file = parse_dsh_tokens(data, week_start, week_end)
        if cache is not None:
            cache[cache_key] = (stat.st_mtime_ns, stat.st_size, week_start, per_file)
        _merge_tokens(result, per_file)
    return result


# --- Wochenausgaben zusammenführen -----------------------------------------


def _price_tokens(source: str, tokens: dict, prices: dict,
                  by_source: dict, unpriced: set[str],
                  token_target: dict[str, int] | None = None,
                  cache_target: dict[str, int] | None = None):
    target = by_source.setdefault(source, {name: 0.0 for name in SPEND_PROVIDERS})
    for (provider, model), usage in tokens.items():
        if token_target is not None:
            token_target[provider] = token_target.get(provider, 0) + usage[0] + usage[1]
        if cache_target is not None:
            cache_target[provider] = cache_target.get(provider, 0) + usage[2] + usage[3]
        price = _lookup_price(prices, provider, model)
        if price is None:
            unpriced.add(f"{provider} · {model}")
            continue
        target[provider] = target.get(provider, 0.0) + usage_cost_usd(usage, price)


def fetch_weekly_spend(
    now=None,
    *,
    cache_path: Path | None = None,
    opencode_config: Path | None = None,
    price_path: Path | None = None,
    claude_projects: Path | None = None,
    dsh_sessions: Path | None = None,
    file_cache: dict | None = None,
    env: dict | None = None,
    fetcher=None,
    opencode_stats: dict | None = None,
) -> WeeklySpend:
    """Ausgaben der laufenden Woche aus lokalen Protokollen schätzen.

    Quellen: `opencode stats` (Kosten bereits in USD), Claude-Projekte
    (claude-dsh, dedupliziert nach Antwort-ID) und dsh-Sitzungen. Die Summe
    wird nach Anbieter gebündelt; Teilfehler einer Quelle stehen in `errors`.
    """
    now_ts = (time.time() if now is None
              else now.timestamp() if isinstance(now, datetime)
              else float(now))
    start_dt, end_dt = week_bounds(now_ts)
    week_start, week_end = start_dt.timestamp(), end_dt.timestamp()
    cache_path = SPEND_CACHE_FILE if cache_path is None else Path(cache_path)
    opencode_config = OPENCODE_CONFIG if opencode_config is None else Path(opencode_config)
    price_path = PRICE_CACHE if price_path is None else Path(price_path)
    claude_projects = CLAUDE_PROJECTS if claude_projects is None else Path(claude_projects)
    dsh_sessions = DSH_SESSIONS if dsh_sessions is None else Path(dsh_sessions)
    if file_cache is None:
        file_cache = {}

    by_source = {
        source: {name: 0.0 for name in SPEND_PROVIDERS} for source in SPEND_SOURCES
    }
    tokens = {name: 0 for name in TOKEN_PROVIDERS}
    cache_tokens = {name: 0 for name in TOKEN_PROVIDERS}
    errors: dict[str, str] = {}
    unpriced: set[str] = set()

    try:
        stats = opencode_stats
        if stats is None:
            stats = _run_opencode_stats(now_ts, env=env)
        if stats is not None:
            provider_map = load_opencode_provider_map(opencode_config)
            costs, source_tokens, source_cache, missing = parse_opencode_usage(
                stats, provider_map
            )
            by_source["OpenCode"] = costs
            for name in TOKEN_PROVIDERS:
                tokens[name] += source_tokens.get(name, 0)
                cache_tokens[name] += source_cache.get(name, 0)
            unpriced.update(missing)
    except Exception as exc:  # noqa: BLE001 - übrige Quellen weiter auswerten
        errors["OpenCode"] = _short_text(exc)

    prices = load_price_catalog(price_path)

    try:
        per_model = scan_claude_tokens(claude_projects, week_start, week_end, file_cache)
        _price_tokens("claude-dsh", per_model, prices, by_source, unpriced,
                      tokens, cache_tokens)
    except Exception as exc:  # noqa: BLE001
        errors["claude-dsh"] = _short_text(exc)

    dsh_errors: list[str] = []
    try:
        per_model = scan_dsh_tokens(
            dsh_sessions, week_start, week_end, file_cache, dsh_errors
        )
        _price_tokens("dsh", per_model, prices, by_source, unpriced,
                      tokens, cache_tokens)
        if dsh_errors:
            errors["dsh"] = _short_text("; ".join(dict.fromkeys(dsh_errors)))
    except Exception as exc:  # noqa: BLE001
        errors["dsh"] = _short_text(exc)

    usd = {
        provider: sum(by_source[source].get(provider, 0.0) for source in SPEND_SOURCES)
        for provider in SPEND_PROVIDERS
    }
    cached = _load_json(cache_path)
    previous_fx = cached.get("fx") if cached and isinstance(cached.get("fx"), dict) else None
    fx = _resolve_fx(now_ts, previous_fx, fetcher)
    return WeeklySpend(
        week_start=week_start,
        updated_at=now_ts,
        usd=usd,
        by_source=by_source,
        tokens=tokens,
        cache_tokens=cache_tokens,
        usd_per_eur=fx["usd_per_eur"],
        fx_date=fx["date"],
        fx_fetched_at=fx["fetched_at"],
        fx_attempt_at=fx["attempt_at"],
        fx_stale=fx["stale"],
        fx_error=fx["error"],
        errors=errors,
        unpriced=sorted(unpriced),
    )


def save_spend(spend: WeeklySpend, path: Path | None = None):
    path = SPEND_CACHE_FILE if path is None else Path(path)
    payload = {
        "week_start": spend.week_start,
        "updated_at": spend.updated_at,
        "usd": {name: spend.usd.get(name, 0.0) for name in SPEND_PROVIDERS},
        "by_source": {
            source: {name: values.get(name, 0.0) for name in SPEND_PROVIDERS}
            for source, values in spend.by_source.items()
        },
        "tokens": {name: int(spend.tokens.get(name, 0)) for name in TOKEN_PROVIDERS},
        "cache_tokens": {
            name: int(spend.cache_tokens.get(name, 0)) for name in TOKEN_PROVIDERS
        },
        "fx": {
            "date": spend.fx_date,
            "usd_per_eur": spend.usd_per_eur,
            "fetched_at": spend.fx_fetched_at,
            "attempt_at": spend.fx_attempt_at,
            "stale": spend.fx_stale,
            "error": spend.fx_error,
        },
        "errors": dict(spend.errors),
        "unpriced": list(spend.unpriced),
    }
    _write_json(path, payload)


def restore_spend(path: Path | None = None, now=None) -> WeeklySpend | None:
    """Gespeicherte Ausgaben nur übernehmen, wenn sie zur laufenden Woche passen."""
    path = SPEND_CACHE_FILE if path is None else Path(path)
    payload = _load_json(path)
    if payload is None:
        return None
    try:
        week_start = float(payload["week_start"])
        updated_at = float(payload.get("updated_at") or 0.0)
    except (KeyError, TypeError, ValueError):
        return None
    if abs(week_start - week_start_timestamp(now)) > 1.0:
        return None

    def number(value, default=0.0):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return default
        try:
            result = float(value)
        except OverflowError:
            return default
        return result if math.isfinite(result) else default

    raw_usd = payload.get("usd") if isinstance(payload.get("usd"), dict) else {}
    usd = {name: max(0.0, number(raw_usd.get(name, 0.0))) for name in SPEND_PROVIDERS}
    by_source = {}
    raw_by_source = payload.get("by_source")
    if isinstance(raw_by_source, dict):
        for source, values in raw_by_source.items():
            if not isinstance(values, dict):
                continue
            by_source[str(source)] = {
                name: max(0.0, number(values.get(name, 0.0))) for name in SPEND_PROVIDERS
            }
    raw_tokens = payload.get("tokens") if isinstance(payload.get("tokens"), dict) else {}
    raw_cache = (
        payload.get("cache_tokens") if isinstance(payload.get("cache_tokens"), dict) else {}
    )
    tokens = {
        name: max(0, int(number(raw_tokens.get(name, 0)))) for name in TOKEN_PROVIDERS
    }
    cache_tokens = {
        name: max(0, int(number(raw_cache.get(name, 0)))) for name in TOKEN_PROVIDERS
    }
    fx = payload.get("fx") if isinstance(payload.get("fx"), dict) else {}
    rate = number(fx.get("usd_per_eur"), 0.0)
    fetched_at = fx.get("fetched_at")
    attempt_at = fx.get("attempt_at")
    errors = payload.get("errors") if isinstance(payload.get("errors"), dict) else {}
    unpriced = payload.get("unpriced") if isinstance(payload.get("unpriced"), list) else []
    return WeeklySpend(
        week_start=week_start,
        updated_at=updated_at,
        usd=usd,
        by_source=by_source,
        tokens=tokens,
        cache_tokens=cache_tokens,
        usd_per_eur=rate if rate > 0 else None,
        fx_date=fx.get("date") if isinstance(fx.get("date"), str) else None,
        fx_fetched_at=(float(fetched_at)
                       if isinstance(fetched_at, (int, float)) and not isinstance(fetched_at, bool)
                       else None),
        fx_attempt_at=(float(attempt_at)
                       if isinstance(attempt_at, (int, float)) and not isinstance(attempt_at, bool)
                       else None),
        fx_stale=bool(fx.get("stale")),
        fx_error=fx.get("error") if isinstance(fx.get("error"), str) else None,
        errors={str(key): str(value) for key, value in errors.items()},
        unpriced=[str(item) for item in unpriced],
    )


def demo_spend(now=None) -> WeeklySpend:
    now_ts = (time.time() if now is None
              else now.timestamp() if isinstance(now, datetime)
              else float(now))
    week_start = week_bounds(now_ts)[0].timestamp()
    return WeeklySpend(
        week_start=week_start,
        updated_at=now_ts,
        usd={DEEPSEEK: 1.20, OPENROUTER: 0.14, OPENCODE: 0.0},
        by_source={
            "OpenCode": {DEEPSEEK: 0.95, OPENROUTER: 0.11, OPENCODE: 0.0},
            "claude-dsh": {DEEPSEEK: 0.25, OPENROUTER: 0.0, OPENCODE: 0.0},
            "dsh": {DEEPSEEK: 0.0, OPENROUTER: 0.03, OPENCODE: 0.0},
        },
        tokens={DEEPSEEK: 3_400_000, OPENROUTER: 700_000, OPENCODE: 35_800_000},
        cache_tokens={DEEPSEEK: 270_000_000, OPENROUTER: 5_000_000,
                      OPENCODE: 33_000_000},
        usd_per_eur=1.07,
        fx_date=datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d"),
        fx_fetched_at=now_ts,
        fx_attempt_at=now_ts,
    )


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
    _write_json(path, payload)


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

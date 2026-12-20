#!/usr/bin/env python3
"""Abo-Limits-Tray für Cinnamon/GTK (Claude und Codex).

Das Tray-Symbol zeigt das Abo, das gerade benutzt wird; ein Linksklick öffnet
ein kleines Fenster mit den Limits aller Abos und den geschätzten Ausgaben der
laufenden Woche. Datenquellen und Auswahl liegen in providers.py.
"""

from __future__ import annotations

import argparse
import math
import os
import sys
import threading
import time
from datetime import datetime, timezone
from functools import lru_cache

import dbus
import dbus.mainloop.glib
import dbus.service
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import GLib, Gtk, Gdk

try:
    gi.require_version("GdkX11", "3.0")
    from gi.repository import GdkX11
except (ImportError, ValueError):  # z. B. unter Wayland
    GdkX11 = None
from PIL import Image, ImageDraw, ImageFont

import providers
from providers import Account, AuthError, Limit, WeeklySpend

APP_ID = "claude-limits-tray"
APP_TITLE = "Abo-Limits"
SNI_IFACE = "org.kde.StatusNotifierItem"
SNI_SERVICE = f"{SNI_IFACE}-{os.getpid()}-1"
SNI_PATH = "/StatusNotifierItem"
WATCHER_NAME = "org.kde.StatusNotifierWatcher"
WATCHER_PATH = "/StatusNotifierWatcher"
MENU_IFACE = "com.canonical.dbusmenu"
MENU_PATH = "/MenuBar"
CONTROL_NAME = "org.bene.ClaudeLimitsTray"

BG_REFRESH_SECONDS = 300    # Hintergrund-Aktualisierung je Abo
UI_REFRESH_SECONDS = 60     # Aktualisierung bei offenem Fenster
ACTIVITY_SCAN_SECONDS = 10  # wie oft geprüft wird, welches Abo gerade benutzt wird
SPEND_REFRESH_SECONDS = 300 # Wochenausgaben: OpenCode-Abfrage und Protokolle scannen
SPEND_RETRY_SECONDS = 60    # nach einem unerwarteten Gesamtfehler
SPEND_MAX_EUR = 3.50        # Füllgrenze des gemeinsamen Wochenausgaben-Balkens

FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/ubuntu/Ubuntu-B.ttf",
]

# Farbstufen: Ring im Tray und Balken im Fenster nutzen dieselben Werte
LEVEL_RGB = {
    "ok": (86, 182, 110),
    "hot": (240, 133, 45),   # ab 70 %
    "crit": (229, 72, 77),   # ab 90 %
}

# Anbieterfarben für die Wochenausgaben: kühles DeepSeek-Blau, gedämpftes Grün
# und ein neutrales Grau für OpenCode Zen, damit Blau/Grün nicht konkurrieren
SPEND_RGB = {
    providers.DEEPSEEK: (79, 120, 236),   # DeepSeek-Blau
    providers.OPENROUTER: (67, 180, 138), # eher grünlich, ähnliche Sättigung
    providers.OPENCODE: (146, 148, 158),  # neutral für OpenCode Zen
}
PROVIDER_DISPLAY = {
    providers.DEEPSEEK: "DeepSeek",
    providers.OPENROUTER: "OpenRouter",
    providers.OPENCODE: "OpenCode Zen",
}


# ------------------------------------------------------------------- Darstellung


def _level(percent: float) -> str:
    if percent >= 90:
        return "crit"
    if percent >= 70:
        return "hot"
    return "ok"


def _duration(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} Min"
    if s < 86400:
        return f"{s // 3600} Std"
    return f"{s // 86400} T"


def _countdown(dt: datetime | None) -> str:
    if not dt:
        return "unbekannt"
    secs = int((dt - datetime.now(timezone.utc)).total_seconds())
    if secs <= 0:
        return "jetzt"
    days, rest = divmod(secs, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days} T {hours} Std"
    if hours:
        return f"{hours} Std {minutes} Min"
    return f"{minutes} Min"


def _local_time(dt: datetime | None) -> str:
    if not dt:
        return ""
    return dt.astimezone().strftime("%d.%m. %H:%M")


def _reset_text(limit: Limit) -> str:
    if not limit.resets_at:
        return "Reset-Zeitpunkt unbekannt"
    return f"Wird zurückgesetzt in {_countdown(limit.resets_at)}"


def _font(px: int):
    for path in FONT_PATHS:
        try:
            return ImageFont.truetype(path, px)
        except OSError:
            continue
    return ImageFont.load_default(px)


def render_icon(
    percent: float | None, size: int = 32, stale: bool = False, letter: str = "",
    level_percent: float | None = None,
) -> Image.Image:
    """Ringdiagramm: gefüllter Teil = `percent`, Buchstabe = Abo.

    Die Farbe folgt `level_percent` (Standard: `percent`), damit z. B. ein
    fast ausgeschöpftes Wochenlimit den Ring des 5-Stunden-Limits einfärbt.
    Ohne Daten erscheint ein gepunkteter Ring, bei veralteten Werten (Fehler)
    ein blasser Ring - beides soll nicht wie ein gültiger Wert aussehen.
    """
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = max(1, size // 16)
    width = max(2, size // 7)
    box = (pad, pad, size - pad - 1, size - pad - 1)
    if percent is None:
        for start in range(-90, 270, 30):
            draw.arc(box, start, start + 14, fill=(150, 150, 150, 220), width=width)
        return img
    alpha = 120 if stale else 255
    color = LEVEL_RGB[_level(percent if level_percent is None else max(percent, level_percent))]
    draw.arc(box, 0, 360, fill=(130, 130, 130, 110), width=width)
    sweep = min(percent, 100.0) / 100.0 * 360.0
    if sweep > 0.5:
        draw.arc(box, -90, -90 + sweep, fill=color + (alpha,), width=width)
    if letter:
        inner = size - 2 * (pad + width)
        draw.text(
            (size / 2, size / 2), letter, font=_font(max(7, int(inner * 0.95))),
            fill=color + (alpha,), anchor="mm",
        )
    return img


@lru_cache(maxsize=8)
def icon_pixmaps(
    percent: float | None, stale: bool = False, letter: str = "", level_percent: float | None = None
):
    """ARGB32-Pixmaps im SNI-Format (a(iiay)); zwischengespeichert, weil das
    Panel die Properties oft abfragt, sich das Symbol aber selten ändert."""
    out = []
    for size in (22, 32, 48, 64):
        r, g, b, a = render_icon(percent, size, stale, letter, level_percent).split()
        argb = Image.merge("RGBA", (a, r, g, b)).tobytes()  # A,R,G,B
        out.append(dbus.Struct((size, size, dbus.ByteArray(argb)), signature="iiay"))
    return dbus.Array(out, signature="(iiay)")


def account_summary(account: Account) -> str:
    """Tooltip-Zeile: "Codex B · Plus: 5 h 72 % (↻ 2 Std 16 Min) · Woche 40 % (↻ 3 T 4 Std)"."""
    if not account.limits:
        return f"{account.title}: {account.error[:80] if account.error else 'lädt …'}"
    values = " · ".join(
        f"{providers.short_label(l.label)} {l.percent:.0f} %"
        + (f" (↻ {_countdown(l.resets_at)})" if l.resets_at else "")
        for l in account.limits
    )
    return f"{account.title}: {values}{' (veraltet)' if account.error else ''}"


def _german_number(value: float) -> str:
    return f"{value:,.2f}".replace(",", "\0").replace(".", ",").replace("\0", ".")


def _money_eur(value: float) -> str:
    if 0 < value < 0.005:
        return "< 0,01 €"
    return f"{_german_number(value)} €"


def _money_usd(value: float) -> str:
    if 0 < value < 0.005:
        return "< 0,01 $"
    return f"{_german_number(value)} $"


def spend_amount_text(spend: WeeklySpend, provider: str | None = None) -> str:
    if provider is None:
        eur, usd = spend.total_eur(), spend.total_usd()
    else:
        eur, usd = spend.eur(provider), spend.usd.get(provider, 0.0)
    return _money_eur(eur) if eur is not None else _money_usd(usd)


def _short_count(value: float) -> str:
    return f"{value:.1f}".replace(".", ",").removesuffix(",0")


def token_text(value: int) -> str:
    """Token-Menge kompakt: 359k, 3,4 Mio, 1,3 Mrd."""
    value = max(0, int(value))
    if value >= 999_950_000:
        return f"{_short_count(value / 1_000_000_000)} Mrd"
    if value >= 999_950:
        return f"{_short_count(value / 1_000_000)} Mio"
    if value >= 100_000:
        return f"{value // 1_000}k"
    if value >= 1_000:
        return f"{_short_count(value / 1_000)}k"
    return str(value)


def spend_bar_tooltip(spend: WeeklySpend | None) -> str:
    maximum = f"Maximum: {_money_eur(SPEND_MAX_EUR)}"
    if spend is None:
        return maximum
    breakdown = " · ".join(
        f"{PROVIDER_DISPLAY[name]} {spend_amount_text(spend, name)}"
        for name in providers.SPEND_PROVIDERS
    )
    return f"{breakdown}\n{maximum}"


def spend_token_tooltip(spend: WeeklySpend) -> str:
    tokens = " · ".join(
        f"{PROVIDER_DISPLAY[name]} {token_text(spend.token_total(name))}"
        for name in providers.TOKEN_PROVIDERS
    )
    cache = " · ".join(
        f"{PROVIDER_DISPLAY[name]} {token_text(spend.cache_token_total(name))}"
        for name in providers.TOKEN_PROVIDERS
    )
    return f"ohne Cache: {tokens}\nCache: {cache}"


def spend_token_summary(spend: WeeklySpend | None) -> str:
    if spend is None:
        return "Tokens: lädt …"
    return f"Tokens: {token_text(spend.token_total())}"


def spend_summary(spend: WeeklySpend | None, extra_error: str | None = None) -> str:
    if spend is None:
        if extra_error:
            return f"Wochenausgabe: Fehler: {extra_error}"
        return "Wochenausgabe: lädt …"
    flags = []
    if spend.errors or spend.unpriced or extra_error:
        flags.append("unvollständig")
    if spend.fx_stale:
        flags.append("Kurs veraltet")
    if not spend.usd_per_eur:
        flags.append("ECB-Kurs fehlt")
    suffix = f" ({', '.join(flags)})" if flags else ""
    return f"Wochenausgabe: {spend_amount_text(spend)}{suffix}"


def spend_bar_fractions(spend: WeeklySpend | None) -> dict[str, float]:
    """Füllbreiten (0..1) für den gemeinsamen Balken bis SPEND_MAX_EUR.

    Die Summe der Anbieteranteile entspricht der Gesamtausgabe geteilt durch
    das Maximum (bei Überschreitung auf 1 begrenzt).
    """
    fractions = {provider: 0.0 for provider in providers.SPEND_PROVIDERS}
    if spend is None:
        return fractions
    if spend.usd_per_eur:
        amounts = {
            provider: spend.usd.get(provider, 0.0) / spend.usd_per_eur
            for provider in providers.SPEND_PROVIDERS
        }
    else:
        amounts = {
            provider: spend.usd.get(provider, 0.0)
            for provider in providers.SPEND_PROVIDERS
        }
    total = sum(max(0.0, value) for value in amounts.values())
    if total <= 0:
        return fractions
    visible = min(total / SPEND_MAX_EUR, 1.0)
    for provider in providers.SPEND_PROVIDERS:
        fractions[provider] = visible * max(amounts[provider], 0.0) / total
    return fractions


def token_bar_fractions(spend: WeeklySpend | None) -> dict[str, float]:
    """Anteile (0..1) der Tokens je Anbieter; Summe 1 bei vorhandenen Tokens."""
    fractions = {provider: 0.0 for provider in providers.TOKEN_PROVIDERS}
    if spend is None:
        return fractions
    counts = {
        provider: max(0, spend.token_total(provider))
        for provider in providers.TOKEN_PROVIDERS
    }
    total = sum(counts.values())
    if total <= 0:
        return fractions
    for provider, count in counts.items():
        fractions[provider] = count / total
    return fractions


def overall_status_text(accounts: list[Account], now: float) -> str:
    """Eine gemeinsame Aktualisierungsanzeige für alle Abos."""
    if any(account.refreshing for account in accounts):
        return "Aktualisiere …"
    parts = []
    updates = [account.last_update for account in accounts if account.last_update]
    if updates:
        label = "Werte von" if all(account.error for account in accounts) else "Aktualisiert"
        parts.append(f"{label} vor {_duration(now - max(updates))}")
    retries = [account.retry_after for account in accounts
               if account.error and account.retry_after > now]
    if retries:
        parts.append(f"Nächster Versuch in {_duration(min(retries) - now)}")
    return " · ".join(parts)


def footer_text(accounts: list[Account], now: float) -> str:
    status = overall_status_text(accounts, now)
    auto = f"Automatisch alle {UI_REFRESH_SECONDS} s"
    return f"{status} · {auto}" if status else auto


# ------------------------------------------------------------------ Tray (SNI)


class StatusNotifierItem(dbus.service.Object):
    def __init__(self, bus, app: "LimitsApp"):
        super().__init__(bus, SNI_PATH)
        self.app = app

    # --- Methoden -------------------------------------------------------
    @dbus.service.method(SNI_IFACE, in_signature="ii", out_signature="")
    def Activate(self, x, y):
        self.app.open_window()

    @dbus.service.method(SNI_IFACE, in_signature="ii", out_signature="")
    def SecondaryActivate(self, x, y):
        self.app.force_refresh()

    @dbus.service.method(SNI_IFACE, in_signature="ii", out_signature="")
    def ContextMenu(self, x, y):
        pass  # Host öffnet das Menü selbst über die Property "Menu"

    @dbus.service.method(SNI_IFACE, in_signature="is", out_signature="")
    def Scroll(self, delta, orientation):
        pass

    # --- Properties -----------------------------------------------------
    def _props(self) -> dict:
        shown = self.app.shown
        pixmaps = icon_pixmaps(
            shown.display_percent() if shown else None,
            stale=bool(shown and shown.is_stale()),
            letter=shown.short if shown else "",
            level_percent=shown.max_percent() if shown else None,
        )
        title, text = self.app.tooltip_lines()
        tooltip = dbus.Struct(
            ("", pixmaps, dbus.String(title), dbus.String(text)), signature="sa(iiay)ss"
        )
        return {
            "Category": dbus.String("ApplicationStatus"),
            "Id": dbus.String(APP_ID),
            "Title": dbus.String(APP_TITLE),
            "Status": dbus.String("Active"),
            "WindowId": dbus.Int32(0),
            "IconName": dbus.String(""),
            "IconPixmap": pixmaps,
            "OverlayIconName": dbus.String(""),
            "OverlayIconPixmap": dbus.Array([], signature="(iiay)"),
            "AttentionIconName": dbus.String(""),
            "AttentionIconPixmap": dbus.Array([], signature="(iiay)"),
            "AttentionMovieName": dbus.String(""),
            "ToolTip": tooltip,
            "ItemIsMenu": dbus.Boolean(False),
            "Menu": dbus.ObjectPath(MENU_PATH),
        }

    @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="ss", out_signature="v")
    def Get(self, interface_name, property_name):
        props = self._props()
        if property_name not in props:
            raise dbus.exceptions.DBusException(
                f"Unknown property {property_name}", name="org.freedesktop.DBus.Error.InvalidArgs"
            )
        return props[property_name]

    @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface_name):
        return dbus.Dictionary(self._props(), signature="sv")

    @dbus.service.signal(dbus.PROPERTIES_IFACE, signature="sa{sv}as")
    def PropertiesChanged(self, interface_name, changed, invalidated):
        pass

    @dbus.service.signal(SNI_IFACE, signature="")
    def NewIcon(self):
        pass

    @dbus.service.signal(SNI_IFACE, signature="")
    def NewToolTip(self):
        pass

    def refresh_icon(self):
        props = self._props()
        self.NewIcon()
        self.NewToolTip()
        self.PropertiesChanged(
            SNI_IFACE,
            dbus.Dictionary(
                {"IconPixmap": props["IconPixmap"], "ToolTip": props["ToolTip"]}, signature="sv"
            ),
            dbus.Array([], signature="s"),
        )


# ------------------------------------------------------------------- dbusmenu

MENU_ITEMS = {
    0: {"children-display": "submenu"},
    1: {"label": "Fenster öffnen"},
    2: {"label": "Aktualisieren"},
    3: {"type": "separator"},
    4: {"label": "Beenden"},
}
MENU_CHILDREN = {0: [1, 2, 3, 4]}
MENU_ACTIONS = {1: "open", 2: "refresh", 4: "quit"}


def menu_item_props(item_id: int, names=()) -> dbus.Dictionary:
    """Properties eines Menüeintrags; `names` filtert (leer = alle)."""
    props = {"enabled": dbus.Boolean(True), "visible": dbus.Boolean(True)}
    props.update({k: dbus.String(v) for k, v in MENU_ITEMS[item_id].items()})
    if names:
        props = {k: v for k, v in props.items() if k in names}
    return dbus.Dictionary(props, signature="sv")


def _invalid_args(message):
    return dbus.exceptions.DBusException(message, name="org.freedesktop.DBus.Error.InvalidArgs")


class Menu(dbus.service.Object):
    PROPS = {
        "Version": dbus.UInt32(3),
        "TextDirection": dbus.String("ltr"),
        "Status": dbus.String("normal"),
        "IconThemePath": dbus.Array([], signature="s"),
    }

    def __init__(self, bus, app: "LimitsApp"):
        super().__init__(bus, MENU_PATH)
        self.app = app
        self.revision = 1

    def _layout(self, item_id, depth, names):
        children = []
        if depth != 0:  # -1 = beliebig tief
            children = [
                self._layout(child, depth - 1, names) for child in MENU_CHILDREN.get(item_id, [])
            ]
        return dbus.Struct(
            (dbus.Int32(item_id), menu_item_props(item_id, names), dbus.Array(children, signature="v")),
            signature="ia{sv}av",
        )

    @dbus.service.method(MENU_IFACE, in_signature="iias", out_signature="u(ia{sv}av)")
    def GetLayout(self, parent_id, recursion_depth, property_names):
        parent_id = int(parent_id)
        if parent_id not in MENU_ITEMS:
            raise _invalid_args(f"Unknown item {parent_id}")
        return dbus.UInt32(self.revision), self._layout(
            parent_id, int(recursion_depth), list(property_names)
        )

    @dbus.service.method(MENU_IFACE, in_signature="aias", out_signature="a(ia{sv})")
    def GetGroupProperties(self, ids, property_names):
        wanted = [int(i) for i in ids] or list(MENU_ITEMS)
        return dbus.Array(
            [
                dbus.Struct((dbus.Int32(i), menu_item_props(i, list(property_names))), signature="ia{sv}")
                for i in wanted
                if i in MENU_ITEMS
            ],
            signature="(ia{sv})",
        )

    @dbus.service.method(MENU_IFACE, in_signature="is", out_signature="v")
    def GetProperty(self, item_id, name):
        props = menu_item_props(int(item_id)) if int(item_id) in MENU_ITEMS else {}
        if name not in props:
            raise _invalid_args(f"Unknown property {name}")
        return props[name]

    @dbus.service.method(MENU_IFACE, in_signature="isvu", out_signature="")
    def Event(self, item_id, event_id, data, timestamp):
        if event_id != "clicked":
            return
        action = MENU_ACTIONS.get(int(item_id))
        if action == "open":
            self.app.open_window()
        elif action == "refresh":
            self.app.force_refresh()
        elif action == "quit":
            self.app.quit()

    @dbus.service.method(MENU_IFACE, in_signature="a(isvu)", out_signature="ai")
    def EventGroup(self, events):
        unknown = []
        for item_id, event_id, data, timestamp in events:
            if int(item_id) in MENU_ITEMS:
                self.Event(item_id, event_id, data, timestamp)
            else:
                unknown.append(dbus.Int32(item_id))
        return dbus.Array(unknown, signature="i")

    @dbus.service.method(MENU_IFACE, in_signature="i", out_signature="b")
    def AboutToShow(self, item_id):
        return False

    @dbus.service.method(MENU_IFACE, in_signature="ai", out_signature="aiai")
    def AboutToShowGroup(self, ids):
        return dbus.Array([], signature="i"), dbus.Array([], signature="i")

    @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="ss", out_signature="v")
    def Get(self, interface_name, property_name):
        if property_name not in self.PROPS:
            raise _invalid_args(f"Unknown property {property_name}")
        return self.PROPS[property_name]

    @dbus.service.method(dbus.PROPERTIES_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface_name):
        return dbus.Dictionary(self.PROPS, signature="sv")

    @dbus.service.signal(MENU_IFACE, signature="ui")
    def LayoutUpdated(self, revision, parent):
        pass


# ----------------------------------------------------------------------- App

CSS = """
window.limits-card {
  background-color: @theme_bg_color;
  border-radius: 12px;
  border: 1px solid alpha(@theme_fg_color, 0.18);
}
.limits-title { font-weight: bold; font-size: 1.02em; }
.account-title { font-weight: bold; }
.account-badge { opacity: 0.65; font-size: 0.85em; }
.account-badge.shown { opacity: 1; }
.limit-name { font-weight: 600; }
.limit-value { font-weight: bold; font-size: 1.15em; }
.limit-reset { opacity: 0.65; font-size: 0.85em; }
.spend-legend { font-size: 0.85em; opacity: 0.85; }
.footer { opacity: 0.6; font-size: 0.8em; }
.hint { opacity: 0.75; font-size: 0.85em; }
progressbar trough { min-height: 8px; border-radius: 4px; }
progressbar progress { min-height: 8px; border-radius: 4px; }
""" + "".join(
    f"progressbar.{name} progress {{ background-color: #{r:02x}{g:02x}{b:02x}; }}\n"
    for name, (r, g, b) in LEVEL_RGB.items()
)


def _label(text="", css=None, xalign=0.0) -> Gtk.Label:
    label = Gtk.Label(label=text)
    label.set_xalign(xalign)
    if css:
        label.get_style_context().add_class(css)
    return label


class SegmentBar(Gtk.DrawingArea):
    """Segmentierter Balken für Anbieteranteile (Ausgaben oder Tokens)."""

    def __init__(self, fractions: dict[str, float] | None = None):
        super().__init__()
        self.fractions = dict(fractions or {})
        self.set_size_request(-1, 8)
        self.set_hexpand(True)
        self.connect("draw", self._on_draw)

    def _on_draw(self, widget, cr):
        alloc = widget.get_allocation()
        w, h = alloc.width, alloc.height
        if w <= 0 or h <= 0:
            return False
        radius = min(h / 2.0, 4.0)
        cr.new_sub_path()
        cr.arc(w - radius, radius, radius, -math.pi / 2, 0)
        cr.arc(w - radius, h - radius, radius, 0, math.pi / 2)
        cr.arc(radius, h - radius, radius, math.pi / 2, math.pi)
        cr.arc(radius, radius, radius, math.pi, 3 * math.pi / 2)
        cr.close_path()
        cr.save()
        cr.clip()
        ok, fg = widget.get_style_context().lookup_color("theme_fg_color")
        if not ok:
            fg = Gdk.RGBA()
            fg.parse("#888888")
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.14)
        cr.paint()
        x = 0.0
        for provider in providers.SPEND_PROVIDERS:
            fraction = self.fractions.get(provider, 0.0)
            if fraction <= 0:
                continue
            width = w * min(fraction, 1.0)
            r, g, b = SPEND_RGB[provider]
            cr.set_source_rgba(r / 255.0, g / 255.0, b / 255.0, 1.0)
            cr.rectangle(x, 0, width, h)
            cr.fill()
            x += width
        cr.restore()
        return False


class LimitsApp:
    def __init__(self, bus, accounts: list[Account], demo=False):
        self.bus = bus
        self.accounts = accounts
        self.demo = demo
        if not demo:
            providers.restore_cache(accounts)
        self.shown: Account | None = None
        self.spend: WeeklySpend | None = (
            providers.demo_spend() if demo else providers.restore_spend()
        )
        self._spend_refreshing = False
        self._spend_error: str | None = None
        self._spend_retry_after = 0.0
        self._spend_file_cache: dict = {}
        self._last_scan = 0.0
        self._icon_at = 0.0
        self._ever_active = False
        self._focus_in_at = 0.0
        self._win_size = (360, 300)
        self.sections: list[dict] = []

        self._build_window()
        self._render_spend()
        self.sni = StatusNotifierItem(bus, self)
        self.menu = Menu(bus, self)

        self._scan_activity()
        self._update_view()
        self._timer_seconds = 0
        self._schedule()
        for account in accounts:
            self.refresh(account)
        if not demo:
            self.refresh_spend()

    # --- Daten ----------------------------------------------------------
    def refresh(self, account: Account):
        if account.refreshing:
            return
        account.refreshing = True
        self._tick()

        def work():
            try:
                result = account.fetch()
            except Exception as exc:  # noqa: BLE001 - jeder Fehler soll im Fenster sichtbar werden
                GLib.idle_add(self._apply, account, None, exc)
            else:
                GLib.idle_add(self._apply, account, result, None)

        threading.Thread(target=work, daemon=True).start()

    def _apply(self, account: Account, result, exc):
        account.refreshing = False
        if exc is None:
            limits, plan = result
            account.apply_success(limits, time.time(), plan)
            if not self.demo:
                providers.save_cache(self.accounts)
        else:
            account.apply_error(exc, time.time())
        self._update_view()
        return False

    def refresh_spend(self):
        if self._spend_refreshing or self.demo:
            return
        if self.spend is not None and self.spend.week_start != providers.week_start_timestamp():
            self.spend = None  # Vorwoche nie als aktuelle Wochenausgabe weiterzeigen
            self._spend_error = None
            self._render_spend()
        self._spend_refreshing = True

        def work():
            try:
                result = providers.fetch_weekly_spend(file_cache=self._spend_file_cache)
            except Exception as exc:  # noqa: BLE001 - Ausgaben dürfen das Tray nicht stoppen
                GLib.idle_add(self._apply_spend, None, exc)
            else:
                GLib.idle_add(self._apply_spend, result, None)

        threading.Thread(target=work, daemon=True).start()

    def _apply_spend(self, spend, exc):
        self._spend_refreshing = False
        now = time.time()
        if exc is None:
            self.spend = spend
            self._spend_error = None
            self._spend_retry_after = 0.0
            if not self.demo:
                providers.save_spend(spend)
        else:
            self._spend_error = str(exc)[:140] or type(exc).__name__
            self._spend_retry_after = now + SPEND_RETRY_SECONDS
        self._render_spend()
        self._tick()
        self._refresh_icon()
        if self.win.get_visible():
            self._fit(place=False)
        return False

    def _render_spend(self):
        box = self.spend_box
        for child in box.get_children():
            box.remove(child)
        spend = self.spend
        block = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        block.pack_start(_label("Andere", "account-title"), False, False, 0)

        spend_group = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        top.pack_start(_label("Wochenausgabe", "limit-name"), True, True, 0)
        value = (spend_amount_text(spend) if spend is not None
                 else ("—" if self._spend_error else "lädt …"))
        top.pack_end(_label(value, "limit-value", 1.0), False, False, 0)
        spend_group.pack_start(top, False, False, 0)
        spend_bar = SegmentBar(spend_bar_fractions(spend))
        spend_bar.set_tooltip_text(spend_bar_tooltip(spend))
        spend_group.pack_start(spend_bar, False, False, 0)

        token_group = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        tokens_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        token_name = _label("Tokenusage", "limit-name")
        tokens_row.pack_start(token_name, True, True, 0)
        token_value = (token_text(spend.token_total()) if spend is not None
                       else ("—" if self._spend_error else "lädt …"))
        token_value_label = _label(token_value, "limit-value", 1.0)
        tokens_row.pack_end(token_value_label, False, False, 0)
        token_group.pack_start(tokens_row, False, False, 0)
        token_bar = SegmentBar(token_bar_fractions(spend))
        if spend is not None:
            tooltip = spend_token_tooltip(spend)
            for widget in (tokens_row, token_name, token_value_label, token_bar):
                widget.set_tooltip_text(tooltip)
        token_group.pack_start(token_bar, False, False, 0)

        legend = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        for provider in providers.SPEND_PROVIDERS:
            r, g, b = SPEND_RGB[provider]
            item = _label(css="spend-legend")
            item.set_markup(
                f'<span foreground="#{r:02x}{g:02x}{b:02x}">●</span> '
                f"{GLib.markup_escape_text(PROVIDER_DISPLAY[provider])}"
            )
            legend.pack_start(item, False, False, 0)

        metrics = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        metrics.pack_start(spend_group, False, False, 0)
        metrics.pack_start(token_group, False, False, 0)
        metrics.pack_start(legend, False, False, 0)
        block.pack_start(metrics, False, False, 0)
        box.pack_start(block, False, False, 0)
        details = []
        if spend is not None:
            details.extend(f"{source}: {message}" for source, message in spend.errors.items())
            if spend.unpriced:
                details.append("ohne Preis: " + ", ".join(spend.unpriced))
        if self._spend_error:
            details.append(self._spend_error)
        if details:
            hint = _label("; ".join(details), "hint")
            hint.set_line_wrap(True)
            hint.set_max_width_chars(46)
            box.pack_start(hint, False, False, 0)
        separator = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        box.pack_start(separator, False, False, 4)
        box.show_all()

    def _scan_activity(self):
        """Nutzung erkennen und lokal protokollierte Codex-Limits übernehmen."""
        now = self._last_scan = time.time()
        data_changed = False
        for account in self.accounts:
            account.activity = account.scan_activity()
            data_changed |= account.apply_live(account.live_limits(), now)
        if data_changed:
            self._update_view()
        else:
            self._reselect()  # Aktivität allein: Badges macht _tick, kein Neuaufbau

    def _update_view(self):
        self.shown = providers.choose_account(self.accounts, time.time())
        self.render()
        self._refresh_icon()

    def _reselect(self):
        """Symbol wechseln, wenn ein anderes Abo dran ist (z. B. 10-min-Fenster abgelaufen)."""
        shown = providers.choose_account(self.accounts, time.time())
        if shown is not self.shown:
            self.shown = shown
            self._refresh_icon()
            self._tick()

    def _refresh_icon(self):
        self._icon_at = time.time()
        try:
            self.sni.refresh_icon()
        except dbus.DBusException:
            pass  # Tray darf nie die App killen

    def tooltip_lines(self) -> tuple[str, str]:
        title = f"{APP_TITLE} · {self.shown.title}" if self.shown else APP_TITLE
        lines = [
            f"{'▸ ' if account is self.shown else ''}{account_summary(account)}"
            for account in self.accounts
        ]
        lines.append(spend_summary(self.spend, self._spend_error))
        if self.spend is not None:
            lines.append(spend_token_summary(self.spend))
        return title, "\n".join(lines)

    # --- UI -------------------------------------------------------------
    def _build_window(self):
        self.win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        self.win.set_title(APP_TITLE)
        self.win.set_skip_taskbar_hint(True)
        self.win.set_skip_pager_hint(True)
        self.win.set_position(Gtk.WindowPosition.NONE)
        self.win.set_border_width(0)
        self.win.set_decorated(False)
        self.win.set_keep_above(True)
        visual = self.win.get_screen().get_rgba_visual()
        if visual is not None:
            self.win.set_visual(visual)
            self.win.set_app_paintable(True)
            self.win.connect("draw", self._on_draw)
        self.win.get_style_context().add_class("limits-card")
        self.win.connect("delete-event", self._hide_window)
        self.win.connect("focus-out-event", self._maybe_hide)
        self.win.connect("focus-in-event", self._on_focus_in)
        self.win.connect("key-press-event", self._on_key)

        provider = Gtk.CssProvider()
        provider.load_from_data(CSS.encode())
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        outer.set_size_request(360, -1)
        self.outer = outer

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        header.set_margin_start(16)
        header.set_margin_end(10)
        header.set_margin_top(10)
        header.set_margin_bottom(4)
        header.set_size_request(-1, 30)
        header.connect("button-press-event", self._start_drag)
        header.pack_start(_label(APP_TITLE, "limits-title"), True, True, 0)
        refresh_button = Gtk.Button.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.BUTTON)
        refresh_button.set_relief(Gtk.ReliefStyle.NONE)
        refresh_button.set_tooltip_text("Alle aktualisieren")
        refresh_button.connect("clicked", lambda *_: self.force_refresh())
        header.pack_end(refresh_button, False, False, 0)
        close_button = Gtk.Button.new_from_icon_name("window-close-symbolic", Gtk.IconSize.BUTTON)
        close_button.set_relief(Gtk.ReliefStyle.NONE)
        close_button.set_tooltip_text("Schließen")
        close_button.connect("clicked", self._hide_window)
        header.pack_end(close_button, False, False, 0)
        outer.pack_start(header, False, False, 0)

        self.spend_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.spend_box.set_margin_start(16)
        self.spend_box.set_margin_end(16)
        self.spend_box.set_margin_top(4)
        outer.pack_start(self.spend_box, False, False, 0)

        self.sections_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.sections_box.set_margin_start(16)
        self.sections_box.set_margin_end(16)
        outer.pack_start(self.sections_box, False, False, 0)

        self.footer = _label(f"Automatisch alle {UI_REFRESH_SECONDS} s", "footer")
        self.footer.set_margin_start(16)
        self.footer.set_margin_end(16)
        self.footer.set_margin_top(4)
        self.footer.set_margin_bottom(12)
        outer.pack_start(self.footer, False, False, 0)

        self.win.add(outer)

    def _add_section(self, account: Account):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_top(6)
        if self.sections:
            box.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 4)

        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        head.pack_start(_label(account.title, "account-title"), True, True, 0)
        badge = _label(css="account-badge", xalign=1.0)
        head.pack_end(badge, False, False, 0)
        box.pack_start(head, False, False, 0)

        rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        resets = []
        for limit in account.limits:
            row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            top.pack_start(_label(limit.label, "limit-name"), True, True, 0)
            top.pack_end(_label(f"{limit.percent:.0f} %", "limit-value", 1.0), False, False, 0)
            bar = Gtk.ProgressBar()
            bar.set_fraction(min(limit.percent, 100.0) / 100.0)
            bar.get_style_context().add_class(_level(limit.percent))
            reset = _label(_reset_text(limit), "limit-reset")
            resets.append((limit, reset))
            for widget in (top, bar, reset):
                row.pack_start(widget, False, False, 0)
            rows.pack_start(row, False, False, 0)
        # Werte bleiben bei Fehlern sichtbar, aber erkennbar veraltet
        rows.set_opacity(0.55 if account.is_stale() else 1.0)
        box.pack_start(rows, False, False, 0)

        if account.error:
            error = _label(account.error, "hint")
            error.set_line_wrap(True)
            error.set_max_width_chars(44)
            box.pack_start(error, False, False, 0)

        self.sections_box.pack_start(box, False, False, 0)
        self.sections.append({"account": account, "badge": badge, "resets": resets})

    def render(self):
        for child in self.sections_box.get_children():
            self.sections_box.remove(child)
        self.sections = []
        for account in self.accounts:
            self._add_section(account)
        self.sections_box.show_all()
        self._tick()
        if self.win.get_visible():
            self._fit(place=False)

    def _tick(self):
        """Countdowns, Aktivität und Statuszeilen aktualisieren."""
        if not self.win.get_visible():
            return
        now = time.time()
        for section in self.sections:
            account: Account = section["account"]
            for limit, label in section["resets"]:
                label.set_text(_reset_text(limit))
            badge = section["badge"]
            badge_ctx = badge.get_style_context()
            if account is self.shown:
                badge.set_text("● im Tray" + (" · aktiv" if account.is_active(now) else ""))
                badge_ctx.add_class("shown")
            else:
                badge_ctx.remove_class("shown")
                if account.is_active(now):
                    badge.set_text("aktiv")
                elif account.activity:
                    badge.set_text(f"genutzt vor {_duration(now - account.activity)}")
                else:
                    badge.set_text("")
        self.footer.set_text(footer_text(self.accounts, now))

    # --- Verhalten ------------------------------------------------------
    def _fit(self, place=True):
        """Größe vor dem Anzeigen bestimmen, damit kein Zwischenzustand flackert."""
        self.outer.show_all()
        natural = self.outer.get_preferred_size()[1]
        self._win_size = (max(360, natural.width), natural.height)
        self.win.resize(*self._win_size)
        self.win.show()
        if place:
            self._place_near_pointer()
        self.win.queue_draw()

    def _place_near_pointer(self):
        """Fenster neben den Mauszeiger setzen, aber komplett in der Arbeitsfläche."""
        display = Gdk.Display.get_default()
        seat = display.get_default_seat() if display else None
        if seat is None:
            return
        _screen, x, y = seat.get_pointer().get_position()
        area = display.get_monitor_at_point(x, y).get_workarea()
        w, h = self._win_size
        px = min(max(area.x + 8, x - w // 2), area.x + area.width - w - 8)
        py = y - h - 12
        if py < area.y + 8:
            py = y + 24
        py = min(max(area.y + 8, py), area.y + area.height - h - 8)
        self.win.move(int(px), int(py))

    def open_window(self):
        self._ever_active = False
        self._focus_in_at = 0.0
        self._fit()
        self._present()
        self._tick()
        old_timer = self._timer_id
        if self._schedule():
            GLib.source_remove(old_timer)  # sofort sekündlich, nicht erst nach bis zu 10 s

    def _present(self):
        # Aufruf kommt per D-Bus, nicht als GTK-Ereignis: ohne aktuellen
        # Zeitstempel hält Muffin das für Fokus-Diebstahl und legt das
        # Fenster hinter das aktive Fenster.
        gdk_win = self.win.get_window()
        if GdkX11 is not None and isinstance(gdk_win, GdkX11.X11Window):
            self.win.present_with_time(GdkX11.x11_get_server_time(gdk_win))
        else:
            self.win.present()

    def _hide_window(self, *_):
        self.win.hide()
        return True

    def _on_focus_in(self, *_):
        self._ever_active = True
        self._focus_in_at = time.time()
        return False

    def _maybe_hide(self, *_):
        GLib.timeout_add(120, self._hide_if_unfocused)
        return False

    def _hide_if_unfocused(self):
        # Schließen erst, wenn der Fokus stabil lag; verhindert, dass das
        # Fenster beim Öffnen über Tray/Menü sofort wieder verschwindet.
        focused_for = time.time() - self._focus_in_at
        if self._ever_active and focused_for > 0.4 and not self.win.is_active():
            self.win.hide()
        return False

    def _on_draw(self, widget, cr):
        """Abgerundeter Hintergrund (Fenster ist app-paintable für die Ecken)."""
        alloc = widget.get_allocation()
        w, h, r = alloc.width, alloc.height, 12.0
        cr.new_sub_path()
        cr.arc(w - r, r, r, -math.pi / 2, 0)
        cr.arc(w - r, h - r, r, 0, math.pi / 2)
        cr.arc(r, h - r, r, math.pi / 2, math.pi)
        cr.arc(r, r, r, math.pi, 3 * math.pi / 2)
        cr.close_path()
        ctx = widget.get_style_context()
        ok, bg = ctx.lookup_color("theme_bg_color")
        if not ok:
            bg = Gdk.RGBA()
            bg.parse("#1f1f22")
        Gdk.cairo_set_source_rgba(cr, bg)
        cr.fill_preserve()
        ok, border = ctx.lookup_color("theme_fg_color")
        if not ok:
            border = Gdk.RGBA()
            border.parse("#ffffff")
        border.alpha = 0.16  # passt zu hellen und dunklen Themes
        Gdk.cairo_set_source_rgba(cr, border)
        cr.set_line_width(1)
        cr.stroke()
        return False

    def _start_drag(self, _widget, event):
        if event.button == 1:
            self.win.begin_move_drag(event.button, int(event.x_root), int(event.y_root), event.time)
            return True
        return False

    def _on_key(self, _widget, event):
        if event.keyval == Gdk.KEY_Escape:
            self.win.hide()
            return True
        return False

    def force_refresh(self):
        if not self.win.get_visible():
            self.open_window()
        for account in self.accounts:
            self.refresh(account)
        if self.demo:
            self.spend = providers.demo_spend()
            self._render_spend()
            self._tick()
        else:
            self._spend_retry_after = 0.0
            self.refresh_spend()

    def _schedule(self) -> bool:
        """Takt anpassen: sekündlich nur bei offenem Fenster (Countdowns),
        sonst im Abstand der Aktivitätsprüfung. True = neuer Timer läuft,
        der Aufrufer muss den alten beenden."""
        seconds = 1 if self.win.get_visible() else ACTIVITY_SCAN_SECONDS
        if seconds == self._timer_seconds:
            return False
        self._timer_seconds = seconds
        self._timer_id = GLib.timeout_add_seconds(seconds, self._periodic)
        return True

    def _periodic(self):
        now = time.time()
        # Im 10-s-Takt ist jeder Aufruf eine Prüfung; timeout_add_seconds darf
        # leicht früh auslösen, darum nicht nur nach Zeitabstand entscheiden.
        if self._timer_seconds == ACTIVITY_SCAN_SECONDS or now - self._last_scan >= ACTIVITY_SCAN_SECONDS:
            self._scan_activity()
        else:
            self._reselect()
        if now - self._icon_at >= 60:
            self._refresh_icon()  # Reset-Countdowns im Tooltip aktuell halten
        interval = UI_REFRESH_SECONDS if self.win.get_visible() else BG_REFRESH_SECONDS
        for account in self.accounts:
            if not account.refreshing and account.refresh_due(now, interval):
                self.refresh(account)
        if (not self.demo and not self._spend_refreshing and now >= self._spend_retry_after
                and (self.spend is None
                     or self.spend.week_start != providers.week_start_timestamp(now)
                     or now - self.spend.updated_at >= SPEND_REFRESH_SECONDS)):
            self.refresh_spend()
        self._tick()
        return not self._schedule()  # False beendet diesen Timer

    def quit(self):
        Gtk.main_quit()


def _cli_print(accounts: list[Account]) -> int:
    status = 0
    for account in accounts:
        try:
            limits, plan = account.fetch()
        except Exception as exc:  # noqa: BLE001
            kind = "Auth-Fehler" if isinstance(exc, AuthError) else "Fehler"
            print(f"{account.name}: {kind}: {exc}", file=sys.stderr)
            status = 1
            continue
        account.plan = plan
        print(account.title)
        for limit in limits:
            print(f"  {limit.label:22s} {limit.percent:6.1f} %  Reset {_local_time(limit.resets_at)}")
    return status


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="claude-limits-tray", description="Zeigt die Limits der Claude- und Codex-Abos im Tray."
    )
    parser.add_argument("--demo", action="store_true", help="Beispielwerte, ohne Netzwerk")
    parser.add_argument(
        "--print", dest="print_only", action="store_true", help="Werte einmal auf der Konsole ausgeben"
    )
    args = parser.parse_args(argv)
    accounts = providers.demo_accounts() if args.demo else providers.discover_accounts()
    if args.print_only:
        return _cli_print(accounts)

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    try:
        bus = dbus.SessionBus()
    except dbus.DBusException as exc:
        print(f"Keine D-Bus-Session erreichbar: {exc}", file=sys.stderr)
        return 1

    # Einzelinstanz: läuft bereits eine, nur deren Fenster öffnen
    try:
        _control = dbus.service.BusName(CONTROL_NAME, bus, do_not_queue=True)  # noqa: F841 - Name halten
    except dbus.exceptions.NameExistsException:
        try:
            bus.get_object(CONTROL_NAME, SNI_PATH).Activate(0, 0, dbus_interface=SNI_IFACE)
        except dbus.DBusException:
            pass
        return 0

    _sni_name = dbus.service.BusName(SNI_SERVICE, bus)  # noqa: F841 - Name halten
    app = LimitsApp(bus, accounts, demo=args.demo)

    # Beim StatusNotifierWatcher (Cinnamon-Panel) registrieren, ggf. mit Wiederholung
    def register_sni(remaining=6):
        try:
            watcher = bus.get_object(WATCHER_NAME, WATCHER_PATH)
            watcher.RegisterStatusNotifierItem(SNI_SERVICE, dbus_interface=WATCHER_NAME)
        except dbus.DBusException as exc:
            if remaining > 1:
                GLib.timeout_add_seconds(2, register_sni, remaining - 1)
            else:
                print(f"Konnte Tray-Icon nicht registrieren: {exc}", file=sys.stderr)
        return False

    # Startet das Panel neu (z. B. Cinnamon-Neustart), kommt ein neuer Watcher:
    # dann erneut anmelden, sonst bliebe das Symbol verschwunden.
    def on_watcher_owner(_name, _old_owner, new_owner):
        if new_owner:
            register_sni()

    bus.add_signal_receiver(
        on_watcher_owner,
        signal_name="NameOwnerChanged",
        dbus_interface="org.freedesktop.DBus",
        bus_name="org.freedesktop.DBus",
        path="/org/freedesktop/DBus",
        arg0=WATCHER_NAME,
    )
    register_sni()

    try:
        Gtk.main()
    except KeyboardInterrupt:
        app.quit()
    return 0


if __name__ == "__main__":
    sys.exit(main())

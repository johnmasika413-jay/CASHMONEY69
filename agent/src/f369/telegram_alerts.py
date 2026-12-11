"""Telegram alert delivery for the CashMoney (F369) Alerts Agent.

Sends dark-and-gold annotated candlestick chart PNGs (via ``sendPhoto``) with
exact **SMT ✓**, **SMR ✓**, and **CISD ✓** tick markers and price/time locations,
falling back to ``sendMessage`` if needed.

Credentials are loaded from ``os.environ`` (``TELEGRAM_BOT_TOKEN`` /
``TELEGRAM_CHAT_ID``) or ``/Users/macbookair/Vibe-Trading/.env``. If
``TELEGRAM_CHAT_ID`` is blank, ``_discover_chat_id`` queries Telegram's
``getUpdates`` endpoint and saves the chat ID to ``.env`` automatically once
the user has sent ``/start`` to the bot.
"""

from __future__ import annotations

import html
import io
import json
import os
import ssl
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(os.environ.get("VIBE_TRADING_ROOT") or Path(__file__).resolve().parents[3])
ENV_PATH = str(_REPO_ROOT / ".env")
TELEGRAM_API_BASE = "https://api.telegram.org/bot{token}/{method}"
NY_TZ = ZoneInfo("America/New_York")


def _ssl_context() -> ssl.SSLContext:
    """Return an SSLContext using certifi CA bundle (fixes macOS Python 3.11 SSL)."""
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _load_env_file(path: str = ENV_PATH) -> Dict[str, str]:
    """Best-effort, dependency-free ``.env`` parser (KEY=VALUE per line)."""
    values: Dict[str, str] = {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key and key not in os.environ and val:
                    values[key] = val
    except (OSError, UnicodeDecodeError):
        pass
    return values


def _persist_chat_id(chat_id: str, path: str = ENV_PATH) -> None:
    """Save discovered TELEGRAM_CHAT_ID into .env without clobbering other keys."""
    try:
        lines: List[str] = []
        found = False
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                for raw in fh:
                    if raw.strip().startswith("TELEGRAM_CHAT_ID="):
                        lines.append(f"TELEGRAM_CHAT_ID={chat_id}\n")
                        found = True
                    else:
                        lines.append(raw)
        if not found:
            lines.append(f"TELEGRAM_CHAT_ID={chat_id}\n")
        with open(path, "w", encoding="utf-8") as fh:
            fh.writelines(lines)
        os.environ["TELEGRAM_CHAT_ID"] = chat_id
    except OSError:
        pass


def _discover_chat_id(token: str) -> tuple[Optional[str], Optional[str]]:
    """Attempt to resolve chat_id from recent Telegram bot updates.

    Returns ``(chat_id, error_detail)``. Automatically clears any active webhook
    if ``getUpdates`` returns HTTP 409 Conflict.
    """
    def _fetch_updates() -> Dict[str, Any]:
        url = TELEGRAM_API_BASE.format(token=token, method="getUpdates")
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=8, context=_ssl_context()) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))

    try:
        try:
            data = _fetch_updates()
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                # Active webhook blocks getUpdates; clear it and retry once.
                del_url = TELEGRAM_API_BASE.format(token=token, method="deleteWebhook")
                del_req = urllib.request.Request(del_url, method="GET")
                with urllib.request.urlopen(del_req, timeout=8, context=_ssl_context()) as del_resp:
                    del_resp.read()
                data = _fetch_updates()
            else:
                raise

        updates = data.get("result", [])
        for upd in reversed(updates):
            msg = (
                upd.get("message")
                or upd.get("my_chat_member")
                or upd.get("channel_post")
                or upd.get("edited_message")
                or {}
            )
            chat = msg.get("chat") or {}
            cid = chat.get("id")
            if cid is not None:
                cid_str = str(cid)
                _persist_chat_id(cid_str)
                return cid_str, None
        return None, f"getUpdates returned {len(updates)} update(s) with no chat.id"
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            body = str(exc)
        return None, f"getUpdates HTTP {exc.code}: {body}"
    except Exception as exc:
        return None, f"getUpdates {type(exc).__name__}: {exc}"


def _credentials() -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Return ``(token, chat_id, discover_error)`` from env, ``.env``, and ``getUpdates``."""
    fallback = _load_env_file()
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or fallback.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or fallback.get("TELEGRAM_CHAT_ID")
    discover_err: Optional[str] = None
    if token and not chat_id:
        chat_id, discover_err = _discover_chat_id(token)
    return token, chat_id, discover_err


def _post_json(method: str, payload: Dict[str, Any], token: str) -> tuple[bool, str]:
    """POST a JSON payload to Telegram. Returns ``(ok, detail)``."""
    url = TELEGRAM_API_BASE.format(token=token, method=method)
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=12, context=_ssl_context()) as resp:
            resp.read()
            return True, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", "replace")
        except Exception:
            detail = str(exc)
        return False, f"HTTP {exc.code}: {detail}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _post_photo(
    token: str,
    chat_id: str,
    png_bytes: bytes,
    caption: str,
) -> tuple[bool, str]:
    """POST a multipart/form-data sendPhoto request with an annotated PNG chart."""
    boundary = f"----CashMoneyBoundary{uuid.uuid4().hex}"
    parts: List[bytes] = []

    def add_field(name: str, value: str) -> None:
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )

    add_field("chat_id", chat_id)
    add_field("caption", caption[:1024])  # Telegram caption limit
    add_field("parse_mode", "HTML")

    parts.append(
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="photo"; filename="cashmoney_alert.png"\r\n'
            "Content-Type: image/png\r\n\r\n"
        ).encode("utf-8")
        + png_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    url = TELEGRAM_API_BASE.format(token=token, method="sendPhoto")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15, context=_ssl_context()) as resp:
            resp.read()
            return True, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", "replace")
        except Exception:
            detail = str(exc)
        return False, f"HTTP {exc.code}: {detail}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _fmt_level(value: Optional[float]) -> str:
    if value is None:
        return "—"
    return f"{value:,.2f}"


def _ny_now() -> str:
    return datetime.now(NY_TZ).strftime("%Y-%m-%d %H:%M:%S %Z")


def _extract_point(signal: dict, key: str, default_label: str) -> Dict[str, Any]:
    """Extract {confirmed, price, time_ny, label, detail} for SMT / SMR / CISD."""
    pt = signal.get(f"{key}_point")
    if isinstance(pt, dict):
        return {
            "confirmed": bool(pt.get("confirmed", True)),
            "price": pt.get("price"),
            "time_ny": pt.get("time_ny") or pt.get("timestamp") or "—",
            "label": pt.get("label") or default_label,
            "detail": pt.get("detail") or "",
            "index": pt.get("index"),
        }
    raw = signal.get(key)
    confirmed = raw not in (None, False, "", "none", "None")
    return {
        "confirmed": confirmed,
        "price": None,
        "time_ny": "—",
        "label": default_label,
        "detail": str(raw) if isinstance(raw, str) else "",
        "index": None,
    }


def _demo_candles_for_alert(signal: dict) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Build deterministic sample 1m candles around entry_zone when live candles aren't passed."""
    ez = signal.get("entry_zone")
    mid = 21050.0
    if isinstance(ez, (list, tuple)) and len(ez) == 2:
        try:
            mid = (float(ez[0]) + float(ez[1])) / 2.0
        except (TypeError, ValueError):
            pass

    direction = str(signal.get("direction", "LONG")).upper()
    bullish = direction in ("LONG", "BULLISH")
    base_dt = datetime.now(NY_TZ).replace(second=0, microsecond=0) - timedelta(minutes=14)

    offsets = (
        [
            (4, 5, 1, 2), (2, 3, -1, 0), (0, 1, -4, -3), (-3, -2, -7, -6),
            (-6, -4, -10, -8), (-8, -5, -9, -6), (-6, -2, -7, -3),
            (-3, 2, -4, 1), (1, 5, 0, 4), (4, 8, 3, 7),
            (7, 10, 5, 6), (6, 7, 2, 3), (3, 7, 2, 6), (6, 12, 5, 11),
        ]
        if bullish
        else [
            (-4, -1, -5, -2), (-2, 1, -3, 0), (0, 4, -1, 3), (3, 7, 2, 6),
            (6, 10, 4, 8), (8, 9, 5, 6), (6, 7, 2, 3),
            (3, 4, -2, -1), (-1, 0, -5, -4), (-4, -3, -8, -7),
            (-7, -5, -10, -6), (-6, -2, -7, -3), (-3, -2, -7, -6), (-6, -5, -12, -11),
        ]
    )
    candles: List[Dict[str, Any]] = []
    for i, (o, h, l, c) in enumerate(offsets):
        ts = (base_dt + timedelta(minutes=i)).strftime("%H:%M")
        candles.append({
            "time_ny": ts,
            "open": mid + o,
            "high": mid + h,
            "low": mid + l,
            "close": mid + c,
        })
    indices = {"smt": 4, "smr": 7, "cisd": 9}
    return candles, indices


def _render_annotated_chart_png(signal: dict) -> Optional[bytes]:
    """Render a dark-and-gold annotated candlestick PNG with SMT ✓, SMR ✓, and CISD ✓."""
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.patches import Rectangle
    except Exception:
        return None

    raw_candles = signal.get("candles")
    candles: List[Dict[str, Any]] = []
    default_idx = {"smt": None, "smr": None, "cisd": None}
    if isinstance(raw_candles, list) and len(raw_candles) >= 3:
        for c in raw_candles[-40:]:
            if isinstance(c, dict):
                candles.append({
                    "time_ny": str(c.get("time_ny") or c.get("timestamp", ""))[-8:-3] or "",
                    "open": float(c["open"]),
                    "high": float(c["high"]),
                    "low": float(c["low"]),
                    "close": float(c["close"]),
                })
            else:
                ts = c.ny_timestamp().strftime("%H:%M") if hasattr(c, "ny_timestamp") else ""
                candles.append({
                    "time_ny": ts,
                    "open": float(c.open),
                    "high": float(c.high),
                    "low": float(c.low),
                    "close": float(c.close),
                })
        n = len(candles)
        default_idx = {"smt": max(0, n - 6), "smr": max(0, n - 4), "cisd": max(0, n - 2)}
    else:
        candles, default_idx = _demo_candles_for_alert(signal)

    if not candles:
        return None

    smt_pt = _extract_point(signal, "smt", "SMT")
    smr_pt = _extract_point(signal, "smr", "SMR")
    cisd_pt = _extract_point(signal, "cisd", "CISD")

    fig, ax = plt.subplots(figsize=(10, 5.4), dpi=160)
    fig.patch.set_facecolor("#090a0e")
    ax.set_facecolor("#0d0f14")

    for i, c in enumerate(candles):
        up = c["close"] >= c["open"]
        color = "#22c55e" if up else "#ef4444"
        ax.plot([i, i], [c["low"], c["high"]], color=color, linewidth=1.3, zorder=2)
        body_bottom = min(c["open"], c["close"])
        body_h = max(abs(c["close"] - c["open"]), 0.25)
        ax.add_patch(
            Rectangle(
                (i - 0.32, body_bottom),
                0.64,
                body_h,
                facecolor=color,
                edgecolor=color,
                linewidth=0.6,
                zorder=3,
            )
        )

    # Entry FVG zone
    ez = signal.get("entry_zone")
    if isinstance(ez, (list, tuple)) and len(ez) == 2:
        try:
            ez_lo, ez_hi = sorted([float(ez[0]), float(ez[1])])
            ax.axhspan(ez_lo, ez_hi, color="#facc15", alpha=0.14, zorder=1)
            ax.text(
                0.2,
                ez_hi,
                f" FVG Entry [{ez_lo:,.2f} - {ez_hi:,.2f}]",
                color="#fde047",
                fontsize=8,
                va="bottom",
                fontweight="bold",
            )
        except (TypeError, ValueError):
            pass

    # SL / Invalidation
    inv = signal.get("invalidation")
    if isinstance(inv, (int, float)):
        ax.axhline(float(inv), color="#f87171", linestyle="--", linewidth=1.1, alpha=0.8)
        ax.text(len(candles) - 0.5, float(inv), f" SL {inv:,.2f}", color="#f87171", fontsize=8, va="bottom", ha="right")

    # Annotate SMT ✓, SMR ✓, CISD ✓ with exact "where" callouts
    direction = str(signal.get("direction", "LONG")).upper()
    bullish = direction in ("LONG", "BULLISH")
    sp = signal.get("strategy_point") or "Key Pool"

    markers = [
        ("smt", smt_pt, f"✓ SMT ({sp})", "#facc15", -28 if bullish else 24),
        ("smr", smr_pt, "✓ SMR (1m)", "#38bdf8", 24 if bullish else -28),
        ("cisd", cisd_pt, "✓ CISD (Body)", "#34d399", 36 if bullish else -40),
    ]

    for key, pt, badge, col, y_off in markers:
        if not pt["confirmed"]:
            continue
        idx = pt["index"] if isinstance(pt.get("index"), int) and 0 <= pt["index"] < len(candles) else default_idx[key]
        if idx is None:
            continue
        candle = candles[idx]
        y_val = pt["price"] if isinstance(pt.get("price"), (int, float)) else (
            candle["low"] if (key == "smt" and bullish) else candle["close"]
        )
        t_lbl = pt["time_ny"] if pt["time_ny"] != "—" else (candle["time_ny"] or "NY")
        ax.scatter([idx], [y_val], color=col, s=75, zorder=5, edgecolors="#090a0e", linewidths=1.2)
        ax.annotate(
            f"{badge}\n@ {y_val:,.2f} ({t_lbl})",
            xy=(idx, y_val),
            xytext=(0, y_off),
            textcoords="offset points",
            ha="center",
            va="center",
            fontsize=8,
            fontweight="bold",
            color="#090a0e",
            bbox=dict(boxstyle="round,pad=0.32", facecolor=col, edgecolor="#090a0e", alpha=0.95),
            arrowprops=dict(arrowstyle="->", color=col, lw=1.2),
            zorder=6,
        )

    symbol = str(signal.get("symbol", "NQ=F"))
    ax.set_title(
        f"CashMoney F369 Alert  |  {symbol}  ·  {direction}  ·  Strategy Point: {sp}",
        color="#facc15",
        fontsize=11.5,
        fontweight="bold",
        loc="left",
        pad=12,
    )
    ax.tick_params(colors="#9ca3af", labelsize=8)
    step = max(1, len(candles) // 6)
    ticks = list(range(0, len(candles), step))
    ax.set_xticks(ticks)
    ax.set_xticklabels([candles[t]["time_ny"] for t in ticks], color="#9ca3af", fontsize=8)
    for spine in ax.spines.values():
        spine.set_color("#27272a")
    ax.grid(color="#27272a", linestyle=":", linewidth=0.6, alpha=0.6)

    buf = io.BytesIO()
    plt.tight_layout()
    fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
    plt.close(fig)
    return buf.getvalue()


def send_trade_alert(signal: dict) -> Dict[str, Any]:
    """Send an annotated CashMoney chart + formatted trade alert to Telegram."""
    token, chat_id, discover_err = _credentials()
    if not token or not chat_id:
        if token:
            reason = f" ({discover_err})" if discover_err else ""
            detail = (
                f"missing TELEGRAM_CHAT_ID{reason} — send /start to @Cashmoney369bot first, "
                "then click Test Telegram again"
            )
        else:
            detail = "missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID (set in .env)"
        return {"ok": False, "detail": detail}

    symbol = str(signal.get("symbol", "—"))
    direction = str(signal.get("direction", "—")).upper()
    htf_bias = str(signal.get("htf_bias", "—"))
    setup_id = str(signal.get("setup_id", "—"))
    strategy_point = html.escape(str(signal.get("strategy_point") or "—"))

    smt_pt = _extract_point(signal, "smt", "SMT")
    smr_pt = _extract_point(signal, "smr", "SMR")
    cisd_pt = _extract_point(signal, "cisd", "CISD")

    def _tick_line(name: str, pt: Dict[str, Any]) -> str:
        if not pt["confirmed"]:
            return f"❌ <b>{html.escape(name)}:</b> Not confirmed"
        loc_parts: List[str] = []
        if isinstance(pt.get("price"), (int, float)):
            loc_parts.append(f"@ {pt['price']:,.2f}")
        if pt.get("time_ny") and pt["time_ny"] != "—":
            loc_parts.append(f"{pt['time_ny']} NY")
        if name == "SMT" and strategy_point != "—":
            loc_parts.append(strategy_point)
        where = f" ({html.escape(' · '.join(loc_parts))})" if loc_parts else ""
        return f"✅ <b>{html.escape(name)} Tick</b>{where}"

    fvg_ok = signal.get("fvg") not in (None, False, "", "none", "None")
    confluence_lines = [
        _tick_line("SMT", smt_pt),
        _tick_line("SMR", smr_pt),
        _tick_line("CISD", cisd_pt),
        f"{'✅' if fvg_ok else '❌'} <b>FVG/iFVG</b>",
    ]

    entry_zone = signal.get("entry_zone")
    if isinstance(entry_zone, (list, tuple)) and len(entry_zone) == 2:
        entry_text = f"{_fmt_level(entry_zone[0])} – {_fmt_level(entry_zone[1])}"
    else:
        entry_text = html.escape(str(entry_zone or "—"))

    targets = signal.get("targets") or []
    if isinstance(targets, str):
        targets = [targets]
    target_text = ", ".join(html.escape(str(t)) for t in targets) or "—"
    mindset = html.escape(str(signal.get("mindset_clearance", "—")))
    chart_url = str(signal.get("chart_url") or "https://www.tradingview.com/chart/?symbol=BLACKBULL:NAS100")
    confluence_block = "\n".join(confluence_lines)

    text = (
        f"<b>🚨 CashMoney Trade Alert (F369)</b>\n"
        f"<b>Symbol:</b> {html.escape(symbol)} · <b>{html.escape(direction)}</b> · <b>Bias:</b> {html.escape(htf_bias)}\n"
        f"<b>Strategy Point:</b> {strategy_point} · <b>Setup:</b> {html.escape(setup_id)}\n\n"
        f"<b>Checklist &amp; Where It Happened:</b>\n"
        f"{confluence_block}\n\n"
        f"<b>Entry Zone:</b> {entry_text} | <b>SL:</b> {_fmt_level(signal.get('invalidation'))}\n"
        f"<b>DOL Targets:</b> {target_text}\n"
        f"<b>Mindset:</b> {mindset} | <a href=\"{html.escape(chart_url)}\">Open TradingView ↗</a>\n"
        f"<i>{_ny_now()}</i>"
    )

    chart_png = _render_annotated_chart_png(signal)
    if chart_png:
        ok, detail = _post_photo(token, chat_id, chart_png, text)
        if ok:
            return {"ok": True, "detail": f"photo+caption ({detail})"}

    ok, detail = _post_json(
        "sendMessage",
        {"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
        token,
    )
    return {"ok": ok, "detail": detail}


def send_partial_alert(signal: dict) -> Dict[str, Any]:
    """Send a CashMoney Take Partial Profit alert when one index hits DOL ahead of others."""
    token, chat_id, discover_err = _credentials()
    if not token or not chat_id:
        reason = f" ({discover_err})" if discover_err else ""
        return {
            "ok": False,
            "detail": (
                f"missing TELEGRAM_CHAT_ID{reason} — send /start to @Cashmoney369bot first"
                if token
                else "missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID (set in env or .env)"
            ),
        }
    hit_first = ", ".join(signal.get("hit_first") or []) or "One index"
    pending = ", ".join(signal.get("still_pending") or []) or "Other indices"
    dol_label = html.escape(str(signal.get("dol_label") or "DOL"))
    setup_id = html.escape(str(signal.get("setup_id") or "—"))
    chart_url = str(signal.get("chart_url") or "https://www.tradingview.com/chart/?symbol=BLACKBULL:NAS100")

    text = (
        f"<b>💰 CashMoney Take Partial Profit Alert</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>Setup ID:</b> {setup_id}\n"
        f"<b>Reached {dol_label} First:</b> {html.escape(hit_first)}\n"
        f"<b>Still Pending:</b> {html.escape(pending)}\n"
        f"<b>Action:</b> Take partials now on TradingView.\n"
        f"<b>Chart:</b> <a href=\"{html.escape(chart_url)}\">Open TradingView (BLACKBULL:NAS100)</a>\n\n"
        f"<i>{_ny_now()}</i>"
    )
    ok, detail = _post_json(
        "sendMessage",
        {"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
        token,
    )
    return {"ok": ok, "detail": detail}


def send_stage_alert(event: dict) -> Dict[str, Any]:
    """Send an immediate Telegram notification for a stage event (PDH/PDL take, SMT, SMR, CISD)."""
    token, chat_id, discover_err = _credentials()
    if not token or not chat_id:
        reason = f" ({discover_err})" if discover_err else ""
        return {
            "ok": False,
            "detail": (
                f"missing TELEGRAM_CHAT_ID{reason} — send /start to @Cashmoney369bot first"
                if token
                else "missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID (set in env or .env)"
            ),
        }

    tag = str(event.get("tag") or "ALERT").upper()
    title = html.escape(str(event.get("title") or "CashMoney Alert"))
    symbol_label = html.escape(str(event.get("symbol_label") or event.get("symbol") or "NQ/ES/YM"))
    timeframe = html.escape(str(event.get("timeframe") or "15M"))
    price = event.get("price")
    price_str = _fmt_level(float(price)) if isinstance(price, (int, float)) else "—"
    time_ny = html.escape(str(event.get("time_ny") or "—"))
    tv_symbol = html.escape(str(event.get("tv_symbol") or "BLACKBULL:NAS100"))
    tv_url = str(event.get("tv_url") or "https://www.tradingview.com/chart/?symbol=BLACKBULL:NAS100")

    emoji_map = {
        "PDL": "🎯",
        "PDH": "🎯",
        "SMT": "⚡",
        "NO SMT": "➡️",
        "SMR": "🔄",
        "CISD": "✅",
    }
    emoji = emoji_map.get(tag, "🔔")
    rule_hint = ""
    if tag == "SMT":
        rule_hint = (
            "\n<b>1m / 15s Rule:</b> Wait for 1m body-close SMR (BISI/SIBI) + CISD; "
            "drop to 15s on TradingView only if 1m displacement is too fast or stop is too wide."
        )
    elif tag == "NO SMT":
        cont_dir = "LOWER" if str(event.get("direction") or "").lower() == "bearish" else "HIGHER"
        rule_hint = (
            f"\n<b>No-SMT Continuation Rule:</b> All 3 markets (NASDAQ, ES, YM) swept this level — "
            f"NO SMT divergence, expect continuation {cont_dir} until a key opposing liquidity pool or imbalance."
        )
    elif tag == "SMR":
        rule_hint = (
            "\n<b>1m / 15s Rule:</b> 1m body-close SMR confirmed — refine on 15s on TradingView "
            "for tighter SMR/CISD/FVG only if 1m stop is too wide."
        )
    elif tag == "CISD":
        rule_hint = (
            "\n<b>1m / 15s Rule:</b> 1m body-close CISD confirmed — use 15s on TradingView "
            "only if 1m stop is too wide."
        )

    def _format_ago(ts_iso: Optional[str]) -> str:
        if not ts_iso:
            return ""
        try:
            dt = datetime.fromisoformat(str(ts_iso).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=NY_TZ)
            mins = max(0, int((datetime.now(NY_TZ) - dt.astimezone(NY_TZ)).total_seconds() // 60))
            if mins < 1:
                return "just now"
            if mins == 1:
                return "1 min ago"
            if mins < 60:
                return f"{mins} mins ago"
            hrs, rem = divmod(mins, 60)
            return f"{hrs}h {rem}m ago" if rem else f"{hrs}h ago"
        except Exception:
            return ""

    main_ago = _format_ago(event.get("timestamp"))
    main_ago_str = f" ({main_ago})" if main_ago else ""

    seq_items = event.get("sequence") or []
    seq_line = ""
    if isinstance(seq_items, list) and seq_items:
        parts = []
        for s in seq_items:
            if isinstance(s, dict) and s.get("stage") and s.get("time_ny"):
                s_ago = _format_ago(s.get("timestamp"))
                s_ago_str = f" ({s_ago})" if s_ago else ""
                parts.append(f"{html.escape(str(s.get('stage', '')))} {html.escape(str(s.get('time_ny', '—')))} NY{s_ago_str}")
        if parts:
            seq_line = f"\n<b>Sequence (NY):</b> {' → '.join(parts)}"

    smt_detail = str(event.get("smt_detail") or "").strip()
    split_line = f"\n<b>SMT Market Split:</b> {html.escape(smt_detail)}" if smt_detail else ""

    text = (
        f"<b>{emoji} CashMoney {html.escape(tag)} Alert</b>\n"
        f"<b>{title}</b>\n"
        f"<b>Market:</b> {symbol_label} · <b>TF:</b> {timeframe} · <b>Price:</b> {price_str} · <b>NY:</b> {time_ny}{main_ago_str}"
        f"{seq_line}"
        f"{split_line}"
        f"{rule_hint}\n"
        f"<b>Action:</b> <a href=\"{html.escape(tv_url)}\">Open {tv_symbol} on TradingView ↗</a>\n"
        f"<i>{_ny_now()}</i>"
    )
    ok, detail = _post_json(
        "sendMessage",
        {"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
        token,
    )
    return {"ok": ok, "detail": detail}


def send_test_alert() -> Dict[str, Any]:
    """Send a formatted CashMoney annotated chart + diagnostic ping to Telegram."""
    now_ny = datetime.now(NY_TZ)
    signal = {
        "symbol": "NQ=F (NAS100)",
        "direction": "LONG",
        "htf_bias": "bullish",
        "strategy_point": "PDL",
        "setup_id": "TEST-000000",
        "liquidity_sweep": True,
        "smt": True,
        "smr": True,
        "cisd": True,
        "fvg": True,
        "smt_point": {
            "confirmed": True,
            "price": 21042.50,
            "time_ny": (now_ny - timedelta(minutes=10)).strftime("%H:%M"),
            "label": "SMT @ PDL",
        },
        "smr_point": {
            "confirmed": True,
            "price": 21051.25,
            "time_ny": (now_ny - timedelta(minutes=7)).strftime("%H:%M"),
            "label": "SMR 1m",
        },
        "cisd_point": {
            "confirmed": True,
            "price": 21056.50,
            "time_ny": (now_ny - timedelta(minutes=5)).strftime("%H:%M"),
            "label": "CISD Body",
        },
        "entry_zone": (21050.00, 21052.50),
        "invalidation": 21041.00,
        "targets": ["PDH 21075.00"],
        "mindset_clearance": "PASS",
        "chart_url": "https://www.tradingview.com/chart/?symbol=BLACKBULL:NAS100",
    }
    return send_trade_alert(signal)

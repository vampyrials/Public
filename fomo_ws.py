from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Awaitable, Callable

import websockets

logger = logging.getLogger("dexscreener-bot")

FOMO_WS_ALERTS_URL = "wss://api.fomoapi.io/ws/alerts"
ELYSIUM_CHAIN_ID = 99901

_THESIS_PREFIX_RE = re.compile(
    r"^[^\n:]{1,60}\bposted\s+a\s+thesis\s+on\s+\$?[A-Za-z0-9_.\-]{1,24}\s*:\s*",
    re.IGNORECASE,
)


def clean_thesis_text(raw_text: str) -> str:
    """Убирает служебный префикс 'user posted a thesis on $SYM: ' и чистит лишние пробелы."""
    txt = str(raw_text or "").strip()
    if not txt:
        return ""
    txt = _THESIS_PREFIX_RE.sub("", txt).strip()
    txt = re.sub(r"\s+", " ", txt)
    if len(txt) > 220:
        txt = txt[:217].rstrip() + "…"
    return txt


def parse_elysium_ws_alert(msg: dict[str, Any], max_age_sec: float = 600.0) -> dict[str, Any] | None:
    """
    Нормализует событие из FOMO WS /ws/alerts строго для сети Elysium (chainId=99901).
    Игнорирует исторический replay при подключении, старые события и чужие сети.
    """
    if not isinstance(msg, dict):
        return None
    if msg.get("type") != "alert":
        return None
    if msg.get("replay") is True:
        return None

    alert_type = str(msg.get("alertType") or "").strip().lower()
    if alert_type not in ("thesis", "buy"):
        return None

    # Строго Elysium (в FOMO API это chainId=99901, при этом поле chain бывает null)
    chain_id_raw = msg.get("chainId") or msg.get("networkId")
    chain_name = str(msg.get("chain") or "").strip().lower()
    is_elysium = (str(chain_id_raw or "") == str(ELYSIUM_CHAIN_ID)) or (chain_name == "elysium")
    if not is_elysium:
        return None

    token_addr = str(msg.get("tokenAddress") or "").strip().lower()
    if not (token_addr.startswith("0x") and len(token_addr) == 42):
        return None

    trader = str(msg.get("trader") or "").strip().lstrip("@")
    if not trader:
        return None

    # Защита от слишком старых событий при реконнекте
    ts_raw = msg.get("ts")
    if ts_raw:
        try:
            ts_sec = float(ts_raw) / 1000.0 if float(ts_raw) > 1e12 else float(ts_raw)
            if abs(time.time() - ts_sec) > max_age_sec:
                return None
        except Exception:
            pass

    event_id = str(msg.get("eventId") or msg.get("id") or f"{alert_type}:{trader.lower()}:{token_addr}:{ts_raw or int(time.time())}")
    usd_val = 0.0
    for k in ("usdValue", "positionValueUsd"):
        v = msg.get(k)
        if v is not None:
            try:
                f = float(v)
                if f > usd_val:
                    usd_val = f
            except Exception:
                pass

    raw_text = str(msg.get("text") or ((msg.get("raw") or {}).get("text") if isinstance(msg.get("raw"), dict) else "") or "")
    thesis_txt = clean_thesis_text(raw_text) if alert_type == "thesis" else ""
    if alert_type == "thesis" and len(thesis_txt) < 3:
        return None

    return {
        "event_id": event_id,
        "alert_type": alert_type,
        "trader": trader,
        "user_id": str(msg.get("userId") or ""),
        "token": str(msg.get("token") or "TOKEN").strip().lstrip("$"),
        "token_address": token_addr,
        "usd_value": usd_val,
        "thesis_text": thesis_txt,
        "raw_text": raw_text,
    }


async def run_fomo_ws_loop(
    api_key: str,
    stop_event: asyncio.Event,
    on_event: Callable[[dict[str, Any]], Awaitable[None]],
) -> None:
    """
    0-кредитный живой WebSocket-клиент FOMO (/ws/alerts):
    ловит в реальном времени тезисы (thesis) и крупные покупки (buy) на Elysium,
    автоматически переподключается при обрывах без блокировки основного RPC-цикла.
    """
    if not api_key:
        logger.info("FOMO WS пропущен: не задан FOMO_API_KEY")
        return

    url = f"{FOMO_WS_ALERTS_URL}?key={api_key}"
    backoff = 3.0

    while not stop_event.is_set():
        try:
            async with websockets.connect(
                url,
                open_timeout=15,
                ping_interval=25,
                ping_timeout=15,
                close_timeout=5,
                max_size=1_048_576,
            ) as ws:
                logger.info("⚡ Подключён живой 0-кредитный FOMO WS (/ws/alerts, фильтр Elysium 99901)")
                backoff = 3.0
                while not stop_event.is_set():
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=30.0)
                    except asyncio.TimeoutError:
                        continue
                    if not raw:
                        continue
                    try:
                        payload = json.loads(raw)
                    except Exception:
                        continue
                    ev = parse_elysium_ws_alert(payload)
                    if ev is not None:
                        asyncio.create_task(on_event(ev))
        except asyncio.CancelledError:
            break
        except Exception as exc:
            if stop_event.is_set():
                break
            logger.debug("FOMO WS переподключение через %.0fс (%s)", backoff, exc)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(60.0, backoff * 1.8)

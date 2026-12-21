from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import websockets

from fomo_tracker import is_ignored_token

logger = logging.getLogger("dexscreener-bot")

FOMO_WS_ALERTS_URL = "wss://api.fomoapi.io/ws/alerts"
ELYSIUM_CHAIN_ID = 99901
SOLANA_CHAIN_IDS = {101, 501, 900, 1399811149}
EVM_MULTICHAIN_IDS = {8453: "base", 1: "ethereum", 56: "bsc"}
EVM_MULTICHAIN_NAMES = {
    "base": "base",
    "ethereum": "ethereum",
    "eth": "ethereum",
    "bsc": "bsc",
    "bnb": "bsc",
}
MULTICHAIN_IGNORED_SYMBOLS = {
    "ETH",
    "WETH",
    "USDC",
    "USDT",
    "DAI",
    "USDBC",
    "WBTC",
    "CBBTC",
    "BNB",
    "WBNB",
    "SOL",
    "WSOL",
    "USD1",
    "USDE",
    "SUSDE",
    "STETH",
    "WSTETH",
    "CBETH",
}

_SOLANA_MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")

SOLANA_IGNORED_MINTS = {
    "So11111111111111111111111111111111111111112",   # WSOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
    "USD1ttGY1N17NEEHLmELoaybftRBUSErhqYiQzvEmuB",   # USD1
    "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN",   # JUP
    "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So",   # mSOL
    "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn",  # JitoSOL
    "bSo13r4TkiE4KumL71LsHTPpL2euBYLFx6h9HP3piy1",   # bSOL
    "27G8MtK7VtTcCHkpASjSDdkWWYfoqT6ggEuKidVJidD4",  # JLP
    "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh",  # wBTC
    "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs",  # wETH
}

_THESIS_PREFIX_RE = re.compile(
    r"^[^\n:]{1,60}\bposted\s+a\s+thesis\s+on\s+\$?[A-Za-z0-9_.\-]{1,24}\s*:\s*",
    re.IGNORECASE,
)
_KEY_QS_RE = re.compile(r"([?&](?:key|api_key|token)=)[^&\s'\"]+", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE)


def _redact_secret(text: Any, secret: str = "") -> str:
    """Скрывает FOMO_API_KEY / query-параметры key=... перед записью в публичные логи."""
    s = str(text or "")
    if secret:
        s = s.replace(secret, "***")
    s = _KEY_QS_RE.sub(r"\1***", s)
    s = _BEARER_RE.sub(r"\1***", s)
    return s


def clean_thesis_text(raw_text: str, max_len: int = 900) -> str:
    """Убирает префикс 'user posted a thesis on $SYM: ', сохраняет абзацы и не обрезает текст на полуслове."""
    txt = str(raw_text or "").strip()
    if not txt:
        return ""
    txt = _THESIS_PREFIX_RE.sub("", txt).strip()
    txt = txt.replace("\r\n", "\n").replace("\r", "\n")
    cleaned_lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in txt.split("\n")]
    txt = "\n".join(cleaned_lines)
    txt = re.sub(r"\n{3,}", "\n\n", txt).strip()
    if len(txt) > max_len:
        window = txt[:max_len]
        min_cut = min(650, max_len - 50)
        cut = -1
        for sep in ("\n\n", "\n", ". ", "! ", "? "):
            idx = window.rfind(sep)
            if idx >= min_cut:
                cut = idx + (1 if sep in (". ", "! ", "? ") else 0)
                break
        if cut < 0:
            sp = window.rfind(" ")
            cut = sp if sp >= min_cut else max_len
        txt = window[:cut].rstrip(" ,;:-") + "…"
    return txt


def _parse_chain_id(raw: Any) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw) if raw.is_integer() else None
    s = str(raw).strip().lower()
    if not s:
        return None
    try:
        if s.startswith("0x"):
            return int(s, 16)
        if "." in s:
            f = float(s)
            return int(f) if f.is_integer() else None
        return int(s, 10)
    except ValueError:
        return None


def _parse_ws_ts(msg: dict[str, Any]) -> float | None:
    """Парсит timestamp из unix s/ms/us или ISO-8601 строки (ts / timestamp / createdAt)."""
    for key in ("ts", "timestamp", "createdAt"):
        raw = msg.get(key)
        if raw is None or raw == "":
            continue
        if isinstance(raw, (int, float)):
            val = float(raw)
        else:
            s = str(raw).strip()
            if not s:
                continue
            try:
                val = float(s)
            except ValueError:
                try:
                    iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
                    dt = datetime.fromisoformat(iso)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    val = dt.timestamp()
                except Exception:
                    continue
        if val <= 0:
            continue
        if val > 1e15:
            val /= 1_000_000.0
        elif val > 1e12:
            val /= 1000.0
        return val
    return None


def _safe_pos_float(val: Any) -> float:
    if val is None or val == "":
        return 0.0
    try:
        f = float(val)
        return f if f > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def parse_fomo_ws_alert(
    msg: dict[str, Any],
    max_age_sec: float = 600.0,
    max_replay_age_sec: float = 180.0,
) -> dict[str, Any] | None:
    """
    Нормализует событие из FOMO WS /ws/alerts для сетей Elysium (chainId=99901) и Solana (chain=solana).
    Пропускает свежий replay (<180с с валидными ts+eventId) для защиты от потерь при реконнекте,
    отсекая старый исторический replay, стейблы/инфра-токены и чужие сети.
    """
    if not isinstance(msg, dict):
        return None
    if msg.get("type") != "alert":
        return None

    alert_type = str(msg.get("alertType") or "").strip().lower()

    chain_id_raw = msg.get("chainId")
    if chain_id_raw is None:
        chain_id_raw = msg.get("networkId")
    parsed_cid = _parse_chain_id(chain_id_raw)
    chain_name = str(msg.get("chain") or "").strip().lower()

    chain: str = ""
    if chain_name in ("solana", "sol") or (parsed_cid in SOLANA_CHAIN_IDS):
        chain = "solana"
    elif parsed_cid in EVM_MULTICHAIN_IDS:
        chain = EVM_MULTICHAIN_IDS[parsed_cid]
    elif chain_name in EVM_MULTICHAIN_NAMES:
        chain = EVM_MULTICHAIN_NAMES[chain_name]
    elif chain_id_raw is not None:
        if parsed_cid == ELYSIUM_CHAIN_ID:
            chain = "elysium"
    elif chain_name == "elysium":
        chain = "elysium"

    if not chain:
        return None

    if chain == "elysium":
        if alert_type not in ("thesis", "buy"):
            return None
        token_addr = str(msg.get("tokenAddress") or "").strip().lower()
        if not (token_addr.startswith("0x") and len(token_addr) == 42):
            return None
    elif chain in ("base", "ethereum", "bsc"):
        if alert_type not in ("buy", "sell", "thesis"):
            return None
        token_addr = str(msg.get("tokenAddress") or "").strip().lower()
        if not (token_addr.startswith("0x") and len(token_addr) == 42):
            return None
    else:
        if alert_type not in ("buy", "sell", "thesis"):
            return None
        token_addr = str(msg.get("tokenAddress") or "").strip()
        if token_addr.startswith("0x") or not _SOLANA_MINT_RE.match(token_addr):
            return None
        if token_addr in SOLANA_IGNORED_MINTS:
            return None

    token_sym = str(msg.get("token") or "TOKEN").strip().lstrip("$")
    if chain in ("base", "ethereum", "bsc") and token_sym.upper() in MULTICHAIN_IGNORED_SYMBOLS:
        return None
    if is_ignored_token(token_addr, token_sym):
        return None

    trader = str(msg.get("trader") or "").strip().lstrip("@")
    if not trader:
        return None

    now_ts = time.time()
    ts_sec = _parse_ws_ts(msg)
    raw_event_id = str(msg.get("eventId") or msg.get("id") or "").strip()

    is_replay = (
        msg.get("replay") is True
        or str(msg.get("replay") or "").strip().lower() == "true"
        or msg.get("isReplay") is True
    )
    if is_replay:
        # Свежий replay (<180с с явными ts + eventId) пропускаем, чтобы не терять события при реконнекте/смене
        if not raw_event_id or ts_sec is None:
            return None
        age_sec = now_ts - ts_sec
        if age_sec < -30.0 or age_sec > max_replay_age_sec:
            return None
    elif ts_sec is not None and abs(now_ts - ts_sec) > max_age_sec:
        return None

    if raw_event_id:
        event_id = raw_event_id
    else:
        ts_bucket = int(ts_sec) if ts_sec is not None else (int(now_ts) // 30)
        event_id = f"{chain}:{alert_type}:{trader.lower()}:{token_addr}:{ts_bucket}"

    # Для buy/sell берём строго размер сделки (usdValue), не раздувая его общим размером сумки positionValueUsd!
    if alert_type == "buy":
        usd_val = 0.0
        for k in ("usdValue", "amountUsd", "buyUsd", "valueUsd"):
            f = _safe_pos_float(msg.get(k))
            if f > 0:
                usd_val = f
                break
    elif alert_type == "sell":
        usd_val = 0.0
        for k in ("usdValue", "amountUsd", "sellUsd", "valueUsd"):
            f = _safe_pos_float(msg.get(k))
            if f > 0:
                usd_val = f
                break
    else:
        usd_val = max(
            _safe_pos_float(msg.get("usdValue")),
            _safe_pos_float(msg.get("positionValueUsd")),
        )

    raw_obj = msg.get("raw") if isinstance(msg.get("raw"), dict) else {}
    raw_text = str(msg.get("text") or raw_obj.get("text") or "")
    thesis_txt = ""
    if alert_type == "thesis":
        best_cand = ""
        for src_d in (msg, raw_obj):
            for field_k in ("thesis", "fullText", "content", "body", "text", "message"):
                cand_raw = src_d.get(field_k)
                if not isinstance(cand_raw, str) or not cand_raw.strip():
                    continue
                cand_clean = clean_thesis_text(cand_raw)
                if len(cand_clean) > len(best_cand):
                    best_cand = cand_clean
                    raw_text = cand_raw
        thesis_txt = best_cand
        if len(thesis_txt) < 3:
            return None

    return {
        "chain": chain,
        "event_id": event_id,
        "alert_type": alert_type,
        "trader": trader,
        "user_id": str(msg.get("userId") or ""),
        "token": token_sym or "TOKEN",
        "token_address": token_addr,
        "usd_value": usd_val,
        "thesis_text": thesis_txt,
        "raw_text": raw_text,
        "source": "fomo_ws",
    }


def parse_elysium_ws_alert(
    msg: dict[str, Any],
    max_age_sec: float = 600.0,
    max_replay_age_sec: float = 180.0,
) -> dict[str, Any] | None:
    """Обратная совместимость: парсит строго Elysium-события из FOMO WS."""
    ev = parse_fomo_ws_alert(msg, max_age_sec=max_age_sec, max_replay_age_sec=max_replay_age_sec)
    return ev if (ev is not None and ev.get("chain") == "elysium") else None


def _is_auth_or_quota_error(exc: Exception) -> bool:
    code = getattr(exc, "status_code", None)
    if code is None:
        resp = getattr(exc, "response", None)
        code = getattr(resp, "status_code", None)
    if code in (401, 402, 403):
        return True
    s = str(exc)
    return any(tok in s for tok in ("HTTP 401", "HTTP 402", "HTTP 403", " 401", " 402", " 403"))


async def run_fomo_ws_loop(
    api_key: str,
    stop_event: asyncio.Event,
    on_event: Callable[[dict[str, Any]], Awaitable[None]],
    on_health: Callable[[str, bool, str, float | None], None] | None = None,
) -> None:
    """
    0-кредитный живой WebSocket-клиент FOMO (/ws/alerts):
    ловит в реальном времени тезисы (thesis) и крупные покупки (buy) на Elysium,
    автоматически переподключается с jitter/бэкоффом, скрывает ключ в логах и корректно завершает задачи.
    """
    if not api_key:
        logger.info("FOMO WS пропущен: не задан FOMO_API_KEY")
        return

    url = f"{FOMO_WS_ALERTS_URL}?key={api_key}"
    backoff = 3.0
    consecutive_errors = 0
    inflight_tasks: set[asyncio.Task[Any]] = set()
    event_sem = asyncio.Semaphore(8)

    async def _run_event(ev: dict[str, Any]) -> None:
        async with event_sem:
            try:
                await on_event(ev)
            except Exception as exc:
                logger.warning("FOMO WS обработчик события упал: %s", _redact_secret(exc, api_key))

    try:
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
                    logger.info("⚡ Подключён живой 0-кредитный FOMO WS (/ws/alerts, Elysium + Solana + Base/ETH/BSC)")
                    if on_health is not None:
                        on_health("fomo_ws", True, "", None)
                    backoff = 3.0
                    consecutive_errors = 0
                    while not stop_event.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                        except asyncio.TimeoutError:
                            continue
                        if not raw:
                            continue
                        try:
                            payload = json.loads(raw)
                        except Exception:
                            continue
                        items = payload if isinstance(payload, list) else [payload]
                        for item in items:
                            if not isinstance(item, dict):
                                continue
                            if item.get("type") == "heartbeat":
                                if on_health is not None:
                                    quiet_s = _safe_pos_float(item.get("quietSeconds"))
                                    on_health("fomo_ws", True, "", quiet_s)
                                continue
                            is_rep_item = (
                                item.get("replay") is True
                                or str(item.get("replay") or "").strip().lower() == "true"
                                or item.get("isReplay") is True
                            )
                            if item.get("type") == "alert" and not is_rep_item and on_health is not None:
                                on_health("fomo_ws", True, "", 0.0)
                            ev = parse_fomo_ws_alert(item)
                            if ev is not None:
                                task = asyncio.create_task(_run_event(ev))
                                inflight_tasks.add(task)
                                task.add_done_callback(inflight_tasks.discard)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if stop_event.is_set():
                    break
                consecutive_errors += 1
                safe_exc = _redact_secret(exc, api_key)
                if on_health is not None:
                    on_health("fomo_ws", False, str(safe_exc)[:120], None)
                if _is_auth_or_quota_error(exc):
                    wait_s = min(1800.0, 600.0 * consecutive_errors) * random.uniform(0.9, 1.1)
                    logger.warning(
                        "FOMO WS auth/quota ошибка (%s) — длинная пауза %.0fс",
                        safe_exc,
                        wait_s,
                    )
                else:
                    wait_s = backoff * random.uniform(0.85, 1.15)
                    logger.warning(
                        "FOMO WS отключён (#%d, повтор через %.0fс): %s",
                        consecutive_errors,
                        wait_s,
                        safe_exc,
                    )
                    backoff = min(60.0, backoff * 1.8)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=wait_s)
                except asyncio.TimeoutError:
                    pass
    finally:
        if inflight_tasks:
            done, pending = await asyncio.wait(list(inflight_tasks), timeout=5.0)
            for p in pending:
                p.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

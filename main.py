from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import html
import json
import logging
import math
import os
import re
import signal
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from alpha_hunter import AlphaHunter
from chart_renderer import (
    fetch_elysium_ohlcv,
    render_digest_card_png,
    render_token_chart_png,
)
from cloud_bridge import CloudBridge, build_full_sync_payload
from config import Config
from elysium_explorer import detect_elysium_bundles, fetch_elysium_deep_snapshot
from fomo_tracker import (
    ElysiumFomoRadar,
    FomoDirectory,
    MUTED_SOLO_TRADERS,
    VIP_FOMO_TRADERS,
    check_elysium_v4_lp_trap,
    explorer_address_url,
    explorer_tx_url,
    is_ignored_token,
)
from fomo_ws import run_fomo_ws_loop
from group_ui import DEFAULT_EMOJI_FALLBACKS, GroupUIConfig
from trader_stats import TraderStatsEngine

# Подключаем встроенный ончейн-скилл launch-check (Gkisokay/crypto-skills)
LAUNCH_CHECK_DIR = Path(__file__).resolve().parent / "launch_check_pkg"
if LAUNCH_CHECK_DIR.exists() and str(LAUNCH_CHECK_DIR) not in sys.path:
    sys.path.insert(0, str(LAUNCH_CHECK_DIR))

LAUNCH_CHECK_SUPPORTED_CHAINS = {
    "elysium",
    "ethereum",
    "base",
    "bsc",
    "robinhood",
    "hyperevm",
    "solana",
}
_LAUNCH_CHECK_SEMAPHORE = asyncio.Semaphore(2)
_LAUNCH_CHECK_CACHE: dict[str, tuple[float, str]] = {}
_LAUNCH_CHECK_IN_FLIGHT: dict[str, asyncio.Task[Any]] = {}
_AUTO_AI_SUMMARY_SENT: set[str] = set()
_LAST_MILESTONE_CHECK_MONO: float = 0.0
_LAST_ALPHA_SCAN_MONO: float = 0.0
_ALERT_HTML_CACHE: dict[tuple[str, int], str] = {}
_ALERT_RENDERED_TEXT_CACHE: dict[tuple[str, int], str] = {}
_ALERT_TAB_CACHE: dict[tuple[str, int], str] = {}
_ALERT_MARKUP_CACHE: dict[tuple[str, int], dict[str, Any]] = {}
_ALERT_IS_PHOTO_CACHE: dict[tuple[str, int], bool] = {}
_ALERT_META_CACHE: dict[tuple[str, int], dict[str, Any]] = {}
_MSG_LOCKS: dict[tuple[str, int], asyncio.Lock] = {}
_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()
_SNAP_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_FOMO_DIR: FomoDirectory | None = None
_FOMO_RADAR: ElysiumFomoRadar | None = None
_ALPHA_HUNTER: AlphaHunter | None = None
_TRADER_STATS: TraderStatsEngine | None = None
_GROUP_UI: GroupUIConfig | None = None
_CLOUD_BRIDGE: CloudBridge | None = None

# Адаптивные tgmacicons IDs для нативных кнопок Telegram Bot API 9.4
BTN_ICON_REFRESH = "5258420634785947640"
BTN_ICON_CHART = "5258391025281408576"
BTN_ICON_HOLDERS = "5258513401784573443"
BTN_ICON_FLOW = "5258152182150077732"
BTN_ICON_BACK = "5258236805890710909"
BTN_ICON_MUTE = "5258267368877989660"
BTN_ICON_CROSS = "5258226313285607065"

# Фирменный премиум-пак HEX // 00 (hex00_ui_by_testingtest_3212bot): полоска Buy/Sell и бейджи [S]/[A]/[B]
BAR_G_L = "5239977946432710901"
BAR_G_M = "5237990832568578422"
BAR_G_R = "5238125862045396953"
BAR_R_L = "5240108264330407048"
BAR_R_M = "5240406609938655442"
BAR_R_R = "5240128665425064630"
TIER_EMOJI_MAP: dict[str, tuple[str, str]] = {
    "S": ("5237896510791789835", "🥇"),
    "A": ("5240147528921425814", "🟢"),
    "B": ("5238118620730534863", "⚪"),
}

_BOT_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
_KEY_PARAM_RE = re.compile(r"([?&](?:key|api_key|apikey|token)=)[^&\s'\"]+", re.IGNORECASE)


def _redact_secrets(text: Any) -> str:
    """Скрывает Telegram bot token и query-ключи перед записью в логи."""
    s = _BOT_TOKEN_RE.sub("bot<REDACTED>", str(text or ""))
    return _KEY_PARAM_RE.sub(r"\1<REDACTED>", s)


def _spawn_bg(coro: Any) -> asyncio.Task[Any]:
    """Запускает фоновую задачу с сильной ссылкой (защита от GC в Python 3.11+)."""
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


def _get_msg_lock(chat_id: str, message_id: int) -> asyncio.Lock:
    """Возвращает per-message Lock для сериализации правок и нажатий кнопок."""
    key = (str(chat_id), int(message_id))
    lock = _MSG_LOCKS.get(key)
    if lock is None:
        if len(_MSG_LOCKS) > 500:
            for old_k in list(_MSG_LOCKS.keys())[:200]:
                old_l = _MSG_LOCKS.get(old_k)
                if old_l and not old_l.locked():
                    _MSG_LOCKS.pop(old_k, None)
        lock = asyncio.Lock()
        _MSG_LOCKS[key] = lock
    return lock


def _prune_lru(d: dict[Any, Any], max_size: int = 400, drop: int = 100) -> None:
    if len(d) > max_size:
        for old_key in list(d.keys())[:drop]:
            d.pop(old_key, None)


def _cache_alert_html(
    chat_id: str,
    message_id: int,
    html_text: str | None = None,
    reply_markup: dict[str, Any] | None = None,
    is_photo: bool | None = None,
    rendered_text: str | None = None,
    active_tab: str | None = None,
    meta: dict[str, Any] | None = None,
) -> None:
    """
    Хранит канонический необрезанный HTML вкладки [Обзор] отдельно от временного рендера [Холдеры]/[Поток],
    чтобы переключение вкладок никогда не стирало ИИ-сводку, CA и кнопки.
    """
    key = (str(chat_id), int(message_id))
    if html_text is not None:
        _ALERT_HTML_CACHE.pop(key, None)
        _ALERT_HTML_CACHE[key] = html_text
        _prune_lru(_ALERT_HTML_CACHE)
    if rendered_text is not None:
        _ALERT_RENDERED_TEXT_CACHE.pop(key, None)
        _ALERT_RENDERED_TEXT_CACHE[key] = rendered_text
        _prune_lru(_ALERT_RENDERED_TEXT_CACHE)
    if active_tab is not None:
        _ALERT_TAB_CACHE.pop(key, None)
        _ALERT_TAB_CACHE[key] = active_tab
        _prune_lru(_ALERT_TAB_CACHE)
    if isinstance(reply_markup, dict):
        _ALERT_MARKUP_CACHE.pop(key, None)
        _ALERT_MARKUP_CACHE[key] = reply_markup
        _prune_lru(_ALERT_MARKUP_CACHE)
    if is_photo is not None:
        _ALERT_IS_PHOTO_CACHE.pop(key, None)
        _ALERT_IS_PHOTO_CACHE[key] = bool(is_photo)
        _prune_lru(_ALERT_IS_PHOTO_CACHE)
    if isinstance(meta, dict):
        cur_meta = dict(_ALERT_META_CACHE.get(key) or {})
        cur_meta.update(meta)
        _ALERT_META_CACHE.pop(key, None)
        _ALERT_META_CACHE[key] = cur_meta
        _prune_lru(_ALERT_META_CACHE)
    if _FOMO_RADAR is not None:
        persist_html = html_text if html_text is not None else _ALERT_HTML_CACHE.get(key)
        if persist_html is not None:
            _FOMO_RADAR.cache_alert_html(
                str(chat_id),
                int(message_id),
                persist_html,
                reply_markup if isinstance(reply_markup, dict) else _ALERT_MARKUP_CACHE.get(key),
                is_photo=is_photo if is_photo is not None else _ALERT_IS_PHOTO_CACHE.get(key),
            )


def _get_cached_alert_html(chat_id: str, message_id: int) -> str | None:
    key = (str(chat_id), int(message_id))
    cached = _ALERT_HTML_CACHE.get(key)
    if cached:
        return cached
    if _FOMO_RADAR is not None:
        persisted = _FOMO_RADAR.get_cached_alert_html(str(chat_id), int(message_id))
        if persisted:
            _ALERT_HTML_CACHE[key] = persisted
            return persisted
    return None


def _get_cached_alert_markup(chat_id: str, message_id: int) -> dict[str, Any] | None:
    key = (str(chat_id), int(message_id))
    cached = _ALERT_MARKUP_CACHE.get(key)
    if cached:
        return cached
    if _FOMO_RADAR is not None:
        persisted = _FOMO_RADAR.get_cached_alert_markup(str(chat_id), int(message_id))
        if persisted:
            _ALERT_MARKUP_CACHE[key] = persisted
            return persisted
    return None


def _is_cached_alert_photo(chat_id: str, message_id: int) -> bool:
    key = (str(chat_id), int(message_id))
    if key in _ALERT_IS_PHOTO_CACHE:
        return _ALERT_IS_PHOTO_CACHE[key]
    if _FOMO_RADAR is not None:
        return _FOMO_RADAR.is_cached_alert_photo(str(chat_id), int(message_id))
    return False


def _get_active_tab(
    chat_id: str,
    message_id: int,
    markup: dict[str, Any] | None = None,
    html_text: str | None = None,
) -> str:
    """Определяет текущую открытую вкладку карточки: 'overview' | 'holders' | 'flow'."""
    key = (str(chat_id), int(message_id))
    cached_tab = _ALERT_TAB_CACHE.get(key)
    if cached_tab in ("overview", "holders", "flow"):
        return cached_tab
    mk = markup if isinstance(markup, dict) else _get_cached_alert_markup(chat_id, message_id)
    if isinstance(mk, dict):
        kb = mk.get("inline_keyboard") or []
        if len(kb) >= 2 and len(kb[1]) >= 2:
            cb1 = str((kb[1][1] or {}).get("callback_data") or "")
            if cb1.startswith("flw:"):
                return "holders"
            if cb1.startswith("ref:"):
                return "flow"
            if cb1.startswith("hld:"):
                return "overview"
    h = html_text if html_text is not None else (_get_cached_alert_html(chat_id, message_id) or "")
    if "ХОЛДЕРЫ ·" in h:
        return "holders"
    if "ПОТОК FOMO" in h:
        return "flow"
    return "overview"


def _ui_emoji(slot: str) -> str:
    if _GROUP_UI is not None:
        return _GROUP_UI.emoji(slot)
    return DEFAULT_EMOJI_FALLBACKS.get(slot, "🔥")


def _fomo_token_url(chain_id: str, address: str) -> str:
    if _GROUP_UI is not None:
        return _GROUP_UI.fomo_token_url(chain_id, address)
    return f"https://fomo.family/tokens/{chain_id}/{address}"


def _fomo_profile_url(handle: str) -> str:
    # Если кошелёк из внешней CT-базы (userId=None, как @game_for_one), ведём сразу на X/Twitter вместо пустой страницы FOMO
    if _FOMO_DIR is not None:
        item = _FOMO_DIR.by_handle.get(handle.strip().lower().lstrip("@"))
        if item is not None and not item.get("userId"):
            return f"https://x.com/{handle.strip().lstrip('@')}"
    if _GROUP_UI is not None:
        return _GROUP_UI.fomo_profile_url(handle)
    return f"https://fomo.family/profile/{handle}"


def _extract_custom_emoji(text: str, entities: list[dict[str, Any]]) -> tuple[str, str] | None:
    """Извлекает (custom_emoji_id, fallback_char) из entities сообщения Telegram (UTF-16 offsets)."""
    utf16 = text.encode("utf-16-le")
    for ent in entities:
        if ent.get("type") == "custom_emoji" and ent.get("custom_emoji_id"):
            cid = str(ent["custom_emoji_id"])
            off = int(ent.get("offset") or 0) * 2
            length = int(ent.get("length") or 0) * 2
            try:
                fb = utf16[off : off + length].decode("utf-16-le").strip()
            except Exception:
                fb = ""
            return cid, fb
    return None

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("dexscreener-bot")
logging.getLogger("httpx").setLevel(logging.WARNING)

DEX_TOKENS_URL = "https://api.dexscreener.com/latest/dex/tokens/{address}"

RISK_MANAGER_SYSTEM_PROMPT = (
    "Ты — сухой крипто-аналитик терминала. Твоя задача — выдать ОДНО-ДВА ультракоротких предложения по сути проекта (до 200 символов всего).\n"
    "СТРОГИЕ ПРАВИЛА:\n"
    "- НИКАКОГО FUD, оценок, воды, списков «1. / 2.» и markdown-звёздочек **.\n"
    "- НЕ пересказывай MCap, Liq, возраст пары, средний чек или Vol — они уже показаны в карточке выше.\n"
    "- НЕ упоминай отсутствие Telegram или сайта.\n"
    "- Если у токена НЕТ сайта, НЕТ X/Twitter, НЕТ описания и НЕТ жёсткой аномалии (Vol/Liq > 25x и avg < $10) — ответь РОВНО одним словом: SKIP\n"
    "- Иначе напиши 1–2 сухих предложения: суть проекта/мема + 1 главный факт (возраст домена / CA в био X / просмотры твита)."
)


class BotRuntimeStats:
    """Счётчики работы бота для удалённой проверки с телефона через /status."""

    def __init__(self) -> None:
        self.started_at: float = time.time()
        self.cycles: int = 0
        self.alerts_sent: int = 0
        self.paused: bool = False
        self.last_model_used: str = "-"


def format_usd(value: float | None) -> str:
    if value is None:
        return "N/A"
    v = float(value)
    if not math.isfinite(v):
        return "N/A"
    sign = "-" if v < 0 else ""
    av = abs(v)
    if av >= 1_000_000_000:
        return f"{sign}${av / 1_000_000_000:.2f}B"
    if av >= 1_000_000:
        return f"{sign}${av / 1_000_000:.2f}M"
    if av >= 1_000:
        return f"{sign}${av / 1_000:.1f}K"
    return f"{sign}${av:.0f}"


def format_pct(value: float | None) -> str:
    if value is None:
        return "0.0%"
    v = float(value)
    if not math.isfinite(v):
        return "0.0%"
    sign = "+" if v > 0 else ""
    return f"{sign}{v:.1f}%"


def format_uptime(seconds: float) -> str:
    sec = int(max(0, seconds))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    if days > 0:
        return f"{days}д {hours}ч {mins}м"
    if hours > 0:
        return f"{hours}ч {mins}м"
    return f"{mins}м"


def format_age(age_minutes: float | None) -> str:
    """Форматирует возраст пары читаемо: до 2ч в минутах, до 48ч в часах, старше — в днях."""
    if age_minutes is None:
        return "?"
    m = max(0.0, float(age_minutes))
    if m < 120.0:
        return f"{m:.0f}м"
    hours = m / 60.0
    if hours < 48.0:
        return f"{hours:.1f}ч"
    days = hours / 24.0
    return f"{days:.1f}д" if days < 10.0 else f"{days:.0f}д"


def _ru_plural(n: int | float | str, one: str, few: str, many: str) -> str:
    """Корректное русское склонение для чисел и компактных строк ('1.2K')."""
    if isinstance(n, str):
        s = n.strip()
        if not s.lstrip("-").isdigit():
            return f"{s} {many}"
        k = abs(int(s))
        lbl = s
    else:
        k = abs(int(n))
        lbl = str(int(n))
    if 11 <= (k % 100) <= 14:
        return f"{lbl} {many}"
    last = k % 10
    if last == 1:
        return f"{lbl} {one}"
    if last in (2, 3, 4):
        return f"{lbl} {few}"
    return f"{lbl} {many}"


def _ru_whales(n: int) -> str:
    """Корректное склонение: 2 кита, 5 китов, 10 китов."""
    return _ru_plural(n, "кит", "кита", "китов")


def extract_links(profile: dict[str, Any], pair: dict[str, Any]) -> dict[str, str]:
    """Извлекает ссылки на сайт, Twitter/X и Telegram из профиля и данных пары."""
    result: dict[str, str] = {}

    for link in profile.get("links") or []:
        if not isinstance(link, dict):
            continue
        url = str(link.get("url") or "").strip()
        if not url:
            continue
        ltype = str(link.get("type") or "").lower()
        label = str(link.get("label") or "").lower()

        if ltype == "twitter" or "x.com" in url.lower() or "twitter.com" in url.lower():
            result.setdefault("twitter", url)
        elif ltype == "telegram" or "t.me/" in url.lower():
            result.setdefault("telegram", url)
        elif label == "website" or (not ltype and url.startswith("http")):
            result.setdefault("website", url)

    info = pair.get("info") or {}
    for web in info.get("websites") or []:
        if isinstance(web, dict) and web.get("url"):
            result.setdefault("website", str(web["url"]).strip())

    for soc in info.get("socials") or []:
        if not isinstance(soc, dict) or not soc.get("url"):
            continue
        url = str(soc["url"]).strip()
        stype = str(soc.get("type") or "").lower()
        if stype == "twitter":
            result.setdefault("twitter", url)
        elif stype == "telegram":
            result.setdefault("telegram", url)

    return result


async def request_json_safe(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: float = 10.0,
    max_retries: int = 2,
    ignore_not_modified: bool = False,
) -> Any | None:
    """Выполняет HTTP-запрос с обработкой таймаутов, 5xx, 429 Rate Limit и редактированием секретов в логах."""
    safe_url = _redact_secrets(url)
    for attempt in range(1, max_retries + 2):
        try:
            resp = await client.request(
                method,
                url,
                headers=headers,
                json=json_body,
                timeout=timeout,
            )
            if resp.status_code == 429:
                retry_after = float(resp.headers.get("Retry-After", 4 * attempt))
                logger.warning(
                    "Rate limit (429) на %s. Пауза %.1f сек (попытка %d/%d)...",
                    safe_url,
                    retry_after,
                    attempt,
                    max_retries + 1,
                )
                await asyncio.sleep(min(retry_after, 25.0))
                continue

            if resp.status_code >= 500:
                logger.warning(
                    "Ошибка сервера %d на %s (попытка %d/%d)",
                    resp.status_code,
                    safe_url,
                    attempt,
                    max_retries + 1,
                )
                await asyncio.sleep(2 * attempt)
                continue

            if resp.status_code == 400 and ignore_not_modified:
                if "message is not modified" in (resp.text or "").lower():
                    logger.debug("Telegram 400 message is not modified на %s (no-op)", safe_url)
                    return {"ok": True, "not_modified": True}

            resp.raise_for_status()
            return resp.json()

        except httpx.TimeoutException:
            logger.warning("Таймаут запроса к %s (попытка %d/%d)", safe_url, attempt, max_retries + 1)
        except httpx.HTTPStatusError as exc:
            body_preview = _redact_secrets(exc.response.text[:200]) if exc.response else ""
            logger.error("HTTP ошибка %s для %s: %s", exc.response.status_code, safe_url, body_preview)
            return None
        except httpx.RequestError as exc:
            logger.warning("Сетевая ошибка при запросе к %s: %s", safe_url, _redact_secrets(exc))
        except ValueError as exc:
            logger.error("Некорректный JSON от %s: %s", safe_url, _redact_secrets(exc))
            return None

        if attempt <= max_retries:
            await asyncio.sleep(1.5 * attempt)

    return None


async def inspect_website_and_larp(
    client: httpx.AsyncClient,
    url: str,
    token_address: str,
    symbol: str,
    name: str,
) -> tuple[str, str]:
    """
    Скачивает сайт (таймаут 5 сек), вытаскивает чистый текст до 2000 символов
    и проводит анти-LARP проверку (упомянут ли на сайте контракт или тикер токена).
    """
    try:
        resp = await client.get(
            url,
            timeout=5.0,
            follow_redirects=True,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                )
            },
        )
        if resp.status_code == 429:
            return "Не удалось проверить сайт (Cloudflare / Rate Limit 429).", "не удалось проверить"
        if resp.status_code >= 400:
            return f"Сайт вернул ошибку HTTP {resp.status_code}.", f"ошибка HTTP {resp.status_code}"

        raw_html = resp.text
        raw_lower = raw_html.lower()

        has_ca = token_address.lower() in raw_lower or token_address[:10].lower() in raw_lower
        has_symbol = bool(symbol) and symbol.lower() in raw_lower
        has_name = bool(name) and len(name) >= 4 and name.lower() in raw_lower

        soup = BeautifulSoup(raw_html, "html.parser")
        for tag in soup(["script", "style", "noscript", "svg"]):
            tag.decompose()

        raw_text = soup.get_text(separator=" ", strip=True)
        clean_text = re.sub(r"\s+", " ", raw_text).strip()

        is_js_spa = (
            len(clean_text) < 180
            or "__next_data__" in raw_lower
            or 'id="root"' in raw_lower
            or 'id="__next"' in raw_lower
            or 'id="app"' in raw_lower
        )

        larp_signals: list[str] = []
        if has_ca:
            larp_signals.append("точный контракт (CA) найден в HTML сайта ✅")
        elif is_js_spa:
            larp_signals.append(
                "сайт на JS-фреймворке (SPA/React/Next.js) — CA мог подгружаться через JS, проверить без браузера нельзя"
            )
        else:
            larp_signals.append("контракт (CA) не найден в статическом HTML сайта")

        if has_symbol or has_name:
            larp_signals.append("тикер/название упоминается на сайте")
        elif not is_js_spa:
            larp_signals.append("НИ тикера, НИ названия на статической странице нет (возможен LARP / чужой сайт!) 🚨")

        if not clean_text:
            return (
                "Текстовый слой пустой (JS-SPA сайт, контент рендерится в браузере).",
                "; ".join(larp_signals),
            )
        return clean_text[:2000], "; ".join(larp_signals)

    except httpx.TimeoutException:
        return "Не удалось загрузить сайт (таймаут 5 сек).", "таймаут сайта"
    except Exception as exc:
        return f"Не удалось проверить сайт ({type(exc).__name__}).", "ошибка соединения"


def format_compact_num(value: int | float | None) -> str:
    if value is None:
        return "0"
    v = float(value)
    if not math.isfinite(v):
        return "0"
    sign = "-" if v < 0 else ""
    av = abs(v)
    if av >= 1_000_000_000:
        return f"{sign}{av / 1_000_000_000:.1f}B"
    if av >= 1_000_000:
        return f"{sign}{av / 1_000_000:.1f}M"
    if av >= 1_000:
        return f"{sign}{av / 1_000:.1f}K"
    return f"{sign}{int(av)}"


async def fetch_twitter_info(
    client: httpx.AsyncClient,
    twitter_url: str,
    token_address: str,
) -> tuple[str | None, str]:
    """
    Бесплатно через api.fxtwitter.com вытягивает живые данные твита или X-профиля:
    - для твита (/status/ID): автор, подписчики, просмотры, лайки, возраст и текст твита;
    - для профиля (@handle): подписчики, посты и есть ли точный CA токена в био (анти-LARP).
    Возвращает (строка_для_ТГ_карточки_или_None, подробная_строка_для_AI).
    """
    if not twitter_url:
        return None, "нет ссылки на X/Twitter"

    # 1. Ссылка на конкретный твит (/username/status/12345)
    tweet_match = re.search(
        r"(?:x\.com|twitter\.com)/([A-Za-z0-9_]+)/status/(\d+)",
        twitter_url,
        re.IGNORECASE,
    )
    if tweet_match:
        handle, tweet_id_str = tweet_match.group(1), tweet_match.group(2)
        age_str = ""
        try:
            tweet_ts_ms = (int(tweet_id_str) >> 22) + 1288834974657
            tweet_dt = datetime.fromtimestamp(tweet_ts_ms / 1000.0, tz=timezone.utc)
            age_h = max(0.0, (datetime.now(timezone.utc) - tweet_dt).total_seconds() / 3600.0)
            age_str = f"{age_h:.1f}ч назад" if age_h < 48 else f"{age_h / 24.0:.0f}д назад"
        except Exception:
            pass

        try:
            resp = await client.get(
                f"https://api.fxtwitter.com/{handle}/status/{tweet_id_str}",
                headers={"User-Agent": "DexScreenerElysiumBot/2.1 (+https://github.com/vampyrials/Public)"},
                timeout=5.0,
            )
            if resp.status_code == 200:
                t = (resp.json() or {}).get("tweet") or {}
                author = t.get("author") or {}
                screen_name = author.get("screen_name") or handle
                followers = format_compact_num(author.get("followers"))
                views = format_compact_num(t.get("views"))
                likes = format_compact_num(t.get("likes"))
                text = re.sub(r"\s+", " ", str(t.get("text") or "")).strip()[:280]

                tg_line = (
                    f'{_ui_emoji("fomo")} <b>X:</b> <a href="{html.escape(twitter_url, quote=True)}">@{html.escape(str(screen_name))}</a> '
                    f"({followers} sub · {views} views · {likes} likes" + (f" · {age_str}" if age_str else "") + ")"
                )
                ai_info = (
                    f"Твит @{screen_name} ({followers} подписчиков), {age_str}, "
                    f"просмотров: {views}, лайков: {likes}. Текст твита: «{text}»"
                )
                return tg_line, ai_info
        except Exception:
            pass

        return None, f"ссылка на твит @{handle} ({age_str or 'дата не определена'})"

    # 2. Ссылка на X-профиль (x.com/username)
    prof_match = re.search(
        r"(?:x\.com|twitter\.com)/([A-Za-z0-9_]+)(?:[/?#]|$)",
        twitter_url,
        re.IGNORECASE,
    )
    if prof_match:
        handle = prof_match.group(1)
        if handle.lower() in ("i", "search", "explore", "home", "intent", "communities"):
            return None, f"служебная ссылка X ({twitter_url})"
        try:
            resp = await client.get(
                f"https://api.fxtwitter.com/{handle}",
                headers={"User-Agent": "DexScreenerElysiumBot/2.1 (+https://github.com/vampyrials/Public)"},
                timeout=5.0,
            )
            if resp.status_code == 200:
                u = (resp.json() or {}).get("user") or {}
                screen_name = u.get("screen_name") or handle
                followers = format_compact_num(u.get("followers"))
                tweets_cnt = format_compact_num(u.get("tweets"))
                bio = re.sub(r"\s+", " ", str(u.get("description") or "")).strip()
                has_ca_in_bio = token_address.lower() in bio.lower()
                ca_badge = f" · {_ui_emoji('ok')} CA в био" if has_ca_in_bio else ""

                posts_lbl = _ru_plural(tweets_cnt, "пост", "поста", "постов")
                tg_line = (
                    f'{_ui_emoji("fomo")} <b>X:</b> <a href="{html.escape(twitter_url, quote=True)}">@{html.escape(str(screen_name))}</a> '
                    f"({followers} sub · {posts_lbl}{ca_badge})"
                )
                ai_info = (
                    f"Профиль X @{screen_name}: {followers} подписчиков, {posts_lbl}. "
                    f"CA токена в био: {'ДА ✅' if has_ca_in_bio else 'нет'}. Био: «{bio[:220]}»"
                )
                return tg_line, ai_info
        except Exception:
            pass

    return None, f"X/Twitter: {twitter_url}"


async def fetch_domain_age_info(client: httpx.AsyncClient, url: str) -> str:
    """Бесплатно определяет возраст домена через публичный протокол ICANN RDAP."""
    try:
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
        if not host or "." not in host:
            return "не удалось определить домен"

        parts = host.split(".")
        root_domain = ".".join(parts[-2:]) if len(parts) >= 2 else host

        resp = await client.get(
            f"https://rdap.org/domain/{root_domain}",
            timeout=4.0,
            follow_redirects=True,
        )
        if resp.status_code != 200:
            return f"RDAP недоступен для {root_domain} (HTTP {resp.status_code})"

        data = resp.json()
        for ev in data.get("events") or []:
            if ev.get("eventAction") == "registration" and ev.get("eventDate"):
                reg_str = str(ev["eventDate"])
                reg_dt = datetime.fromisoformat(reg_str.replace("Z", "+00:00"))
                age_days = (datetime.now(timezone.utc) - reg_dt).total_seconds() / 86400.0
                if age_days < 1:
                    return f"СВЕЖЕРЕГ 🚨 ({age_days * 24:.1f} ч назад, домен {root_domain})"
                if age_days < 7:
                    return f"Свежий домен ⚠️ ({age_days:.1f} дн. назад, {root_domain})"
                return f"{age_days:.0f} дн. (зарегистрирован {reg_dt.strftime('%Y-%m-%d')}, {root_domain})"
        return f"дата регистрации скрыта ({root_domain})"
    except Exception:
        return "не удалось проверить возраст домена"


def compute_quant_forensics(pair: dict[str, Any], profile: dict[str, Any]) -> str:
    """Вычисляет ончейн/пул-индикаторы накрутки объёма, среднего чека и давления продаж."""
    liq_usd = float((pair.get("liquidity") or {}).get("usd") or 0.0)
    mcap = float(pair.get("marketCap") or pair.get("fdv") or 0.0)
    vol_h1 = float((pair.get("volume") or {}).get("h1") or 0.0)
    vol_m5 = float((pair.get("volume") or {}).get("m5") or 0.0)

    txns_h1 = (pair.get("txns") or {}).get("h1") or {}
    txns_m5 = (pair.get("txns") or {}).get("m5") or {}
    buys_h1, sells_h1 = int(txns_h1.get("buys") or 0), int(txns_h1.get("sells") or 0)
    buys_m5, sells_m5 = int(txns_m5.get("buys") or 0), int(txns_m5.get("sells") or 0)
    total_tx_h1 = buys_h1 + sells_h1

    liq_mcap_ratio = (liq_usd / mcap * 100.0) if mcap > 0 else 0.0
    vol_liq_ratio = (vol_h1 / liq_usd) if liq_usd > 0 else 0.0
    avg_trade_usd = (vol_h1 / total_tx_h1) if total_tx_h1 > 0 else 0.0
    buy_ratio_h1 = (buys_h1 / total_tx_h1 * 100.0) if total_tx_h1 > 0 else 0.0

    flags: list[str] = []
    if vol_liq_ratio > 20.0 and avg_trade_usd < 10.0:
        flags.append("подозрение на Wash-Trading (оборот >20x от ликвидности микрочеками <$10)")
    if vol_m5 < 150.0 and vol_h1 > 10_000.0:
        flags.append("импульс затух (5m объём почти мёртвый после стартовой свечи)")
    if sells_m5 > buys_m5 * 1.5 and sells_m5 >= 5:
        flags.append("активный слив в последние 5 минут (продаж сильно больше покупок)")
    if liq_mcap_ratio < 8.0:
        flags.append("тонкая ликвидность относительно капы (<8% Liq/MCap — высокое проскальзывание/риск дампа)")
    if profile.get("cto"):
        flags.append("флаг CTO (Community Takeover — оригинальный дев вышел)")

    summary = (
        f"Liq/MCap: {liq_mcap_ratio:.1f}% | Оборот Vol1h/Liq: {vol_liq_ratio:.1f}x | "
        f"Средний чек 1h: ${avg_trade_usd:.0f} | Доля покупок 1h: {buy_ratio_h1:.0f}% | "
        f"CTO: {'Да' if profile.get('cto') else 'Нет'}"
    )
    if flags:
        summary += "\nАвто-детектор аномалий: " + "; ".join(flags)
    return summary


async def call_llm_with_fallback(
    client: httpx.AsyncClient,
    cfg: Config,
    system_prompt: str,
    user_prompt: str,
    stats: BotRuntimeStats,
) -> str:
    """
    Каскадный вызов ИИ: сначала умная reasoning-модель (gemini-3-flash-preview),
    при исчерпании квоты (429) или перегрузке (503) — мгновенный фоллбэк на безлимитный
    gemini-3.5-flash-lite, чтобы бот никогда не останавливался по лимитам.
    """
    api_url = f"{cfg.openai_base_url}/chat/completions"
    headers = {
        "Authorization": f"Bearer {cfg.openai_api_key}",
        "Content-Type": "application/json",
    }

    models_chain = [cfg.openai_model]
    if cfg.openai_fallback_model and cfg.openai_fallback_model not in models_chain:
        models_chain.append(cfg.openai_fallback_model)

    for model_name in models_chain:
        payload = {
            "model": model_name,
            "temperature": 0.2,
            "max_tokens": 4096,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        try:
            resp = await client.post(api_url, headers=headers, json=payload, timeout=22.0)
            if resp.status_code in (429, 500, 502, 503, 504):
                logger.warning(
                    "Модель %s вернула HTTP %d (лимит/перегрузка). Переключаемся на резервную...",
                    model_name,
                    resp.status_code,
                )
                continue
            resp.raise_for_status()
            data = resp.json()
            content = data["choices"][0]["message"]["content"].strip()
            if content:
                stats.last_model_used = model_name
                return content
        except Exception as exc:
            logger.warning("Ошибка вызова модели %s: %s", model_name, exc)
            continue

    return "⚠️ Не удалось получить AI-аудит (все модели временно недоступны)."


async def run_ai_audit(
    client: httpx.AsyncClient,
    cfg: Config,
    profile: dict[str, Any],
    pair: dict[str, Any],
    links: dict[str, str],
    age_minutes: float,
    stats: BotRuntimeStats,
    twitter_ai_info: str,
) -> str:
    """Нейтральная сводка фактов: сайт + возраст домена (RDAP) + живые данные X/Twitter + метрики пула."""
    base = pair.get("baseToken") or {}
    token_address = str(base.get("address") or "")
    symbol = str(base.get("symbol") or "")
    name = str(base.get("name") or "")

    website_url = links.get("website")
    if website_url:
        (site_result, domain_info) = await asyncio.gather(
            inspect_website_and_larp(client, website_url, token_address, symbol, name),
            fetch_domain_age_info(client, website_url),
        )
        site_content, larp_check = site_result
    else:
        site_content = "Сайт в профиле DexScreener отсутствует."
        larp_check = "сайта нет"
        domain_info = "сайта нет"

    quant_report = compute_quant_forensics(pair, profile)

    liq_usd = (pair.get("liquidity") or {}).get("usd")
    mcap = pair.get("marketCap") or pair.get("fdv")
    vol_h1 = (pair.get("volume") or {}).get("h1")
    vol_m5 = (pair.get("volume") or {}).get("m5")
    pc_m5 = (pair.get("priceChange") or {}).get("m5")
    pc_h1 = (pair.get("priceChange") or {}).get("h1")
    txns_h1 = (pair.get("txns") or {}).get("h1") or {}
    txns_m5 = (pair.get("txns") or {}).get("m5") or {}
    desc = profile.get("description") or "Нет описания"

    user_prompt = (
        f"Сеть: {pair.get('chainId')} | DEX: {pair.get('dexId')}\n"
        f"Токен: {name} (${symbol}) | Контракт: {token_address}\n"
        f"Возраст пары: {age_minutes:.1f} мин\n"
        f"Market Cap / FDV: ${mcap} | Ликвидность: ${liq_usd}\n"
        f"Объём 5m / 1h: ${vol_m5} / ${vol_h1}\n"
        f"Изменение цены 5m / 1h: {pc_m5}% / {pc_h1}%\n"
        f"Сделки 5m (B/S): {txns_m5.get('buys', 0)}/{txns_m5.get('sells', 0)} | "
        f"1h (B/S): {txns_h1.get('buys', 0)}/{txns_h1.get('sells', 0)}\n"
        f"Метрики пула: {quant_report}\n"
        f"Описание профиля DexScreener: {desc}\n"
        f"Данные X/Twitter: {twitter_ai_info}\n"
        f"Сайт: {website_url or 'нет'} | Возраст домена: {domain_info}\n"
        f"Проверка сайта: {larp_check}\n\n"
        f"Текст с сайта токена (до 2000 симв.):\n{site_content}"
    )

    return await call_llm_with_fallback(
        client, cfg, RISK_MANAGER_SYSTEM_PROMPT, user_prompt, stats
    )


def _run_launch_check_sync(token_address: str, chain_id: str | None) -> dict[str, Any]:
    """Синхронный запуск ончейн-скилла launch-check (вызывается в отдельном потоке)."""
    import launch_check as lc
    import creator as cr
    import creator_network as cn
    import dump_explainer as de
    import serial_launcher as sl

    lc.MAX_LOGS = 35_000
    lc.FUNDING_BUDGET_S = 25
    cr.HISTORY_BUDGET_S = 15
    sl.SERIAL_MAX_SECONDS = 20
    sl.SOURCE_FUNDING_SECONDS = 12
    cn.CREATOR_NETWORK_SECONDS = 20
    de.DUMP_SECONDS = 30
    de.DUMP_LOG_CAP = 30_000
    return lc.check(token_address, chain=chain_id)


ONCHAIN_SUMMARY_PROMPT = (
    "Ты точно переводишь ончейн-отчёт launch-check на сверхкороткий и чистый русский для трейдера. "
    "СТРОГИЕ ПРАВИЛА:\n"
    "- НИЧЕГО НЕ ПРИДУМЫВАЙ и не искажай факты.\n"
    "- НЕ пиши про «нет v2-роутера / симуляция продажи не запустилась» (на Uniswap v4 это норма).\n"
    "- НЕ добавляй пункт «Ограничения» и НЕ жалуйся на таймауты/RPC — пиши ТОЛЬКО то, что реально проверено и важно для сделки.\n"
    "- НИКАКИХ длинных 0x-хэшей, НИКАКОГО FUD и БЕЗ markdown-звёздочек **.\n"
    "Уложи ответ строго в 3 коротких пункта со значком • в начале каждой строки:\n"
    "• Дев: (сколько % держит, продавал/сжигал ли, возраст кошелька / число tx / другие запуски, если известно)\n"
    "• Старт (первые 3м): (сколько кошельков взяли %, снайперы/бандлы, сколько осталось vs продано)\n"
    "• Контракт / LP / Дамп: (ловушки контракта, контроль LP / хуки, и кто лил на дампе, если есть данные)"
)


def format_elysium_snapshot_telegram(
    cfg: Config,
    token_address: str,
    snap: dict[str, Any],
    best_pair: dict[str, Any] | None = None,
    twitter_tg_line: str | None = None,
) -> str:
    """Полная мгновенная (3–5 сек) ончейн-карточка для токенов Elysium через Explorer API + RPC."""
    base = (best_pair or {}).get("baseToken") or {}
    sym = html.escape(str(base.get("symbol") or "TOKEN"))
    addr_raw = token_address
    addr = html.escape(addr_raw)

    age_str = ""
    if best_pair and best_pair.get("pairCreatedAt"):
        age_m = max(0.0, (time.time() * 1000.0 - float(best_pair["pairCreatedAt"])) / 60_000.0)
        age_str = f" · {_ui_emoji('time')} <b>{format_age(age_m)}</b>"

    lines = [f"{_ui_emoji('check')} <b>${sym}</b> · <code>ELYSIUM</code>{age_str}"]

    if snap.get("has_v4_lp_trap"):
        lines.append(
            f"{_ui_emoji('alert')} <b>РИСК вывода LP:</b> контракт токена управляет пулом."
        )

    # Компактный терминальный блок метрик и безопасности в <blockquote> (<= 38 симв./строку)
    bq_lines: list[str] = []
    if best_pair:
        mcap = best_pair.get("marketCap") or best_pair.get("fdv")
        liq = (best_pair.get("liquidity") or {}).get("usd")
        vol24 = (best_pair.get("volume") or {}).get("h24")
        pc24 = (best_pair.get("priceChange") or {}).get("h24")
        bq_lines.append(
            f"<b>MC</b> <code>{format_usd(mcap)}</code> · <b>LIQ</b> <code>{format_usd(liq)}</code>"
        )
        bq_lines.append(
            f"<b>24H</b> <code>{format_usd(vol24)}</code> ({format_pct(pc24)})"
        )

    is_lp_factory = bool(snap.get("is_launchpad"))
    is_custom = bool(snap.get("is_custom_contract"))
    if is_lp_factory:
        sec_row1 = ["<b>Тип</b> <code>Лаунчпад</code>"]
    elif is_custom:
        ver_tag = "Кастом · Вериф." if snap.get("is_verified") else "⚠️ Кастом"
        sec_row1 = [f"<b>Тип</b> <code>{ver_tag}</code>"]
    else:
        ver_lbl = "Вериф." if snap.get("is_verified") else "Контракт"
        sec_row1 = [f"<b>Тип</b> <code>{ver_lbl}</code>"]
    if snap.get("has_v4_lp_trap"):
        sec_row1.append("<b>LP</b> <code>⚠️ РИСК</code>")
    if snap.get("has_custom_v4_hook"):
        sec_row1.append("<code>⚠️ Кастом-хук</code>")
    if snap.get("has_upgradable_proxy"):
        sec_row1.append("<code>⚠️ Proxy</code>")
    if snap.get("has_active_owner"):
        sec_row1.append("<code>⚠️ Owner</code>")
    elif snap.get("owner_renounced") is True:
        sec_row1.append("<code>Renounced</code>")
    bq_lines.append(" · ".join(sec_row1))

    dist_bits: list[str] = []
    pool_p = float(snap.get("pool_pct") or 0.0)
    top1_p = float(snap.get("top1_pct") or 0.0)
    burn_p = float(snap.get("burn_pct") or 0.0)
    top10_p = float(snap.get("people_top10_pct") or 0.0)
    if pool_p > 0:
        p_warn = "⚠️ " if (pool_p < 3.0 or pool_p >= 90.0) else ""
        dist_bits.append(f"{p_warn}<b>Пул</b> <code>{pool_p:.1f}%</code>")
    if top1_p > 0:
        t1_warn = "⚠️ " if top1_p >= 6.0 else ""
        dist_bits.append(f"{t1_warn}<b>Топ-1</b> <code>{top1_p:.1f}%</code>")
    if top10_p > 0:
        dist_bits.append(f"<b>Топ-10</b> <code>{top10_p:.1f}%</code>")
    if dist_bits:
        bq_lines.append(" · ".join(dist_bits))
    dist_bits2: list[str] = []
    if burn_p >= 1.0:
        dist_bits2.append(f"<b>Burn</b> <code>{burn_p:.1f}%</code>")
    c_tot = float(snap.get("contracts_total_pct") or 0.0)
    if c_tot >= 3.0:
        dist_bits2.append(f"<b>Контр.</b> <code>{c_tot:.1f}%</code>")
    if dist_bits2:
        bq_lines.append(" · ".join(dist_bits2))

    lines.append("\n<blockquote>" + "\n".join(bq_lines) + "</blockquote>")

    # Дев + спонсор
    creator = str(snap.get("creator") or "")
    if creator:
        short_dev = f"{creator[:6]}..{creator[-4:]}"
        dev_url = explorer_address_url("elysium", creator)
        dev_pct = float(snap.get("creator_pct") or 0.0)
        dev_st = str(snap.get("dev_status") or "")
        txs = int(snap.get("creator_txs") or 0)
        deploys = int(snap.get("creator_deploys") or 0)
        dev_meta = [f"<b>{dev_pct:.1f}%</b>"]
        if dev_st and dev_st != "держит":
            dev_meta.append(html.escape(dev_st))
        if deploys > 1:
            dev_meta.append(_ru_plural(deploys, "деплой", "деплоя", "деплоев"))
        elif txs:
            dev_meta.append(f"{txs}+ tx" if txs >= 50 else f"{txs} tx")
        funder_part = ""
        if snap.get("creator_funder"):
            f_addr = str(snap["creator_funder"])
            f_url = explorer_address_url("elysium", f_addr)
            funder_part = f' ← <a href="{html.escape(f_url, quote=True)}">{f_addr[:6]}..{f_addr[-4:]}</a>'
        lines.append(
            f'{_ui_emoji("user")} <b>Дев:</b> <a href="{html.escape(dev_url, quote=True)}">{html.escape(short_dev)}</a> ({" · ".join(dev_meta)}){funder_part}'
        )

    # Крупные контракты/вестинги (>3%)
    big_contracts = [(a, p) for a, p in (snap.get("contracts_top") or []) if p >= 3.0]
    if big_contracts:
        c_parts = [
            f'<a href="{html.escape(explorer_address_url("elysium", a), quote=True)}">{a[:6]}..{a[-4:]}</a> (<b>{p:.1f}%</b>)'
            for a, p in big_contracts[:3]
        ]
        lines.append(f"{_ui_emoji('bank')} <b>Контракты:</b> {' · '.join(c_parts)}")

    people_top = (snap.get("people_top") or [])[:5]
    if people_top:
        top_str = " · ".join(f"{p:.1f}%" for _, p in people_top)
        lines.append(f"{_ui_emoji('whale')} <b>Топ-5:</b> <code>{top_str}</code>")

    fomo_holders = snap.get("fomo_holders") or []
    if fomo_holders:
        fh_str = " · ".join(
            f'<a href="{html.escape(_fomo_profile_url(h), quote=True)}">@{html.escape(h)}</a> ({p:.1f}%)'
            for h, p in fomo_holders[:8]
        )
        lines.append(f"{_ui_emoji('gem')} <b>FOMO:</b> {fh_str}")

    if twitter_tg_line:
        lines.append(twitter_tg_line)

    lines.append(f"{_ui_emoji('ca')} <code>{addr}</code>")
    return "\n".join(lines)


async def format_launch_check_telegram(
    client: httpx.AsyncClient,
    cfg: Config,
    r: dict[str, Any],
    stats: BotRuntimeStats | None = None,
    elysium_snap: dict[str, Any] | None = None,
) -> str:
    """Компактная, точная русская ончейн-карточка на основе полного официального отчёта launch_check.fmt(r) + Explorer API."""
    import launch_check as lc

    sym = html.escape(str(r.get("symbol") or "TOKEN"))
    chain_raw = str(r.get("chain") or "").lower()
    chain = html.escape(chain_raw.upper())
    addr_raw = str(r.get("address") or "")
    addr = html.escape(addr_raw)

    lines = [f"{_ui_emoji('check')} <b>${sym}</b> · <code>{chain}</code> · DEEP"]

    # Берём полный официальный текстовый отчёт из launch_check.fmt(r) — включая
    # новые модули dump_explainer, creator_network, serial_launcher, flags, notes и cant_check!
    full_official_report = lc.fmt(r)
    # Вырезаем сырой список 12 адресов топ-холдеров из текста для ИИ (мы их красиво выводим ниже с FOMO-никами)
    report_for_llm = re.sub(
        r"Top holders[^\n]*:\n(?:\s+0x[0-9a-fA-F]+[^\n]*\n|\s+[1-9A-HJ-NP-Za-km-z]{32,44}[^\n]*\n)+",
        "",
        full_official_report,
    )

    launch = r.get("launch") or {}
    creator_addr = str(launch.get("creator") or r.get("creator") or "")
    creator_share = float(r.get("creator_share") or 0.0) * 100.0
    if not creator_addr and elysium_snap and elysium_snap.get("creator"):
        creator_addr = str(elysium_snap["creator"])
        creator_share = float(elysium_snap.get("creator_pct") or 0.0)
    flags_list = r.get("flags") or []

    translated_bullets: str | None = None
    if cfg.openai_api_key:
        fast_cfg = replace(
            cfg,
            openai_model=cfg.openai_fallback_model or cfg.openai_model,
            openai_fallback_model=cfg.openai_model,
        )
        tmp_stats = stats or BotRuntimeStats()
        summary = await call_llm_with_fallback(
            client, fast_cfg, ONCHAIN_SUMMARY_PROMPT, report_for_llm[:4500], tmp_stats
        )
        if summary and not summary.startswith("⚠️"):
            translated_bullets = summary.replace("**", "").strip()

    if translated_bullets:
        lines.append("")
        lines.append(html.escape(translated_bullets))
    else:
        if launch:
            lines.append(f"👤 <b>Дев держит:</b> {creator_share:.1f}%")
        if flags_list:
            for fl in flags_list[:4]:
                lines.append(f"• {html.escape(str(fl)[:160])}")
        else:
            lines.append("✅ По проверенным пунктам красных флагов не найдено")

    if creator_addr:
        short_dev = f"{creator_addr[:6]}...{creator_addr[-4:]}" if len(creator_addr) > 12 else creator_addr
        dev_url = explorer_address_url(chain_raw, creator_addr)
        funder_note = ""
        if elysium_snap and elysium_snap.get("creator_funder"):
            f_addr = str(elysium_snap["creator_funder"])
            f_url = explorer_address_url("elysium", f_addr)
            f_eth = float(elysium_snap.get("creator_funder_eth") or 0.0)
            funder_note = f' • спонсор: <a href="{html.escape(f_url, quote=True)}">{f_addr[:6]}..{f_addr[-4:]}</a> ({f_eth:.2f})'
        lines.append(
            f'\n{_ui_emoji("user")} <b>Кошелёк дева:</b> <a href="{html.escape(dev_url, quote=True)}">{html.escape(short_dev)}</a> ({creator_share:.1f}%){funder_note}'
        )

    holders = (r.get("holders") or {}).get("top") or []
    # Приоритет для FOMO-холдеров и Топ-5 людей: Explorer API (полный Топ-50) > launch-check holders
    if elysium_snap and elysium_snap.get("ok"):
        big_contracts = [(a, p) for a, p in (elysium_snap.get("contracts_top") or []) if p >= 5.0]
        if big_contracts:
            c_parts = [
                f'<a href="{html.escape(explorer_address_url("elysium", a), quote=True)}">{a[:6]}..{a[-4:]}</a> ({p:.1f}%)'
                for a, p in big_contracts[:2]
            ]
            lines.append(f"{_ui_emoji('bank')} <b>Крупные контракты:</b> {' · '.join(c_parts)}")
        fomo_h = elysium_snap.get("fomo_holders") or []
        if fomo_h:
            fh_str = " · ".join(
                f'<a href="{html.escape(_fomo_profile_url(h), quote=True)}">@{html.escape(h)}</a> ({p:.2f}%)'
                for h, p in fomo_h[:6]
            )
            lines.append(f"{_ui_emoji('gem')} <b>Топы FOMO в Топ-50:</b> {fh_str}")
        p_top = (elysium_snap.get("people_top") or [])[:5]
        if p_top:
            top_str = " · ".join(f"{p:.1f}%" for _, p in p_top)
            lines.append(f"{_ui_emoji('whale')} <b>Топ-5 холдеров (люди):</b> {top_str} (Топ-10: {float(elysium_snap.get('people_top10_pct') or 0.0):.1f}%)")
    else:
        if _FOMO_DIR is not None and holders:
            fomo_holders: list[str] = []
            for x in holders:
                h_addr = str(x.get("address") or "")
                matched = _FOMO_DIR.lookup_wallet(h_addr)
                if matched:
                    h_name = html.escape(str(matched["handle"]))
                    fomo_holders.append(
                        f'<a href="{html.escape(_fomo_profile_url(str(matched["handle"])), quote=True)}">@{h_name}</a> ({float(x["share"]) * 100:.1f}%)'
                    )
            if fomo_holders:
                lines.append(f"{_ui_emoji('gem')} <b>Топы FOMO в холдерах:</b> {' · '.join(fomo_holders[:6])}")

        people_top = [x for x in holders if str(x.get("kind", "")).startswith("person")][:5]
        if people_top:
            top_str = " · ".join(f"{float(x['share']) * 100:.1f}%" for x in people_top)
            lines.append(f"{_ui_emoji('whale')} <b>Топ-5 холдеров (люди):</b> {top_str}")

    lines.append(f"{_ui_emoji('ca')} <code>{addr}</code>")
    return "\n".join(lines)


async def run_and_reply_launch_check(
    client: httpx.AsyncClient,
    cfg: Config,
    chain_id: str,
    token_address: str,
    reply_to_message_id: int | None = None,
    chat_id: str | None = None,
    message_thread_id: int | None = None,
    targets: list[tuple[str, int, int | None]] | None = None,
    manual: bool = False,
    deep: bool = False,
) -> None:
    """Асинхронно запускает гибридную ончейн-проверку (Explorer API + launch-check) с кэшем 10 мин."""
    async def _deliver(msg_text: str, markup: dict[str, Any] | None = None) -> None:
        if targets:
            for t_chat, t_reply_id, t_thread_id in targets:
                await send_telegram_message(
                    client,
                    cfg,
                    msg_text,
                    reply_markup=markup,
                    chat_id=t_chat,
                    reply_to_message_id=t_reply_id,
                    message_thread_id=t_thread_id,
                )
        else:
            await send_telegram_message(
                client,
                cfg,
                msg_text,
                reply_markup=markup,
                chat_id=chat_id,
                reply_to_message_id=reply_to_message_id,
                message_thread_id=message_thread_id,
            )

    if not LAUNCH_CHECK_DIR.exists():
        if manual:
            await _deliver("⚠️ Модуль launch-check не найден.")
        return

    norm_chain = chain_id.lower() if chain_id else ""
    best_pair: dict[str, Any] | None = None
    pair_addresses: set[str] = set()
    age_hours: float = 0.0

    # За 0.3 сек берём DexScreener-метаданные: сеть, возраст, адреса всех пулов
    tdata = await request_json_safe(
        client, "GET", DEX_TOKENS_URL.format(address=token_address), timeout=8.0, max_retries=1
    )
    pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
    if isinstance(pairs, list) and pairs:
        if not norm_chain:
            addr_low = token_address.lower()
            exact_pairs = [
                p
                for p in pairs
                if str((p.get("baseToken") or {}).get("address") or "").lower() == addr_low
            ]
            if exact_pairs:
                top_exact = max(
                    exact_pairs,
                    key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0.0),
                )
                norm_chain = str(top_exact.get("chainId") or "").lower()
            else:
                norm_chain = str(pairs[0].get("chainId") or "").lower()
        best_pair = select_best_pair(pairs, norm_chain, token_address)
        for p in pairs:
            if (
                str(p.get("chainId") or "").lower() == norm_chain
                and str((p.get("baseToken") or {}).get("address") or "").lower() == token_address.lower()
                and p.get("pairAddress")
            ):
                pair_addresses.add(str(p["pairAddress"]).lower())
        created_ms = (best_pair or {}).get("pairCreatedAt")
        if created_ms:
            age_hours = max(0.0, (time.time() * 1000.0 - float(created_ms)) / 3_600_000.0)

    if norm_chain == "solana" and not os.getenv("HELIUS_API_KEY") and not os.getenv("RPC_SOLANA"):
        if manual:
            await _deliver(
                "⚠️ Для ончейн <code>launch-check</code> на <b>Solana</b> нужен бесплатный <code>HELIUS_API_KEY</code> с helius.dev (1M кредитов/мес бесплатно). На Elysium/Base/BSC работает без ключей."
            )
        return

    if norm_chain and norm_chain not in LAUNCH_CHECK_SUPPORTED_CHAINS:
        if manual:
            await _deliver(
                f"⚠️ Сеть <code>{html.escape(norm_chain)}</code> пока не поддерживается в launch-check."
            )
        return

    # При ручном /check добавляем 1 чистый ряд кнопок
    check_markup: dict[str, Any] | None = None
    if manual and norm_chain:
        dex_u = str((best_pair or {}).get("url") or f"https://dexscreener.com/{norm_chain}/{token_address}")
        check_markup = {
            "inline_keyboard": [[
                {"text": "GMGN", "url": cfg.gmgn_url_template.format(chain=norm_chain, address=token_address)},
                {"text": "FOMO", "url": _fomo_token_url(norm_chain, token_address)},
                {"text": "Dex", "url": dex_u},
                {"text": "Expl", "url": explorer_address_url(norm_chain, token_address)},
            ]]
        }

    cache_key = f"{norm_chain}:{token_address.lower()}:{'deep' if deep else 'fast'}"
    cached = _LAUNCH_CHECK_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0] < 600.0):
        await _deliver(cached[1], markup=check_markup)
        return

    # Если этот же контракт уже проверяется в фоне, ждём его вместо двойной нагрузки на RPC
    existing_task = _LAUNCH_CHECK_IN_FLIGHT.get(cache_key)
    if existing_task and not existing_task.done():
        try:
            await existing_task
        except Exception:
            pass
        cached = _LAUNCH_CHECK_CACHE.get(cache_key)
        if cached:
            await _deliver(cached[1], markup=check_markup)
            return

    timeout_sec = 300.0 if manual else 120.0

    async def _execute() -> str:
        async with _LAUNCH_CHECK_SEMAPHORE:
            elysium_snap: dict[str, Any] | None = None
            tw_line: str | None = None
            if norm_chain == "elysium":
                elysium_snap = await fetch_elysium_deep_snapshot(
                    client, token_address, pair_addresses=pair_addresses, fomo_dir=_FOMO_DIR
                )
                if manual and best_pair:
                    links_tmp = extract_links({}, best_pair)
                    if links_tmp.get("twitter"):
                        tw_line, _ = await fetch_twitter_info(client, links_tmp["twitter"], token_address)
                # По умолчанию на Elysium всегда отдаём мгновенный 4-сек Explorer API отчёт
                # (0 rate-limit ошибок Conduit RPC). Глубокий launch-check — только по /check 0x... deep.
                if not deep and elysium_snap.get("ok"):
                    logger.info("⚡ Быстрый полный Elysium анализ для %s (%.1fч)", token_address, age_hours)
                    report_html = format_elysium_snapshot_telegram(
                        cfg, token_address, elysium_snap, best_pair, twitter_tg_line=tw_line
                    )
                    _LAUNCH_CHECK_CACHE[cache_key] = (time.monotonic(), report_html)
                    return report_html

            logger.info("🕵️‍♂️ Старт глубокого launch-check для %s (%s)...", token_address, norm_chain or "auto")
            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(_run_launch_check_sync, token_address, norm_chain or None),
                    timeout=timeout_sec,
                )
                report_html = await format_launch_check_telegram(client, cfg, result, elysium_snap=elysium_snap)
            except Exception as exc:
                # Если глубокий launch-check упёрся в RPC rate limit — отдаём готовый быстрый отчёт вместо ошибки!
                if elysium_snap and elysium_snap.get("ok"):
                    logger.warning("Глубокий launch-check не прошёл (%s) — откат на Elysium Explorer отчёт.", exc)
                    report_html = format_elysium_snapshot_telegram(
                        cfg, token_address, elysium_snap, best_pair, twitter_tg_line=tw_line
                    )
                else:
                    raise
            _LAUNCH_CHECK_CACHE[cache_key] = (time.monotonic(), report_html)
            return report_html

    task = asyncio.create_task(_execute())
    _LAUNCH_CHECK_IN_FLIGHT[cache_key] = task
    try:
        report_html = await task
        await _deliver(report_html, markup=check_markup)
        logger.info("✅ Ончейн launch-check для %s отправлен в Telegram.", token_address)
    except asyncio.TimeoutError:
        logger.warning("⏱ Ончейн launch-check для %s превысил таймаут %.0f сек.", token_address, timeout_sec)
        if manual:
            await _deliver(
                f"⏱ Ончейн-проверка <code>{html.escape(token_address)}</code> превысила лимит {int(timeout_sec)} сек (перегружен публичный RPC)."
            )
    except Exception as exc:
        logger.warning("Ошибка ончейн launch-check для %s: %s", token_address, exc)
        if manual:
            await _deliver(
                f"⚠️ Ошибка launch-check для <code>{html.escape(token_address)}</code>:\n<code>{html.escape(str(exc)[:300])}</code>"
            )
    finally:
        if _LAUNCH_CHECK_IN_FLIGHT.get(cache_key) is task:
            _LAUNCH_CHECK_IN_FLIGHT.pop(cache_key, None)


async def send_telegram_message(
    client: httpx.AsyncClient,
    cfg: Config,
    text: str,
    reply_markup: dict[str, Any] | None = None,
    chat_id: str | None = None,
    reply_to_message_id: int | None = None,
    message_thread_id: int | None = None,
    disable_notification: bool = False,
) -> int | None:
    """Отправляет HTML-сообщение в Telegram (поддерживает Topics и <tg-emoji>). Возвращает message_id при успехе."""
    url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/sendMessage"
    safe_text = _trim_caption_html(text, limit=4050) if _visible_html_len(text) > 4090 else text
    payload: dict[str, Any] = {
        "chat_id": chat_id or cfg.telegram_chat_id,
        "text": safe_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if disable_notification:
        payload["disable_notification"] = True
    if reply_markup:
        payload["reply_markup"] = reply_markup
    if reply_to_message_id:
        payload["reply_to_message_id"] = reply_to_message_id
        payload["allow_sending_without_reply"] = True
    if message_thread_id:
        payload["message_thread_id"] = message_thread_id

    resp = await request_json_safe(
        client, "POST", url, json_body=payload, timeout=10.0, max_retries=2
    )
    if resp and resp.get("ok"):
        return int((resp.get("result") or {}).get("message_id") or 1)
    return None


async def pin_telegram_message(
    client: httpx.AsyncClient,
    cfg: Config,
    chat_id: str,
    message_id: int,
) -> bool:
    """Тихо закрепляет сообщение в чате без уведомления."""
    url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/pinChatMessage"
    resp = await request_json_safe(
        client,
        "POST",
        url,
        json_body={
            "chat_id": chat_id,
            "message_id": int(message_id),
            "disable_notification": True,
        },
        timeout=8.0,
        max_retries=1,
    )
    return bool(resp and resp.get("ok"))


async def unpin_telegram_message(
    client: httpx.AsyncClient,
    cfg: Config,
    chat_id: str,
    message_id: int,
) -> bool:
    """Снимает закреп с прошлого дайджеста."""
    url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/unpinChatMessage"
    resp = await request_json_safe(
        client,
        "POST",
        url,
        json_body={"chat_id": chat_id, "message_id": int(message_id)},
        timeout=8.0,
        max_retries=1,
    )
    return bool(resp and resp.get("ok"))


def format_sec_compact(snap: dict[str, Any] | None) -> str:
    """Компактная строка сапплая и реальных рисков для <blockquote> (без шума 'не вериф.' и ложных лаунчпад-флагов)."""
    if not snap or not snap.get("ok"):
        return ""
    parts: list[str] = []
    if snap.get("has_v4_lp_trap"):
        parts.append("⚠️ РИСК LP")
    if snap.get("has_custom_v4_hook"):
        parts.append("⚠️ Кастом-хук")
    if snap.get("has_upgradable_proxy"):
        parts.append("⚠️ Proxy")
    if snap.get("has_active_owner"):
        parts.append("⚠️ Owner")
    elif snap.get("is_custom_contract") and not snap.get("is_verified") and not snap.get("has_upgradable_proxy"):
        parts.append("⚠️ Кастом")

    creator_pct = float(snap.get("creator_pct") or 0.0)
    if creator_pct >= 5.0:
        parts.append(f"⚠️ Дев {creator_pct:.0f}%")
    elif snap.get("creator"):
        parts.append(f"Дев {creator_pct:.0f}%")

    bundle = snap.get("bundle") if isinstance(snap.get("bundle"), dict) else None
    b_pct = float((bundle or {}).get("pct") or 0.0)
    fresh_pct = float((bundle or {}).get("fresh_pct") or 0.0)
    fresh_cnt = int((bundle or {}).get("fresh_wallets") or 0)
    early_pct = float((bundle or {}).get("early_insiders_pct") or 0.0)
    early_cnt = int((bundle or {}).get("early_insiders_cnt") or 0)
    top10 = float(snap.get("people_top10_pct") or 0.0)
    top1 = float(snap.get("top1_pct") or 0.0)
    if b_pct >= 12.0:
        parts.append(f"⚠️ Бандл {b_pct:.0f}%")
    elif top10 >= 50.0:
        parts.append(f"⚠️ Топ-10 {top10:.0f}%")
    elif top10 >= 0.5:
        parts.append(f"Топ-10 {top10:.0f}%")

    if top1 >= 6.0:
        parts.append(f"⚠️ Топ-1 {top1:.0f}%")
    if fresh_cnt >= 2 and fresh_pct >= 10.0:
        parts.append(f"⚠️ Fresh {fresh_pct:.0f}%")
    if early_cnt >= 3 and early_pct >= 20.0 and b_pct < 12.0:
        parts.append(f"⚠️ Старт {early_pct:.0f}%")

    pool_pct = float(snap.get("pool_pct") or 0.0)
    burn_pct = float(snap.get("burn_pct") or 0.0)
    if 0.0 < pool_pct < 3.0:
        parts.append(f"⚠️ Сухой LP {pool_pct:.1f}%")
    elif pool_pct >= 90.0:
        parts.append(f"⚠️ Пул {pool_pct:.0f}%")
    if burn_pct >= 20.0:
        parts.append(f"Burn {burn_pct:.0f}%")

    return " · ".join(parts)


def _short_mc_label(val: float | int | None) -> str:
    if val is None or float(val) <= 0:
        return "MC"
    n = float(val)
    if n >= 1_000_000_000:
        return f"${n / 1_000_000_000:.1f}B"
    if n >= 1_000_000:
        return f"${n / 1_000_000:.1f}M"
    if n >= 100_000:
        return f"${n / 1_000:.0f}K"
    if n >= 1_000:
        return f"${n / 1_000:.1f}K"
    return f"${n:.0f}"


def _format_mc_delta(cur_mcap: float | int | None, entry_mcap: float) -> tuple[str, str]:
    """Единый формат дельты MC для кнопки, <blockquote>, тоста и реплаев: (label, style)."""
    mc_f = float(cur_mcap or 0.0)
    if entry_mcap <= 0 or mc_f <= 0 or not math.isfinite(mc_f):
        return "", ""
    ratio = mc_f / entry_mcap
    if ratio >= 1.20:
        return f"×{ratio:.1f}", "success"
    if ratio >= 1.05:
        return f"+{int(round((ratio - 1.0) * 100))}%", "success"
    if ratio <= 0.95:
        return f"{int(round((ratio - 1.0) * 100))}%", "danger"
    return "", ""


def build_live_mc_button(
    token_address: str,
    cur_mcap: float | int | None,
    entry_mcap: float = 0.0,
) -> dict[str, Any]:
    """Строит живую кнопку MC с нативной зелёной/красной подсветкой и адаптивной иконкой tgmacicons."""
    ca = token_address.lower() if token_address.startswith("0x") else token_address
    mc_s = _short_mc_label(cur_mcap)
    btn: dict[str, Any] = {
        "text": mc_s,
        "callback_data": f"ref:{ca}",
        "icon_custom_emoji_id": BTN_ICON_REFRESH,
    }
    delta_s, style = _format_mc_delta(cur_mcap, entry_mcap)
    if delta_s and style:
        btn["text"] = f"{mc_s} {delta_s}"
        btn["icon_custom_emoji_id"] = BTN_ICON_CHART
        btn["style"] = style
    return btn


def build_pro_keyboard(
    cfg: Config,
    token_address: str,
    dex_url: str,
    tx_url: str,
    cur_mcap: float | int | None,
    entry_mcap: float = 0.0,
    topic_slot: str = "combo",
    handle: str = "",
    token_muted: bool = False,
    trader_muted: bool = False,
    tx_label: str = "Tx",
) -> dict[str, Any]:
    """Идеальная 2-рядная терминальная клавиатура без прыгающего 3-го ряда."""
    ca = token_address.lower() if token_address.startswith("0x") else token_address
    gmgn_url = cfg.gmgn_url_template.format(chain="elysium", address=token_address)
    fomo_url = _fomo_token_url("elysium", token_address)

    row1: list[dict[str, Any]] = [
        {"text": "GMGN", "url": gmgn_url},
        {"text": "FOMO", "url": fomo_url},
        {"text": "Dex", "url": dex_url},
        {"text": tx_label, "url": tx_url},
    ]
    row2: list[dict[str, Any]] = [
        build_live_mc_button(ca, cur_mcap, entry_mcap),
        {"text": "Холдеры", "callback_data": f"hld:{ca}", "icon_custom_emoji_id": BTN_ICON_HOLDERS},
        {
            "text": "В муте" if token_muted else "Мут",
            "callback_data": f"mute:{ca}",
            "icon_custom_emoji_id": BTN_ICON_CROSS if token_muted else BTN_ICON_MUTE,
        },
    ]
    if topic_slot == "feed" and handle:
        row2.append(
            {
                "text": "В муте" if trader_muted else "Кит",
                "callback_data": f"mt:{handle.lower()[:40]}",
                "icon_custom_emoji_id": BTN_ICON_CROSS if trader_muted else BTN_ICON_MUTE,
            }
        )
    return {"inline_keyboard": [row1, row2]}


def extract_buys_sells(pair: dict[str, Any], age_min: float | None = 0.0) -> tuple[int, int, int | None]:
    """Извлекает (buys, sells, buys_pct) из DexScreener txns (m5 для совсем свежих, h1 для остальных)."""
    txns = pair.get("txns") or {}
    use_m5 = age_min is not None and age_min > 0 and age_min < 15.0 and bool(txns.get("m5"))
    bucket = txns.get("m5") if use_m5 else (txns.get("h1") or txns.get("m5") or {})
    buys = int((bucket or {}).get("buys") or 0)
    sells = int((bucket or {}).get("sells") or 0)
    total = buys + sells
    if total <= 0:
        return 0, 0, None
    return buys, sells, int(round(buys / total * 100.0))


def compute_signal_score(
    combo_count: int = 1,
    elapsed_s: float = 9999.0,
    is_vip: bool = False,
    is_conviction: bool = False,
    is_shadow: bool = False,
    buy_usd: float = 0.0,
    liq_usd: float = 0.0,
    mcap_val: float = 0.0,
    buys_pct: int | None = None,
    has_lp_risk: bool = False,
    has_socials: bool = False,
) -> tuple[str, int]:
    """Честный скоринг качества сетапа [S] / [A] / [B] по ончейн- и рыночным факторам."""
    score = 20
    if combo_count >= 5:
        score += 38
    elif combo_count >= 2:
        score += 32 if elapsed_s <= 300.0 else 22
    if is_vip or is_shadow:
        score += 20
    if is_conviction:
        score += 20
    if buy_usd >= 1500.0:
        score += 12
    elif buy_usd >= 800.0:
        score += 6
    if liq_usd >= 25_000.0:
        score += 10
    if mcap_val > 0 and (liq_usd / mcap_val) >= 0.12:
        score += 6
    if buys_pct is not None:
        if buys_pct >= 62:
            score += 10
        elif buys_pct <= 40:
            score -= 10
    if has_socials:
        score += 6
    if has_lp_risk:
        score -= 35
    score = max(0, min(100, score))
    tier = "S" if score >= 70 else ("A" if score >= 46 else "B")
    return tier, score


def render_buys_emoji_bar(buys_pct: int, width: int = 6) -> str:
    """Бесшовная изумрудно-алая премиум-эмодзи полоска Buy/Sell из фирменного пака HEX // 00."""
    pct = max(0, min(100, int(buys_pct)))
    g = int(round(pct / 100.0 * width))
    if 0 < pct < 100:
        g = max(1, min(width - 1, g))
    parts: list[str] = []
    for i in range(width):
        is_green = i < g
        if i == 0:
            cid = BAR_G_L if is_green else BAR_R_L
        elif i == width - 1:
            cid = BAR_G_R if is_green else BAR_R_R
        else:
            cid = BAR_G_M if is_green else BAR_R_M
        fb = "🟩" if is_green else "🟥"
        parts.append(f'<tg-emoji emoji-id="{cid}">{fb}</tg-emoji>')
    return "".join(parts)


def _tier_badge_html(tier: str) -> str:
    """Тиры [S]/[A]/[B] отключены по требованию владельца."""
    return ""


def _extract_tier_from_html(html_text: str) -> str:
    return ""


def _downgrade_tier_badge_html(html_text: str, new_tier: str = "B") -> str:
    return html_text


def _format_age_and_sec_rows(age_lbl: str, sec_text: str = "") -> list[str]:
    """Форматирует AGE + безопасность строго <= 38 символов на строку для мобильного экрана."""
    sec_clean = sec_text.strip()
    if not sec_clean:
        return [f"<b>AGE</b> <code>{html.escape(age_lbl)}</code>"]
    inline_plain = f"AGE {age_lbl} · {sec_clean}"
    if len(inline_plain) <= 36:
        return [f"<b>AGE</b> <code>{html.escape(age_lbl)}</code> · <code>{html.escape(sec_clean)}</code>"]
    rows = [f"<b>AGE</b> <code>{html.escape(age_lbl)}</code>"]
    if len(sec_clean) <= 36:
        rows.append(f"<code>{html.escape(sec_clean)}</code>")
    else:
        chunks = [c.strip() for c in sec_clean.split(" · ") if c.strip()]
        cur_line = ""
        for ch in chunks:
            cand = f"{cur_line} · {ch}" if cur_line else ch
            if cur_line and len(cand) > 36:
                rows.append(f"<code>{html.escape(cur_line)}</code>")
                cur_line = ch
            else:
                cur_line = cand
        if cur_line:
            rows.append(f"<code>{html.escape(cur_line)}</code>")
    return rows


def build_metrics_blockquote(
    cur_mcap: float | int | None,
    liq_usd: float | int | None,
    vol_h1: float | int | None,
    pc_m5: float | int | None,
    pc_h1: float | int | None,
    age_min: float | None,
    entry_mcap: float = 0.0,
    sec_text: str = "",
    buys: int = 0,
    sells: int = 0,
    buys_pct: int | None = None,
) -> str:
    """Строгий Pro-терминал <blockquote> (моноширинные цифры + премиум-полоска Buy/Sell, <= 38 симв./строку)."""
    delta_s, _ = _format_mc_delta(cur_mcap, entry_mcap)
    delta_html = f" (<b>{delta_s}</b>)" if delta_s else ""
    rows = [
        f"<b>MC</b> <code>{format_usd(cur_mcap)}</code>{delta_html} · <b>LIQ</b> <code>{format_usd(liq_usd)}</code>",
        f"<b>1H</b> <code>{format_usd(vol_h1)}</code> · <b>5m/1h</b> <code>{format_pct(pc_m5)} / {format_pct(pc_h1)}</code>",
    ]
    if buys_pct is not None and (buys + sells) > 0:
        rows.append(
            f"{render_buys_emoji_bar(buys_pct)} <code>{buys_pct}% · {buys}/{sells}</code>"
        )
    rows.extend(_format_age_and_sec_rows(format_age(age_min), sec_text))
    return "<blockquote>" + "\n".join(rows) + "</blockquote>"


def _pack_lines_38(items: list[str]) -> list[str]:
    """Упаковывает до 2 элементов на строку, только если видимая длина <= 38 символов (для мобильного <blockquote>)."""
    out: list[str] = []
    idx = 0
    while idx < len(items):
        if idx + 1 < len(items):
            cand = f"{items[idx]} · {items[idx + 1]}"
            if len(html.unescape(re.sub(r"<[^>]+>", "", cand))) <= 38:
                out.append(cand)
                idx += 2
                continue
        out.append(items[idx])
        idx += 1
    return out


def build_flow_blockquote(ca: str, rec: dict[str, Any] | None) -> str:
    """Третья вкладка [Поток]: живой баланс входов/выходов FOMO+Shadow и чистый приток в $ (<= 38 симв./строку)."""
    ca_l = ca.lower()
    buyers_map = (_FOMO_RADAR.token_buyers.get(ca_l) or {}) if _FOMO_RADAR is not None else {}
    exited_set = (rec or {}).get("exited_handles") or set()
    exited_usd_map = (rec or {}).get("exited_usd") or {}

    inflow = sum(float(v) for v in buyers_map.values())
    outflow = sum(float(v) for v in exited_usd_map.values())
    net_flow = inflow - outflow
    total_whales = max(len(buyers_map), len((rec or {}).get("buyers_wallets") or {}))
    exited_cnt = len(exited_set)
    holding_cnt = max(0, total_whales - exited_cnt)

    net_sign = "+" if net_flow >= 0 else "-"
    lines = [
        "<b>ПОТОК FOMO · БАЛАНС</b>",
        f"<b>Приток</b> <code>+{format_usd(inflow)}</code> · <b>Выход</b> <code>-{format_usd(outflow)}</code>",
        f"<b>Чистый</b> <code>{net_sign}{format_usd(abs(net_flow))}</code> · <b>Внутри</b> <code>{holding_cnt}/{total_whales}</code>",
    ]

    holding_list = [
        (h, u) for h, u in buyers_map.items() if h.lower() not in exited_set
    ]
    if holding_list:
        h_items = [
            (
                f"<b>{html.escape(h)}</b> <code>{format_usd(u)}</code>"
                if h.lower().startswith("shadow ")
                else f'<a href="{html.escape(_fomo_profile_url(h), quote=True)}">@{html.escape(h)}</a> <code>{format_usd(u)}</code>'
            )
            for h, u in sorted(holding_list, key=lambda x: x[1], reverse=True)[:4]
        ]
        lines.append("<b>Держат:</b>")
        lines.extend(_pack_lines_38(h_items))

    if exited_usd_map:
        e_items = [
            (
                f"{html.escape('Shadow ' + h[7:] if h.lower().startswith('shadow ') else h)} <code>-{format_usd(u)}</code>"
                if h.lower().startswith("shadow ")
                else f"@{html.escape(h)} <code>-{format_usd(u)}</code>"
            )
            for h, u in list(exited_usd_map.items())[:4]
        ]
        lines.append("<b>Вышли:</b>")
        lines.extend(_pack_lines_38(e_items))
    elif exited_set:
        e_items = [
            html.escape("Shadow " + h[7:]) if h.lower().startswith("shadow ") else f"@{html.escape(h)}"
            for h in list(exited_set)[:4]
        ]
        lines.append("<b>Вышли:</b>")
        lines.extend(_pack_lines_38(e_items))

    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def build_holders_blockquote(
    snap: dict[str, Any],
    token_address: str,
    fomo_holders_data: dict[str, Any] | None = None,
) -> str:
    """Вкладка [Холдеры · Сапплай] внутри <blockquote>: единая шкала circ supply, статус дева, риски, бандл и FOMO сумки."""
    if snap.get("is_launchpad"):
        hdr_tag = " <i>· Лаунчпад</i>"
    elif snap.get("is_custom_contract"):
        hdr_tag = " <i>· Кастом</i>"
    else:
        hdr_tag = ""
    lines = [f"<b>ХОЛДЕРЫ · САППЛАЙ</b>{hdr_tag}"]

    risk_flags: list[str] = []
    if snap.get("has_v4_lp_trap"):
        risk_flags.append("⚠️ <b>РИСК LP</b>")
    if snap.get("has_custom_v4_hook"):
        h_risks = ", ".join(str(x) for x in (snap.get("v4_hook_risks") or [])[:2])
        risk_flags.append(f"⚠️ <b>Хук</b> <i>({html.escape(h_risks)})</i>" if h_risks else "⚠️ <b>Кастом-хук</b>")
    if snap.get("has_active_owner"):
        risk_flags.append("⚠️ <b>Owner</b>")
    if snap.get("has_upgradable_proxy"):
        risk_flags.append("⚠️ <b>Proxy</b>")
    if risk_flags:
        lines.append(" · ".join(risk_flags))

    creator = str(snap.get("creator") or "")
    if creator:
        short_dev = f"{creator[:6]}..{creator[-4:]}"
        dev_url = html.escape(explorer_address_url("elysium", creator), quote=True)
        dev_pct = float(snap.get("creator_pct") or 0.0)
        dev_st = str(snap.get("dev_status") or "")
        deploys = int(snap.get("creator_deploys") or 0)
        txs = int(snap.get("creator_txs") or 0)
        st_part = f" <i>({html.escape(dev_st)})</i>" if (dev_st and dev_st != "держит") else ""
        if deploys >= 2:
            extra_lbl = _ru_plural(deploys, "деплой", "деплоя", "деплоев")
            extra_inline = f" <i>· {extra_lbl}</i>"
            extra_next = f"<i>{extra_lbl}</i>"
        elif not st_part and txs > 0:
            tx_lbl = f"{txs}+ tx" if txs >= 50 else f"{txs} tx"
            extra_inline = f" <i>({tx_lbl})</i>"
            extra_next = f"<i>({tx_lbl})</i>"
        else:
            extra_inline = ""
            extra_next = ""
        dev_line = f'<b>Дев</b> <a href="{dev_url}">{short_dev}</a> · <code>{dev_pct:.1f}%</code>{st_part}'
        if extra_inline:
            plain_len = len(html.unescape(re.sub(r"<[^>]+>", "", dev_line + extra_inline)))
            if plain_len <= 38:
                dev_line += extra_inline
            else:
                lines.append(dev_line)
                lines.append(extra_next)
                dev_line = ""
        if dev_line:
            lines.append(dev_line)

    pool_p = float(snap.get("pool_pct") or 0.0)
    top1_p = float(snap.get("top1_pct") or 0.0)
    top10_p = float(snap.get("people_top10_pct") or 0.0)
    burn_p = float(snap.get("burn_pct") or 0.0)
    c_tot = float(snap.get("contracts_total_pct") or 0.0)

    row_a: list[str] = []
    if pool_p >= 0.05:
        p_w = "⚠️ " if (pool_p < 3.0 or pool_p >= 90.0) else ""
        row_a.append(f"{p_w}<b>Пул</b> <code>{pool_p:.1f}%</code>")
    if top1_p >= 0.05:
        t1_w = "⚠️ " if top1_p >= 6.0 else ""
        row_a.append(f"{t1_w}<b>Топ-1</b> <code>{top1_p:.1f}%</code>")
    if top10_p >= 0.05:
        row_a.append(f"<b>Топ-10</b> <code>{top10_p:.1f}%</code>")
    if row_a:
        joined_a = " · ".join(row_a)
        if len(html.unescape(re.sub(r"<[^>]+>", "", joined_a))) <= 38:
            lines.append(joined_a)
        else:
            lines.extend(_pack_lines_38(row_a))

    row_b: list[str] = []
    if burn_p >= 1.0:
        row_b.append(f"<b>Burn</b> <code>{burn_p:.1f}%</code>")
    if c_tot >= 3.0:
        row_b.append(f"<b>Контр.</b> <code>{c_tot:.1f}%</code>")
    if row_b:
        lines.append(" · ".join(row_b))

    p_top = [(a, p) for a, p in (snap.get("people_top") or [])[:5] if p >= 0.05]
    if p_top:
        top_str = " · ".join(f"{p:.1f}" for _, p in p_top) + "%"
        lines.append(f"<b>Топ-5</b> <code>{top_str}</code>")

    bundle = snap.get("bundle") if isinstance(snap.get("bundle"), dict) else None
    b_pct = float((bundle or {}).get("pct") or 0.0)
    b_cnt = int((bundle or {}).get("wallets") or 0)
    if b_pct >= 8.0 and b_cnt >= 1:
        b_reasons = " · ".join(str(r) for r in ((bundle or {}).get("reasons") or [])[:2])
        warn_ico = "⚠️ " if b_pct >= 12.0 else ""
        base_b = f"{warn_ico}<b>Бандл</b> <code>{b_pct:.0f}% · {b_cnt} кош.</code>"
        plain_b = f"{warn_ico}Бандл {b_pct:.0f}% · {b_cnt} кош. ({b_reasons})"
        if b_reasons and len(plain_b) <= 36:
            lines.append(f"{base_b} <i>({html.escape(b_reasons)})</i>")
        else:
            lines.append(base_b)
            if b_reasons:
                lines.append(f"<i>{html.escape(b_reasons)}</i>")

    fresh_pct = float((bundle or {}).get("fresh_pct") or 0.0)
    fresh_cnt = int((bundle or {}).get("fresh_wallets") or 0)
    if fresh_cnt >= 2 and fresh_pct >= 6.0:
        f_ico = "⚠️ " if fresh_pct >= 15.0 else ""
        lines.append(f"{f_ico}<b>Свежие</b> <code>{fresh_pct:.0f}% · {fresh_cnt} кош.</code>")

    early_pct = float((bundle or {}).get("early_insiders_pct") or 0.0)
    early_cnt = int((bundle or {}).get("early_insiders_cnt") or 0)
    if early_cnt >= 2 and early_pct >= 8.0:
        e_ico = "⚠️ " if early_pct >= 20.0 else ""
        lines.append(f"{e_ico}<b>Старт (2м)</b> <code>{early_pct:.0f}% · {early_cnt} кош.</code>")

    big_c = [(a, p) for a, p in (snap.get("contracts_top") or []) if p >= 3.0][:2]
    if len(big_c) == 1:
        a0, p0 = big_c[0]
        c_u = html.escape(explorer_address_url("elysium", a0), quote=True)
        lines.append(f'<b>Контракт</b> <a href="{c_u}">{a0[:6]}..{a0[-4:]}</a> <code>{p0:.1f}%</code>')
    elif len(big_c) > 1:
        lines.append("<b>Контракты:</b>")
        for a_c, p_c in big_c:
            c_u = html.escape(explorer_address_url("elysium", a_c), quote=True)
            lines.append(f'• <a href="{c_u}">{a_c[:6]}..{a_c[-4:]}</a> <code>{p_c:.1f}%</code>')

    fh_rows = (fomo_holders_data or {}).get("holders") or []
    if fh_rows:
        tot_fh = int((fomo_holders_data or {}).get("total_holders") or len(fh_rows))
        lines.append(f"<b>FOMO сумки</b> <code>{tot_fh} чел.</code>")
        thesis_note = ""
        for h_row in fh_rows[:3]:
            h_name = str(h_row.get("handle") or "")
            val_u = float(h_row.get("value_usd") or 0.0)
            pnl_u = float(h_row.get("pnl_usd") or 0.0)
            pnl_s = f"+{format_usd(pnl_u)}" if pnl_u >= 0 else f"-{format_usd(abs(pnl_u))}"
            h_url = html.escape(_fomo_profile_url(h_name), quote=True)
            dev_tag = " <i>(dev)</i>" if h_row.get("is_dev") else ""
            lines.append(
                f'• <a href="{h_url}">@{html.escape(h_name)}</a>{dev_tag} <code>{format_usd(val_u)}</code> (<code>{pnl_s}</code>)'
            )
            if not thesis_note and h_row.get("thesis"):
                t_no_url = re.sub(r"https?://\S+", "", str(h_row["thesis"]))
                t_raw = re.sub(r"\s+", " ", t_no_url).strip()
                if t_raw:
                    thesis_note = t_raw[:85] + ("…" if len(t_raw) > 85 else "")
        if thesis_note:
            lines.append(f"💬 <i>«{html.escape(thesis_note)}»</i>")
    else:
        fomo_h = (snap.get("fomo_holders") or [])[:6]
        if fomo_h:
            f_items = [
                f'<a href="{html.escape(_fomo_profile_url(h), quote=True)}">@{html.escape(h)}</a> <code>{p:.1f}%</code>'
                for h, p in fomo_h
            ]
            if len(f_items) == 1:
                lines.append(f"<b>FOMO</b> {f_items[0]}")
            else:
                lines.append("<b>FOMO:</b>")
                lines.extend(_pack_lines_38(f_items))

    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def _is_valid_http_url(url: str) -> bool:
    u = str(url or "").strip().lower()
    return u.startswith("https://") or u.startswith("http://")


def format_socials_inline(links: dict[str, str], tw_line: str | None = None) -> str | None:
    """Компактная строка X + Site над CA, чтобы соцсети не плодили 3-й ряд кнопок."""
    parts: list[str] = []
    if tw_line:
        # Чистим ведущую иконку (<tg-emoji> или обычный fallback-эмодзи) и '<b>X:</b> '
        cleaned = re.sub(r"^(?:<tg-emoji[^>]*>.*?</tg-emoji>\s*|[^\w<]{1,4}\s*)?(?:<b>X:</b>\s*)?", "", tw_line).strip()
        if cleaned:
            parts.append(f"X {cleaned}")
    elif links.get("twitter") and _is_valid_http_url(links["twitter"]):
        tw_u = links["twitter"].strip()
        m = re.search(r"(?:x\.com|twitter\.com)/([A-Za-z0-9_]{1,30})", tw_u, re.I)
        lbl = f"@{m.group(1)}" if m and m.group(1).lower() not in ("i", "intent", "search", "communities") else "Twitter"
        parts.append(f'<a href="{html.escape(tw_u, quote=True)}">X {html.escape(lbl)}</a>')

    if links.get("website") and _is_valid_http_url(links["website"]):
        site_u = links["website"].strip()
        dom = urlparse(site_u).netloc.lower().removeprefix("www.") or "Site"
        parts.append(f'<a href="{html.escape(site_u, quote=True)}">{html.escape(dom[:24])}</a>')

    return " · ".join(parts) if parts else None


def _extract_metrics_blockquote(html_text: str) -> str | None:
    """Извлекает основной <blockquote>...</blockquote> (не трогая <blockquote expandable>)."""
    m = re.search(r"<blockquote>.*?</blockquote>", html_text, flags=re.DOTALL)
    return m.group(0) if m else None


def _replace_metrics_blockquote(html_text: str, new_bq: str) -> str:
    """Заменяет строго основной <blockquote> (не трогая <blockquote expandable> со списком китов!)."""
    return re.sub(r"<blockquote>.*?</blockquote>", lambda _: new_bq, html_text, count=1, flags=re.DOTALL)


def _patch_overview_html_with_enrichment(
    canonical_html: str,
    *,
    sec_compact: str = "",
    heavy_bundle: bool = False,
    soc_line: str | None = None,
    ai_text: str | None = None,
    ca_line: str = "",
) -> str:
    """
    Аккуратно вклеивает фоновое обогащение (SEC, [B]-даунгрейд, X-соцсети, AI-сводку) в канонический
    HTML вкладки [Обзор], НЕ перетирая свежие MC/LIQ/дельту от нажатия ref:.
    """
    out = canonical_html
    if heavy_bundle:
        out = _downgrade_tier_badge_html(out, "B")

    if sec_compact:
        cur_bq = _extract_metrics_blockquote(out)
        if cur_bq and "ХОЛДЕРЫ ·" not in cur_bq and "ПОТОК FOMO" not in cur_bq:
            inner = cur_bq[len("<blockquote>") : -len("</blockquote>")]
            bq_lines = inner.splitlines()
            new_bq_lines: list[str] = []
            patched_age = False
            for ln in bq_lines:
                m_age = re.match(r"^(<b>AGE</b>\s*<code>([^<]*)</code>)", ln)
                if m_age:
                    age_lbl = html.unescape(m_age.group(2))
                    new_bq_lines.extend(_format_age_and_sec_rows(age_lbl, sec_compact))
                    patched_age = True
                    break
                new_bq_lines.append(ln)
            if patched_age:
                out = _replace_metrics_blockquote(out, "<blockquote>" + "\n".join(new_bq_lines) + "</blockquote>")

    if soc_line and ca_line and ca_line in out:
        lines = out.splitlines()
        try:
            ca_idx = lines.index(ca_line)
        except ValueError:
            ca_idx = -1
        if ca_idx >= 0:
            prev_ln = lines[ca_idx - 1] if ca_idx > 0 else ""
            is_prev_soc = bool(prev_ln) and (
                prev_ln.startswith("X <a ") or prev_ln.startswith('<a href="')
            ) and "</blockquote>" not in prev_ln
            if is_prev_soc:
                lines[ca_idx - 1] = soc_line
            else:
                lines.insert(ca_idx, soc_line)
            out = "\n".join(lines)

    if ai_text:
        clean_ai = re.sub(r"\s+", " ", ai_text.replace("**", "")).strip()
        brain_marker = f"{_ui_emoji('brain')} <i>"
        if clean_ai and brain_marker not in out:
            out = f"{out}\n\n{brain_marker}{html.escape(clean_ai)}</i>"

    return out


def _patch_keyboard_action_row(
    markup: dict[str, Any] | None,
    ca: str,
    new_mc_btn: dict[str, Any] | None = None,
    tab: str | None = None,  # "overview" | "holders" | "flow"
) -> dict[str, Any] | None:
    """Обновляет кнопку MC и/или циклический переключатель Обзор → Холдеры → Поток → Обзор."""
    if not isinstance(markup, dict):
        return markup
    kb = markup.get("inline_keyboard") or []
    new_kb: list[list[dict[str, Any]]] = []
    for row in kb:
        new_row: list[dict[str, Any]] = []
        for idx, btn in enumerate(row):
            b_copy = dict(btn)
            cb = str(b_copy.get("callback_data") or "")
            if new_mc_btn is not None and cb == f"ref:{ca}" and idx == 0:
                b_copy = dict(new_mc_btn)
            elif tab is not None and idx == 1 and cb in (f"hld:{ca}", f"flw:{ca}", f"ref:{ca}"):
                if tab == "overview":
                    b_copy = {"text": "Холдеры", "callback_data": f"hld:{ca}", "icon_custom_emoji_id": BTN_ICON_HOLDERS}
                elif tab == "holders":
                    b_copy = {"text": "Поток", "callback_data": f"flw:{ca}", "icon_custom_emoji_id": BTN_ICON_FLOW}
                elif tab == "flow":
                    b_copy = {"text": "Обзор", "callback_data": f"ref:{ca}", "icon_custom_emoji_id": BTN_ICON_BACK}
            new_row.append(b_copy)
        new_kb.append(new_row)
    return {"inline_keyboard": new_kb}


def _visible_html_len(text: str) -> int:
    """Считает видимую длину HTML в UTF-16 code units (Telegram проверяет лимит 1024 именно в UTF-16)."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", text))
    return len(plain.encode("utf-16-le")) // 2


def _balance_html_tags(text: str) -> str:
    """Закрывает любые случайно незакрытые Telegram HTML-теги (защита от 400 parse entities)."""
    stack: list[str] = []
    for m in re.finditer(r"<(/?)(b|i|code|pre|s|u|a|blockquote|tg-emoji)\b[^>]*>", text, re.IGNORECASE):
        is_close = bool(m.group(1))
        tag = m.group(2).lower()
        if not is_close:
            stack.append(tag)
        else:
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx] == tag:
                    stack.pop(idx)
                    break
    if not stack:
        return text
    return text + "".join(f"</{t}>" for t in reversed(stack))


def _trim_caption_html(text: str, limit: int = 1000) -> str:
    """
    Безопасно подрезает подпись фото под лимит Telegram 1024 UTF-16 code units:
    1) сначала убирает AI-хвост (если есть);
    2) затем сокращает строки внутри основного <blockquote> (сохраняя <code>CA</code> и шапку!);
    3) затем построчно с конца (не трогая <code>0x...</code> CA, если возможно) и балансирует HTML-теги.
    """
    if _visible_html_len(text) <= limit:
        return text

    cur = text
    # 1. Пробуем убрать AI-хвост (курсивный последний абзац вне <blockquote>)
    if "\n\n" in cur:
        head, tail = cur.rsplit("\n\n", 1)
        if "<i>" in tail and "</i>" in tail and "<blockquote>" not in tail:
            cur = head
            if _visible_html_len(cur) <= limit:
                return _balance_html_tags(cur)

    # 2. Пробуем подрезать строки снизу внутри основного <blockquote> (сохраняя CA и соцсети)
    m_bq = re.search(r"<blockquote>(.*?)</blockquote>", cur, flags=re.DOTALL)
    if m_bq:
        bq_lines = m_bq.group(1).splitlines()
        while len(bq_lines) > 2 and _visible_html_len(cur) > limit:
            bq_lines.pop()
            new_bq = "<blockquote>" + "\n".join(bq_lines) + "</blockquote>"
            cur = _replace_metrics_blockquote(cur, new_bq)
        if _visible_html_len(cur) <= limit:
            return _balance_html_tags(cur)

    # 3. Подрезаем с конца, сохраняя строку CA (<code>0x...</code>), если она есть
    lines = cur.splitlines()
    ca_pat = re.compile(r"^<code>0x[0-9a-fA-F]{40}</code>$")
    while len(lines) > 1 and _visible_html_len("\n".join(lines)) > limit:
        drop_idx = len(lines) - 1
        if ca_pat.match(lines[drop_idx].strip()) and len(lines) > 2:
            drop_idx = len(lines) - 2
        removed = lines.pop(drop_idx)
        if "</blockquote>" in removed and "<blockquote>" not in removed and drop_idx > 0:
            lines[drop_idx - 1] = lines[drop_idx - 1] + "</blockquote>"
    out = _balance_html_tags("\n".join(lines))
    if _visible_html_len(out) <= limit:
        return out

    # 4. Жёсткий фоллбэк на случай одной гигантской строки > limit
    plain = html.unescape(re.sub(r"<[^>]+>", "", out))
    trimmed = plain[: max(1, limit - 2)]
    while len(trimmed.encode("utf-16-le")) // 2 > limit - 1 and len(trimmed) > 1:
        trimmed = trimmed[:-1]
    return html.escape(trimmed + "…")


async def _render_live_chart_for_pair(
    client: httpx.AsyncClient,
    best_pair: dict[str, Any],
    age_min: float | None,
    entry_mcap: float = 0.0,
    tier: str = "A",
    buys_pct: int | None = None,
    fallback_pool: str = "",
) -> bytes | None:
    """Быстро тянет свечи OHLCV с GeckoTerminal и рендерит тёмный Obsidian PNG-график."""
    pool_addr = str(best_pair.get("pairAddress") or fallback_pool or "").strip()
    cur_mcap = float(best_pair.get("marketCap") or best_pair.get("fdv") or 0.0)
    cur_price = float(best_pair.get("priceUsd") or 0.0)
    if not pool_addr or cur_mcap <= 0 or cur_price <= 0:
        return None
    sym = str((best_pair.get("baseToken") or {}).get("symbol") or "TOKEN")
    pc_h1_raw = (best_pair.get("priceChange") or {}).get("h1")
    try:
        pc_h1_f = float(pc_h1_raw) if pc_h1_raw is not None else None
    except Exception:
        pc_h1_f = None
    candles, tf_lbl = await fetch_elysium_ohlcv(client, pool_addr, float(age_min or 0.0))
    if not candles:
        return None
    try:
        return render_token_chart_png(
            symbol=sym,
            tf_label=tf_lbl,
            candles=candles,
            cur_mcap=cur_mcap,
            cur_price=cur_price,
            entry_mcap=entry_mcap,
            tier=tier,
            pc_h1=pc_h1_f,
            buys_pct=buys_pct,
        )
    except Exception as exc:
        logger.debug("Ошибка рендера PNG-графика %s: %s", sym, exc)
        return None


async def send_telegram_photo(
    client: httpx.AsyncClient,
    cfg: Config,
    photo_bytes: bytes,
    caption: str,
    reply_markup: dict[str, Any] | None = None,
    chat_id: str | None = None,
    message_thread_id: int | None = None,
    disable_notification: bool = False,
) -> int | None:
    """Отправляет PNG-график/инфографику с HTML-подписью и инлайн-кнопками (с ретраями 429/5xx)."""
    url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/sendPhoto"
    safe_cap = _trim_caption_html(caption)
    data: dict[str, Any] = {
        "chat_id": str(chat_id or cfg.telegram_chat_id),
        "caption": safe_cap,
        "parse_mode": "HTML",
    }
    if disable_notification:
        data["disable_notification"] = "true"
    if message_thread_id:
        data["message_thread_id"] = str(message_thread_id)
    if reply_markup:
        data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
    for attempt in range(1, 4):
        try:
            r = await client.post(
                url,
                data=data,
                files={"photo": ("chart.png", photo_bytes, "image/png")},
                timeout=15.0,
            )
            if r.status_code == 429:
                retry_after = float(r.headers.get("Retry-After", 3 * attempt))
                logger.warning("sendPhoto 429 rate-limit, пауза %.1fс (попытка %d/3)", retry_after, attempt)
                await asyncio.sleep(min(retry_after, 25.0))
                continue
            if r.status_code >= 500:
                logger.warning("sendPhoto HTTP %d (попытка %d/3)", r.status_code, attempt)
                await asyncio.sleep(2.0 * attempt)
                continue
            res = r.json() if r.status_code == 200 else None
            if isinstance(res, dict) and res.get("ok"):
                return int((res.get("result") or {}).get("message_id") or 1)
            logger.warning("sendPhoto HTTP %s: %s", r.status_code, _redact_secrets(r.text[:200]))
            return None
        except httpx.TimeoutException:
            logger.warning("sendPhoto timeout (попытка %d/3)", attempt)
        except Exception as exc:
            logger.warning("sendPhoto error: %s", _redact_secrets(exc))
            return None
        if attempt < 3:
            await asyncio.sleep(1.5 * attempt)
    return None


async def edit_telegram_caption(
    client: httpx.AsyncClient,
    cfg: Config,
    chat_id: str,
    message_id: int,
    caption: str,
    reply_markup: dict[str, Any] | None = None,
    *,
    update_canonical: bool = True,
    active_tab: str | None = None,
) -> bool:
    """Мгновенно обновляет подпись и кнопки у фото-карточки (без перезагрузки картинки)."""
    key = (str(chat_id), int(message_id))
    safe_cap = _trim_caption_html(caption)
    if safe_cap == _ALERT_RENDERED_TEXT_CACHE.get(key) and (
        reply_markup is None or reply_markup == _ALERT_MARKUP_CACHE.get(key)
    ):
        if update_canonical:
            _cache_alert_html(
                chat_id, message_id, caption, reply_markup, is_photo=True, rendered_text=safe_cap, active_tab=active_tab
            )
        return True
    url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/editMessageCaption"
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": int(message_id),
        "caption": safe_cap,
        "parse_mode": "HTML",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    resp = await request_json_safe(
        client, "POST", url, json_body=payload, timeout=10.0, max_retries=1, ignore_not_modified=True
    )
    ok = bool(resp and resp.get("ok"))
    if ok:
        _cache_alert_html(
            chat_id,
            message_id,
            caption if update_canonical else None,
            reply_markup,
            is_photo=True,
            rendered_text=safe_cap,
            active_tab=active_tab,
        )
    return ok


async def _edit_telegram_media_photo_ex(
    client: httpx.AsyncClient,
    cfg: Config,
    chat_id: str,
    message_id: int,
    photo_bytes: bytes,
    caption: str,
    reply_markup: dict[str, Any] | None = None,
    *,
    update_canonical: bool = True,
    active_tab: str | None = None,
) -> str:
    """Возвращает 'ok' | 'not_modified' | 'abort' (фатальный 400 — не дублировать) | 'fallback'."""
    url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/editMessageMedia"
    safe_cap = _trim_caption_html(caption)
    media_obj = {
        "type": "photo",
        "media": "attach://chart",
        "caption": safe_cap,
        "parse_mode": "HTML",
    }
    data: dict[str, Any] = {
        "chat_id": str(chat_id),
        "message_id": str(int(message_id)),
        "media": json.dumps(media_obj, ensure_ascii=False),
    }
    if reply_markup:
        data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
    for attempt in range(1, 3):
        try:
            r = await client.post(
                url,
                data=data,
                files={"chart": ("chart.png", photo_bytes, "image/png")},
                timeout=15.0,
            )
            if r.status_code == 429:
                retry_after = float(r.headers.get("Retry-After", 3 * attempt))
                logger.warning("editMessageMedia 429, пауза %.1fс", retry_after)
                await asyncio.sleep(min(retry_after, 20.0))
                continue
            if r.status_code >= 500:
                logger.warning("editMessageMedia HTTP %d (попытка %d/2)", r.status_code, attempt)
                await asyncio.sleep(1.5 * attempt)
                continue
            if r.status_code == 400:
                low_txt = (r.text or "").lower()
                if "message is not modified" in low_txt:
                    logger.debug("editMessageMedia 400 not modified (no-op)")
                    _cache_alert_html(
                        chat_id,
                        message_id,
                        caption if update_canonical else None,
                        reply_markup,
                        is_photo=True,
                        rendered_text=safe_cap,
                        active_tab=active_tab,
                    )
                    return "not_modified"
                logger.warning("editMessageMedia HTTP 400: %s", _redact_secrets(r.text[:200]))
                if any(k in low_txt for k in ("parse entities", "message to edit not found", "caption is too long")):
                    return "abort"
                return "fallback"
            res = r.json() if r.status_code == 200 else None
            if isinstance(res, dict) and res.get("ok"):
                _cache_alert_html(
                    chat_id,
                    message_id,
                    caption if update_canonical else None,
                    reply_markup,
                    is_photo=True,
                    rendered_text=safe_cap,
                    active_tab=active_tab,
                )
                return "ok"
            logger.warning("editMessageMedia HTTP %s: %s", r.status_code, _redact_secrets(r.text[:200]))
            return "fallback"
        except httpx.TimeoutException:
            logger.warning("editMessageMedia timeout (попытка %d/2)", attempt)
        except Exception as exc:
            logger.warning("editMessageMedia error: %s", _redact_secrets(exc))
            return "fallback"
    return "fallback"


async def edit_alert_smart(
    client: httpx.AsyncClient,
    cfg: Config,
    chat_id: str,
    message_id: int,
    text: str,
    reply_markup: dict[str, Any] | None = None,
    photo_bytes: bytes | None = None,
    force_is_photo: bool | None = None,
    *,
    update_canonical: bool = True,
    active_tab: str | None = None,
    require_markup: bool = True,
) -> bool:
    """
    Универсальный редактор карточки: выбирает editMessageMedia / editMessageCaption / editMessageText.
    Гарантирует, что reply_markup=None никогда не сотрёт кнопки с алерта!
    """
    eff_markup = reply_markup if isinstance(reply_markup, dict) else _get_cached_alert_markup(chat_id, message_id)
    if require_markup and not isinstance(eff_markup, dict):
        logger.debug("edit_alert_smart пропущен для %s:%s — нет reply_markup в кэше (защита кнопок)", chat_id, message_id)
        return False

    is_ph = force_is_photo if force_is_photo is not None else _is_cached_alert_photo(chat_id, message_id)
    if photo_bytes and (is_ph or force_is_photo is None):
        # Bot API 7.11+ поддерживает editMessageMedia и на текстовых сообщениях —
        # если на старте свечей ещё не было, при появлении PNG тихо превращаем текст в фото-график!
        status = await _edit_telegram_media_photo_ex(
            client,
            cfg,
            chat_id,
            message_id,
            photo_bytes,
            text,
            eff_markup,
            update_canonical=update_canonical,
            active_tab=active_tab,
        )
        if status in ("ok", "not_modified"):
            return True
        if status == "abort" and is_ph:
            return False
    if is_ph:
        return await edit_telegram_caption(
            client,
            cfg,
            chat_id,
            message_id,
            text,
            eff_markup,
            update_canonical=update_canonical,
            active_tab=active_tab,
        )
    return await edit_telegram_message(
        client,
        cfg,
        chat_id,
        message_id,
        text,
        eff_markup,
        update_canonical=update_canonical,
        active_tab=active_tab,
    )


async def edit_telegram_message(
    client: httpx.AsyncClient,
    cfg: Config,
    chat_id: str,
    message_id: int,
    text: str,
    reply_markup: dict[str, Any] | None = None,
    *,
    update_canonical: bool = True,
    active_tab: str | None = None,
) -> bool:
    """Тихо обновляет уже отправленное текстовое сообщение в Telegram (с pre-check и ignore_not_modified)."""
    key = (str(chat_id), int(message_id))
    if text == _ALERT_RENDERED_TEXT_CACHE.get(key) and (
        reply_markup is None or reply_markup == _ALERT_MARKUP_CACHE.get(key)
    ):
        if update_canonical:
            _cache_alert_html(
                chat_id, message_id, text, reply_markup, is_photo=False, rendered_text=text, active_tab=active_tab
            )
        return True
    url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/editMessageText"
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    resp = await request_json_safe(
        client, "POST", url, json_body=payload, timeout=10.0, max_retries=1, ignore_not_modified=True
    )
    ok = bool(resp and resp.get("ok"))
    if ok:
        _cache_alert_html(
            chat_id,
            message_id,
            text if update_canonical else None,
            reply_markup,
            is_photo=False,
            rendered_text=text,
            active_tab=active_tab,
        )
    return ok


async def answer_callback_query(
    client: httpx.AsyncClient,
    cfg: Config,
    callback_query_id: str,
    text: str = "",
    show_alert: bool = False,
) -> bool:
    url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/answerCallbackQuery"
    payload: dict[str, Any] = {
        "callback_query_id": callback_query_id,
        "show_alert": show_alert,
    }
    if text:
        payload["text"] = text[:195]
    resp = await request_json_safe(
        client, "POST", url, json_body=payload, timeout=8.0, max_retries=1
    )
    return bool(resp and resp.get("ok"))


async def edit_telegram_reply_markup(
    client: httpx.AsyncClient,
    cfg: Config,
    chat_id: str,
    message_id: int,
    reply_markup: dict[str, Any],
) -> bool:
    key = (str(chat_id), int(message_id))
    if reply_markup == _ALERT_MARKUP_CACHE.get(key):
        return True
    url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/editMessageReplyMarkup"
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "reply_markup": reply_markup,
    }
    resp = await request_json_safe(
        client, "POST", url, json_body=payload, timeout=8.0, max_retries=1, ignore_not_modified=True
    )
    ok = bool(resp and resp.get("ok"))
    if ok:
        _cache_alert_html(chat_id, message_id, None, reply_markup)
    return ok


async def handle_callback_query(
    client: httpx.AsyncClient,
    cfg: Config,
    cb: dict[str, Any],
) -> None:
    """Обрабатывает живые кнопки под алертами (MC, Обзор/Холдеры/Поток, Мут, Кит) и вкладки дайджеста."""
    cb_id = str(cb.get("id") or "")
    data = str(cb.get("data") or "")
    msg = cb.get("message") or {}
    chat_id = str((msg.get("chat") or {}).get("id") or "")
    msg_id = int(msg.get("message_id") or 0)
    from_uid = str((cb.get("from") or {}).get("id") or "")
    msg_is_photo = bool(msg.get("photo")) or (bool(msg_id) and _is_cached_alert_photo(chat_id, msg_id))

    is_owner = (from_uid == cfg.telegram_chat_id) or (chat_id == cfg.telegram_chat_id)
    is_group = bool(_GROUP_UI and _GROUP_UI.group_chat_id and chat_id == _GROUP_UI.group_chat_id)
    if not (is_owner or is_group):
        await answer_callback_query(client, cfg, cb_id)
        return

    lock = _get_msg_lock(chat_id, msg_id) if msg_id else asyncio.Lock()
    async with lock:
        if data.startswith("dig:"):
            tab = data[4:].strip().lower()
            if tab not in ("coins", "traders", "alpha"):
                await answer_callback_query(client, cfg, cb_id)
                return
            tab_toast = {
                "coins": "Монеты дня (пик от сигнала)",
                "traders": "Топ трейдеров по винрейту",
                "alpha": "Shadow Smart & Winner Devs",
            }.get(tab, "Дайджест обновлён")
            # Проверяем, не нажата ли уже активная вкладка (убирает лишние 400 message is not modified)
            cur_mk = msg.get("reply_markup") if isinstance(msg.get("reply_markup"), dict) else None
            already_active = False
            if cur_mk:
                for row in cur_mk.get("inline_keyboard") or []:
                    for btn in row:
                        if btn.get("callback_data") == data and btn.get("style") == "primary":
                            already_active = True
                            break
            if already_active:
                await answer_callback_query(client, cfg, cb_id, tab_toast)
                return

            digest_data: dict[str, Any] = {}
            if _FOMO_RADAR is not None:
                snap_by_id = (
                    _FOMO_RADAR.get_digest_snapshot(msg_id)
                    if (msg_id and hasattr(_FOMO_RADAR, "get_digest_snapshot"))
                    else None
                )
                if isinstance(snap_by_id, dict) and snap_by_id:
                    digest_data = dict(snap_by_id)
                elif _FOMO_RADAR.last_digest_snapshot:
                    digest_data = dict(_FOMO_RADAR.last_digest_snapshot)
            if not digest_data and _TRADER_STATS is not None:
                alerted_set = (
                    {k for k, v in _FOMO_RADAR.alerted_milestones.items() if v}
                    if _FOMO_RADAR is not None
                    else None
                )
                digest_data = _TRADER_STATS.get_daily_digest_data(24.0, alerted_addrs=alerted_set)
            new_cap = format_digest_tab_caption(tab, digest_data, _ALPHA_HUNTER)
            new_mk = build_digest_keyboard(tab)
            if msg_id:
                await edit_alert_smart(
                    client,
                    cfg,
                    chat_id,
                    msg_id,
                    new_cap,
                    reply_markup=new_mk,
                    force_is_photo=msg_is_photo,
                    update_canonical=False,
                )
            await answer_callback_query(client, cfg, cb_id, tab_toast)
            return

        if data.startswith("mt:"):
            if not is_owner:
                await answer_callback_query(client, cfg, cb_id, "Только для владельца")
                return
            target_handle = data[3:].strip().lower().lstrip("@")
            if not target_handle or _GROUP_UI is None:
                await answer_callback_query(client, cfg, cb_id, "Не удалось обновить мут")
                return
            now_muted = _GROUP_UI.toggle_mute_trader(target_handle)
            _spawn_bg(_GROUP_UI.sync_to_github(client))
            markup = msg.get("reply_markup") or _get_cached_alert_markup(chat_id, msg_id)
            if isinstance(markup, dict) and msg_id:
                kb = markup.get("inline_keyboard") or []
                new_kb: list[list[dict[str, Any]]] = []
                for row in kb:
                    new_row: list[dict[str, Any]] = []
                    for btn in row:
                        b_copy = dict(btn)
                        if b_copy.get("callback_data") == data:
                            b_copy["text"] = "В муте" if now_muted else "Кит"
                            b_copy["icon_custom_emoji_id"] = BTN_ICON_CROSS if now_muted else BTN_ICON_MUTE
                        new_row.append(b_copy)
                    new_kb.append(new_row)
                await edit_telegram_reply_markup(
                    client, cfg, chat_id, msg_id, {"inline_keyboard": new_kb}
                )
            if now_muted:
                toast = f"🔇 @{target_handle} убран из соло-ленты (остаётся в COMBO)"
            else:
                still_auto_muted = (
                    _TRADER_STATS.get_tier(target_handle, VIP_FOMO_TRADERS, MUTED_SOLO_TRADERS) == "muted"
                    if _TRADER_STATS is not None
                    else (target_handle in MUTED_SOLO_TRADERS)
                )
                toast = (
                    f"ℹ️ Ручной мут снят, но @{target_handle} в авто-муте по стате"
                    if still_auto_muted
                    else f"🔔 @{target_handle} возвращён в соло-ленту"
                )
            await answer_callback_query(client, cfg, cb_id, toast)
            return

        if data.startswith("mute:"):
            if not is_owner:
                await answer_callback_query(client, cfg, cb_id, "Только для владельца")
                return
            ca = data[5:].strip()
            if not ca or _FOMO_RADAR is None:
                await answer_callback_query(client, cfg, cb_id, "Радар не активен")
                return
            now_muted = _FOMO_RADAR.toggle_mute_token(ca)
            markup = msg.get("reply_markup") or _get_cached_alert_markup(chat_id, msg_id)
            if isinstance(markup, dict) and msg_id:
                kb = markup.get("inline_keyboard") or []
                new_kb = []
                for row in kb:
                    new_row = []
                    for btn in row:
                        b_copy = dict(btn)
                        if b_copy.get("callback_data") == data:
                            b_copy["text"] = "В муте" if now_muted else "Мут"
                            b_copy["icon_custom_emoji_id"] = BTN_ICON_CROSS if now_muted else BTN_ICON_MUTE
                        new_row.append(b_copy)
                    new_kb.append(new_row)
                await edit_telegram_reply_markup(
                    client, cfg, chat_id, msg_id, {"inline_keyboard": new_kb}
                )
            toast = (
                "🔕 Токен в муте на 24ч (без COMBO / Exit / DCA / иксов)"
                if now_muted
                else "🔔 Мут снят — сигналы по токену снова активны"
            )
            await answer_callback_query(client, cfg, cb_id, toast)
            return

        if data.startswith("hld:"):
            ca = data[4:].strip().lower()
            if not ca or not msg_id:
                await answer_callback_query(client, cfg, cb_id)
                return
            cached_html = _get_cached_alert_html(chat_id, msg_id)
            if not cached_html or "<blockquote>" not in cached_html:
                await answer_callback_query(client, cfg, cb_id, "Карточка устарела (>60 алертов)")
                return
            cached_snap = _SNAP_CACHE.get(ca)
            used_cached_snap = bool(cached_snap and (time.monotonic() - cached_snap[0] < 180.0))
            answered = False
            snap: dict[str, Any] | None = None
            fomo_h_task = (
                _FOMO_DIR.fetch_token_fomo_holders(
                    client, ca, cfg.fomo_api_key, limit=10, is_auto=False, radar=_FOMO_RADAR
                )
                if (_FOMO_DIR is not None and cfg.fomo_api_key)
                else asyncio.sleep(0, result=None)
            )
            if used_cached_snap and cached_snap is not None:
                snap = cached_snap[1]
                fomo_h_data = await fomo_h_task
            else:
                await answer_callback_query(client, cfg, cb_id, "Загружаю холдеров…")
                answered = True

                async def _fetch_oc() -> dict[str, Any] | None:
                    tdata = await request_json_safe(
                        client, "GET", DEX_TOKENS_URL.format(address=ca), timeout=8.0, max_retries=1
                    )
                    pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
                    p_addrs = {
                        str(p.get("pairAddress") or "").lower()
                        for p in (pairs or [])
                        if isinstance(p, dict) and p.get("pairAddress")
                    }
                    s_res = await fetch_elysium_deep_snapshot(client, ca, p_addrs, _FOMO_DIR)
                    if s_res and s_res.get("ok"):
                        bp_h = select_best_pair(pairs or [], "elysium", ca) if isinstance(pairs, list) else None
                        mc_h = float((bp_h or {}).get("marketCap") or (bp_h or {}).get("fdv") or 0.0)
                        cr_h = (bp_h or {}).get("pairCreatedAt")
                        age_h = (
                            max(0.0, (time.time() * 1000.0 - float(cr_h)) / 60_000.0)
                            if cr_h
                            else 0.0
                        )
                        if age_h < 2880.0 and (mc_h <= 0 or mc_h < 3_000_000.0):
                            s_res["bundle"] = await detect_elysium_bundles(client, ca, s_res, p_addrs)
                    return s_res

                snap, fomo_h_data = await asyncio.gather(_fetch_oc(), fomo_h_task)
                if snap and snap.get("ok"):
                    _SNAP_CACHE[ca] = (time.monotonic(), snap)

            if not snap or not snap.get("ok"):
                if not answered:
                    await answer_callback_query(client, cfg, cb_id, "Не удалось загрузить холдеров")
                return

            dev_p = float(snap.get("creator_pct") or 0.0)
            t10_p = float(snap.get("people_top10_pct") or 0.0)
            f_cnt = int((fomo_h_data or {}).get("total_holders") or len(snap.get("fomo_holders") or []))
            if not answered:
                await answer_callback_query(
                    client, cfg, cb_id, f"Дев {dev_p:.1f}% · Топ-10 {t10_p:.1f}% · FOMO: {f_cnt}"
                )

            hld_bq = build_holders_blockquote(snap, ca, fomo_holders_data=fomo_h_data)
            if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
                _spawn_bg(_CLOUD_BRIDGE.push_sync(client, snapshots=[{"ca": ca, "holders_html": hld_bq}]))
            updated_html = _replace_metrics_blockquote(cached_html, hld_bq)
            cur_mk = msg.get("reply_markup") or _get_cached_alert_markup(chat_id, msg_id)
            new_mk = _patch_keyboard_action_row(cur_mk, ca, tab="holders")
            await edit_alert_smart(
                client,
                cfg,
                chat_id,
                msg_id,
                updated_html,
                reply_markup=new_mk,
                force_is_photo=msg_is_photo,
                update_canonical=False,
                active_tab="holders",
            )
            return

        if data.startswith("flw:"):
            ca = data[4:].strip().lower()
            if not ca or not msg_id:
                await answer_callback_query(client, cfg, cb_id)
                return
            cached_html = _get_cached_alert_html(chat_id, msg_id)
            if not cached_html or "<blockquote>" not in cached_html:
                await answer_callback_query(client, cfg, cb_id, "Карточка устарела (>60 алертов)")
                return
            rec = _FOMO_RADAR.tracked_alerts.get(ca) if _FOMO_RADAR is not None else None
            buyers_map = (_FOMO_RADAR.token_buyers.get(ca) or {}) if _FOMO_RADAR is not None else {}
            exited_set = (rec or {}).get("exited_handles") or set()
            exited_usd_map = (rec or {}).get("exited_usd") or {}
            inflow = sum(float(v) for v in buyers_map.values())
            outflow = sum(float(v) for v in exited_usd_map.values())
            total_w = max(len(buyers_map), len((rec or {}).get("buyers_wallets") or {}))
            holding_w = max(0, total_w - len(exited_set))
            await answer_callback_query(
                client,
                cfg,
                cb_id,
                f"Приток +{format_usd(inflow)} · Выход -{format_usd(outflow)} · Внутри {holding_w}/{total_w}",
            )

            flw_bq = build_flow_blockquote(ca, rec)
            if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
                _spawn_bg(_CLOUD_BRIDGE.push_sync(client, snapshots=[{"ca": ca, "flow_html": flw_bq}]))
            updated_html = _replace_metrics_blockquote(cached_html, flw_bq)
            cur_mk = msg.get("reply_markup") or _get_cached_alert_markup(chat_id, msg_id)
            new_mk = _patch_keyboard_action_row(cur_mk, ca, tab="flow")
            await edit_alert_smart(
                client,
                cfg,
                chat_id,
                msg_id,
                updated_html,
                reply_markup=new_mk,
                force_is_photo=msg_is_photo,
                update_canonical=False,
                active_tab="flow",
            )
            return

        if data.startswith("ref:"):
            ca = data[4:].strip().lower()
            if not ca:
                await answer_callback_query(client, cfg, cb_id)
                return
            tdata = await request_json_safe(
                client, "GET", DEX_TOKENS_URL.format(address=ca), timeout=8.0, max_retries=1
            )
            pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
            if not isinstance(pairs, list) or not pairs:
                await answer_callback_query(client, cfg, cb_id, "Нет свежих данных DexScreener")
                return
            best_pair = select_best_pair(pairs, "elysium", ca)
            if not best_pair:
                await answer_callback_query(client, cfg, cb_id, "Нет пары этого токена на Elysium")
                return
            sym = str((best_pair.get("baseToken") or {}).get("symbol") or "TOKEN")
            cur_mcap = float(best_pair.get("marketCap") or best_pair.get("fdv") or 0.0)
            liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or 0.0)
            vol_h1 = (best_pair.get("volume") or {}).get("h1")
            pc_m5 = (best_pair.get("priceChange") or {}).get("m5")
            pc_h1 = (best_pair.get("priceChange") or {}).get("h1")
            created_ms = best_pair.get("pairCreatedAt")
            age_min: float | None = (
                max(0.0, (time.time() * 1000.0 - float(created_ms)) / 60_000.0)
                if created_ms
                else None
            )
            buys, sells, buys_pct = extract_buys_sells(best_pair, age_min)

            rec = _FOMO_RADAR.tracked_alerts.get(ca) if _FOMO_RADAR is not None else None
            msg_meta = _ALERT_META_CACHE.get((str(chat_id), int(msg_id))) or {}
            entry_mcap = float(msg_meta.get("entry_mcap") or (rec or {}).get("entry_mcap") or 0.0)
            sec_text = str((rec or {}).get("sec_text") or "")
            saved_pool = str((rec or {}).get("pool_address") or "")

            delta_s, _ = _format_mc_delta(cur_mcap, entry_mcap)
            delta_toast = f" ({delta_s})" if delta_s else ""

            toast = (
                f"${sym} · MC {format_usd(cur_mcap)}{delta_toast} · "
                f"Liq {format_usd(liq_usd)} · 5m {format_pct(pc_m5)}"
            )
            await answer_callback_query(client, cfg, cb_id, toast)

            new_mc_btn = build_live_mc_button(ca, cur_mcap, entry_mcap)
            cur_mk = msg.get("reply_markup") or _get_cached_alert_markup(chat_id, msg_id)

            cached_html = _get_cached_alert_html(chat_id, msg_id)
            if cached_html and "<blockquote>" in cached_html and msg_id:
                new_mk = _patch_keyboard_action_row(cur_mk, ca, new_mc_btn=new_mc_btn, tab="overview")
                fresh_bq = build_metrics_blockquote(
                    cur_mcap,
                    liq_usd,
                    vol_h1,
                    pc_m5,
                    pc_h1,
                    age_min,
                    entry_mcap,
                    sec_text,
                    buys=buys,
                    sells=sells,
                    buys_pct=buys_pct,
                )
                updated_html = _replace_metrics_blockquote(cached_html, fresh_bq)
                fresh_png: bytes | None = None
                if msg_is_photo:
                    tier_lbl = _extract_tier_from_html(cached_html)
                    fresh_png = await _render_live_chart_for_pair(
                        client,
                        best_pair,
                        age_min,
                        entry_mcap=entry_mcap,
                        tier=tier_lbl,
                        buys_pct=buys_pct,
                        fallback_pool=saved_pool,
                    )
                await edit_alert_smart(
                    client,
                    cfg,
                    chat_id,
                    msg_id,
                    updated_html,
                    reply_markup=new_mk,
                    photo_bytes=fresh_png,
                    force_is_photo=msg_is_photo,
                    update_canonical=True,
                    active_tab="overview",
                )
            elif msg_id:
                # Карточки нет в кэше: обновляем только кнопку MC, НЕ меняя вкладку во избежание рассинхрона
                only_mc_mk = _patch_keyboard_action_row(cur_mk, ca, new_mc_btn=new_mc_btn)
                if only_mc_mk:
                    await edit_telegram_reply_markup(client, cfg, chat_id, msg_id, only_mc_mk)
            return

    await answer_callback_query(client, cfg, cb_id)


async def broadcast_alert(
    client: httpx.AsyncClient,
    cfg: Config,
    topic_slot: str,
    text: str,
    reply_markup: dict[str, Any] | None = None,
    disable_notification: bool = False,
    photo_bytes: bytes | None = None,
    meta: dict[str, Any] | None = None,
) -> list[tuple[str, int, int | None]]:
    """
    Отправляет алерт (как фото+подпись с PNG-графиком или текст) в нужную ветку закрытой группы
    (combo / vip / feed) и (если включено send_to_dm) в личку владельца.
    """
    targets: list[tuple[str, int, int | None]] = []
    has_group = bool(_GROUP_UI and _GROUP_UI.group_chat_id)
    send_dm = True if (not has_group or _GROUP_UI is None) else _GROUP_UI.send_to_dm

    if send_dm:
        used_photo = False
        dm_id: int | None = None
        if photo_bytes:
            dm_id = await send_telegram_photo(
                client,
                cfg,
                photo_bytes,
                text,
                reply_markup=reply_markup,
                disable_notification=disable_notification,
            )
            used_photo = bool(dm_id)
        if not dm_id:
            dm_id = await send_telegram_message(
                client,
                cfg,
                text,
                reply_markup=reply_markup,
                disable_notification=disable_notification,
            )
        if dm_id:
            rendered = _trim_caption_html(text) if used_photo else text
            _cache_alert_html(
                cfg.telegram_chat_id,
                dm_id,
                text,
                reply_markup,
                is_photo=used_photo,
                rendered_text=rendered,
                active_tab="overview",
                meta=meta,
            )
            targets.append((cfg.telegram_chat_id, dm_id, None))

    if has_group and _GROUP_UI is not None:
        thread_id = _GROUP_UI.topics.get(topic_slot) or _GROUP_UI.topics.get("feed")
        used_photo = False
        grp_id: int | None = None
        if photo_bytes:
            grp_id = await send_telegram_photo(
                client,
                cfg,
                photo_bytes,
                text,
                reply_markup=reply_markup,
                chat_id=_GROUP_UI.group_chat_id,
                message_thread_id=thread_id,
                disable_notification=disable_notification,
            )
            used_photo = bool(grp_id)
        if not grp_id:
            grp_id = await send_telegram_message(
                client,
                cfg,
                text,
                reply_markup=reply_markup,
                chat_id=_GROUP_UI.group_chat_id,
                message_thread_id=thread_id,
                disable_notification=disable_notification,
            )
        if grp_id:
            rendered = _trim_caption_html(text) if used_photo else text
            _cache_alert_html(
                _GROUP_UI.group_chat_id,
                grp_id,
                text,
                reply_markup,
                is_photo=used_photo,
                rendered_text=rendered,
                active_tab="overview",
                meta=meta,
            )
            targets.append((_GROUP_UI.group_chat_id, grp_id, thread_id))

    # Мгновенно пушим свежую карточку в Cloudflare D1, чтобы Edge-кнопки работали <150мс с первой секунды
    if targets and _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled and isinstance(meta, dict) and meta.get("ca"):
        ca_m = str(meta["ca"]).lower()
        em_m = float(meta.get("entry_mcap") or 0.0)
        card_rows = [
            {
                "card_key": f"{tc}:{int(tm)}",
                "ca": ca_m,
                "chat_id": str(tc),
                "msg_id": int(tm),
                "thread_id": th,
                "is_photo": _is_cached_alert_photo(tc, tm),
                "entry_mcap": em_m,
                "overview_html": _get_cached_alert_html(tc, tm) or text,
                "markup": reply_markup,
                "active_tab": "overview",
            }
            for tc, tm, th in targets
        ]
        _spawn_bg(_CLOUD_BRIDGE.push_sync(client, cards=card_rows))

    return targets


def build_digest_keyboard(active_tab: str = "coins") -> dict[str, Any]:
    """Интерактивные вкладки под закреплённым утренним дайджестом (Bot API 9.4 primary-подсветка)."""
    specs = [
        ("coins", "Монеты", BTN_ICON_CHART),
        ("traders", "Трейдеры", BTN_ICON_HOLDERS),
        ("alpha", "Shadow", BTN_ICON_FLOW),
    ]
    row: list[dict[str, Any]] = []
    for key, label, icon_id in specs:
        btn: dict[str, Any] = {
            "text": label,
            "callback_data": f"dig:{key}",
            "icon_custom_emoji_id": icon_id,
        }
        if key == active_tab:
            btn["style"] = "primary"
        row.append(btn)
    return {"inline_keyboard": [row]}


def format_digest_tab_caption(
    tab: str,
    digest: dict[str, Any],
    alpha_hunter: AlphaHunter | None = None,
) -> str:
    """Компактная HTML-подпись под инфографикой дайджеста (строго <= 1000 UTF-16 и <= 38 симв./строку в <blockquote>)."""
    date_str = str(digest.get("date_str") or datetime.now(timezone.utc).strftime("%d.%m.%Y"))
    total = int(digest.get("total_tokens") or 0)
    green = int(digest.get("green_count") or 0)
    rugs = int(digest.get("rugs") or 0)
    avg_peak = float(digest.get("avg_peak_mult") or 0.0)
    flow_24h = float(digest.get("fomo_flow_24h") or 0.0)
    whales_24h = int(digest.get("active_whales_24h") or 0)

    if tab == "traders":
        lines = [
            f"{_ui_emoji('vip')} <b>DAILY REPORT · ТРЕЙДЕРЫ ({date_str})</b>",
            "",
        ]
        snipers = (digest.get("top_snipers") or [])[:5]
        if snipers:
            bq: list[str] = []
            for i, t in enumerate(snipers, 1):
                h = str(t.get("handle") or "")
                h_lbl = (h[:12] + "…") if len(h) > 13 else h
                p_url = html.escape(_fomo_profile_url(h), quote=True)
                rugs_t = int(t.get("rugs") or 0)
                rug_s = f" ({rugs_t}р)" if rugs_t else ""
                bq.append(
                    f'{i}. <a href="{p_url}"><b>@{html.escape(h_lbl)}</b></a> · '
                    f'<code>×{float(t.get("avg_mult") or 0.0):.1f}</code> · '
                    f'{int(t.get("n") or 0)} сд.{rug_s}'
                )
            lines.append("<blockquote>" + "\n".join(bq) + "</blockquote>")
        else:
            lines.append("<blockquote><i>Недостаточно закрытых сделок для рейтинга.</i></blockquote>")

        muted = (digest.get("auto_muted") or [])[:3]
        if muted:
            m_str = ", ".join(f'@{html.escape(str(t.get("handle") or ""))}' for t in muted)
            lines.append(f"{_ui_emoji('mute')} <b>Авто-мут:</b> {m_str}")
        return _trim_caption_html("\n".join(lines), limit=1000)

    if tab == "alpha":
        s_map = (alpha_hunter.shadow_wallets if alpha_hunter else {}) or {}
        d_map = (alpha_hunter.winner_devs if alpha_hunter else {}) or {}
        fomo_cnt = len(_FOMO_DIR.by_handle) if _FOMO_DIR else 0
        lines = [
            f"{_ui_emoji('gem')} <b>DAILY REPORT · SHADOW &amp; DEVS ({date_str})</b>",
            "",
            "<blockquote>"
            f"<b>Shadow</b> <code>{len(s_map)}</code> · <b>Devs</b> <code>{len(d_map)}</code> · "
            f"<b>FOMO</b> <code>{fomo_cnt}</code>"
            "</blockquote>",
        ]
        if s_map:
            lines.append("<b>Топ Shadow-кошельков:</b>")
            ranked_s = sorted(
                s_map.items(),
                key=lambda kv: len((kv[1] or {}).get("wins") or []),
                reverse=True,
            )[:5]
            for addr, meta in ranked_s:
                wins = (meta or {}).get("wins") or []
                syms = ", ".join(f"${html.escape(str(w.get('symbol') or ''))}" for w in wins[-3:] if w.get("symbol"))
                w_url = html.escape(explorer_address_url("elysium", addr), quote=True)
                hits_lbl = _ru_plural(len(wins), "хит", "хита", "хитов")
                lines.append(
                    f'• <a href="{w_url}"><code>{addr[:6]}..{addr[-4:]}</code></a> · '
                    f"<b>{hits_lbl}</b> ({syms})"
                )
        if d_map:
            lines.append("")
            lines.append("<b>Топ Winner-девов (под прицелом):</b>")
            ranked_d = sorted(
                d_map.items(),
                key=lambda kv: float((kv[1] or {}).get("peak_mcap") or 0.0),
                reverse=True,
            )[:3]
            for d_addr, d_meta in ranked_d:
                d_url = html.escape(explorer_address_url("elysium", d_addr), quote=True)
                d_sym = html.escape(str((d_meta or {}).get("symbol") or "TOKEN"))
                d_mc = float((d_meta or {}).get("peak_mcap") or 0.0)
                lines.append(
                    f'• <a href="{d_url}"><code>{d_addr[:6]}..{d_addr[-4:]}</code></a> · '
                    f"<b>${d_sym}</b> ({format_usd(d_mc)})"
                )
        return _trim_caption_html("\n".join(lines), limit=1000)

    # tab == "coins" (дефолт)
    bq_lines = [
        f"<b>24h</b> <code>{total} сигн.</code> · <b>Плюс/Раг</b> <code>{green}/{rugs}</code>",
        f"<b>Ср. пик</b> <code>×{avg_peak:.1f}</code> · <b>Китов</b> <code>{whales_24h}</code>",
        f"<b>Приток FOMO</b> <code>{format_usd(flow_24h)}</code>",
    ]
    lines = [
        f"{_ui_emoji('combo')} <b>HEX // 00 DAILY REPORT · {date_str}</b>",
        "",
        "<blockquote>" + "\n".join(bq_lines) + "</blockquote>",
    ]
    runners = (digest.get("top_runners") or [])[:6]
    if runners:
        for i, item in enumerate(runners, 1):
            sym = html.escape(str(item.get("symbol") or "TOKEN")[:12])
            ch = str(item.get("chain_id") or "elysium")
            addr = str(item.get("token_address") or "")
            pm = float(item.get("peak_mult") or 0.0)
            em = float(item.get("entry_mcap") or 0.0)
            pk = float(item.get("peak_mcap") or 0.0)
            lm = float(item.get("last_mcap") or 0.0)
            is_rug = bool(item.get("is_rug"))
            end_mc = lm if (is_rug and lm > 0) else pk
            rug_tag = " ⚠️раг" if is_rug else ""
            f_url = html.escape(_fomo_token_url(ch, addr), quote=True)
            d_url = html.escape(f"https://dexscreener.com/{ch}/{addr}", quote=True)
            lines.append(
                f'{i}. <a href="{f_url}"><b>${sym}</b></a> <code>×{pm:.1f}</code> '
                f'({format_usd(em)}→{format_usd(end_mc)}){rug_tag} · <a href="{d_url}">Dex</a>'
            )
    else:
        lines.append("<i>За 24ч сигналов в группе пока не было.</i>")
    return _trim_caption_html("\n".join(lines), limit=1000)


async def post_and_pin_digest(
    client: httpx.AsyncClient,
    cfg: Config,
    digest_data: dict[str, Any],
) -> list[tuple[str, int, int | None]]:
    """Тихо отправляет утренний PNG-дайджест с интерактивными вкладками в FOMO COMBO и автозакрепляет его."""
    date_str = datetime.now(timezone.utc).strftime("%d.%m.%Y")
    snap = dict(digest_data)
    snap["date_str"] = date_str

    png_bytes: bytes | None = None
    try:
        png_bytes = render_digest_card_png(
            date_str=date_str,
            digest=snap,
            fomo_flow_24h=float(snap.get("fomo_flow_24h") or 0.0),
            active_whales_24h=int(snap.get("active_whales_24h") or 0),
            shadow_count=len(_ALPHA_HUNTER.shadow_wallets) if _ALPHA_HUNTER else 0,
            devs_count=len(_ALPHA_HUNTER.winner_devs) if _ALPHA_HUNTER else 0,
        )
    except Exception as exc:
        logger.warning("Ошибка рендера PNG-инфографики дайджеста: %s", exc)

    caption = format_digest_tab_caption("coins", snap, _ALPHA_HUNTER)
    markup = build_digest_keyboard("coins")

    sent = await broadcast_alert(
        client,
        cfg,
        "combo",
        caption,
        reply_markup=markup,
        disable_notification=True,
        photo_bytes=png_bytes,
    )
    if sent and _FOMO_RADAR is not None:
        _FOMO_RADAR.last_digest_snapshot = snap
        for _, t_msg_id, _ in sent:
            if hasattr(_FOMO_RADAR, "set_digest_snapshot"):
                _FOMO_RADAR.set_digest_snapshot(t_msg_id, snap)
        _FOMO_RADAR.save_state()
    if sent and _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
        digest_tabs = {
            "coins": format_digest_tab_caption("coins", snap, _ALPHA_HUNTER),
            "traders": format_digest_tab_caption("traders", snap, _ALPHA_HUNTER),
            "alpha": format_digest_tab_caption("alpha", snap, _ALPHA_HUNTER),
        }
        _spawn_bg(_CLOUD_BRIDGE.push_sync(client, kv={"digest_latest": {"date_str": date_str, "tabs": digest_tabs}}))
    if sent and _GROUP_UI is not None and _GROUP_UI.group_chat_id:
        for t_chat, t_msg_id, _ in sent:
            if t_chat == _GROUP_UI.group_chat_id:
                old_pin = int(_GROUP_UI.last_digest_pin_msg_id or 0)
                if old_pin and old_pin != t_msg_id:
                    await unpin_telegram_message(client, cfg, t_chat, old_pin)
                if await pin_telegram_message(client, cfg, t_chat, t_msg_id):
                    _GROUP_UI.last_digest_pin_msg_id = t_msg_id
                    _GROUP_UI.save()
                    await _GROUP_UI.sync_to_github(client)
                break
    return sent


def select_best_pair(pairs: list[dict[str, Any]], chain_id: str, token_address: str) -> dict[str, Any] | None:
    """Выбирает основной пул строго этого токена в нужной сети по наибольшей USD-ликвидности."""
    target_addr = token_address.lower()
    target_chain = chain_id.lower()
    matching = [
        p
        for p in pairs
        if str(p.get("chainId") or "").lower() == target_chain
        and str((p.get("baseToken") or {}).get("address") or "").lower() == target_addr
    ]
    if not matching:
        return None

    return max(
        matching,
        key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0.0),
    )


def _is_vip_handle(handle: str) -> bool:
    if _TRADER_STATS is not None:
        return _TRADER_STATS.get_tier(handle, VIP_FOMO_TRADERS, MUTED_SOLO_TRADERS) == "vip"
    return handle.strip().lower().lstrip("@") in VIP_FOMO_TRADERS


async def _apply_bg_enrichment_to_target(
    client: httpx.AsyncClient,
    cfg: Config,
    chat_id: str,
    msg_id: int,
    *,
    sec_compact: str = "",
    heavy_bundle: bool = False,
    soc_line: str | None = None,
    ai_text: str | None = None,
    ca_line: str = "",
    fallback_markup: dict[str, Any] | None = None,
    downgraded_png: bytes | None = None,
) -> None:
    """
    Потокобезопасно вклеивает фоновое обогащение (SEC, [B]-даунгрейд, соцсети, AI) в карточку:
    - НЕ перетирает свежие MC/LIQ от нажатия ref:;
    - НЕ теряет обогащение и [B]-даунгрейд, если у юзера открыта вкладка [Холдеры] или [Поток];
    - при heavy_bundle >= 20% синхронно обновляет PNG-график на tier='B'.
    """
    async with _get_msg_lock(chat_id, msg_id):
        cur_canonical = _get_cached_alert_html(chat_id, msg_id)
        if not cur_canonical or "<blockquote>" not in cur_canonical:
            return
        cur_mk = _get_cached_alert_markup(chat_id, msg_id) or fallback_markup
        if not isinstance(cur_mk, dict):
            return
        new_canonical = _patch_overview_html_with_enrichment(
            cur_canonical,
            sec_compact=sec_compact,
            heavy_bundle=heavy_bundle,
            soc_line=soc_line,
            ai_text=ai_text,
            ca_line=ca_line,
        )
        active_tab = _get_active_tab(chat_id, msg_id, cur_mk, cur_canonical)
        if active_tab == "overview":
            await edit_alert_smart(
                client,
                cfg,
                chat_id,
                msg_id,
                new_canonical,
                cur_mk,
                photo_bytes=None,
                update_canonical=True,
                active_tab="overview",
            )
        else:
            # Сохраняем обновлённый канонический Обзор (с SEC, X, AI), не сбрасывая открытую вкладку!
            _cache_alert_html(chat_id, msg_id, new_canonical, cur_mk, active_tab=active_tab)
            rendered_cur = _ALERT_RENDERED_TEXT_CACHE.get((str(chat_id), int(msg_id))) or ""
            active_bq = _extract_metrics_blockquote(rendered_cur)
            if active_bq and (soc_line or ai_text):
                display_html = _replace_metrics_blockquote(new_canonical, active_bq)
                await edit_alert_smart(
                    client,
                    cfg,
                    chat_id,
                    msg_id,
                    display_html,
                    cur_mk,
                    photo_bytes=None,
                    update_canonical=False,
                    active_tab=active_tab,
                )
        # Синхронизируем обновлённый канонический Обзор (с Дев/Топ-10/Fresh/X/AI) в Cloudflare D1
        if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
            meta_d = _ALERT_META_CACHE.get((str(chat_id), int(msg_id))) or {}
            ca_m = str(meta_d.get("ca") or "").lower()
            if ca_m:
                _spawn_bg(
                    _CLOUD_BRIDGE.push_sync(
                        client,
                        cards=[
                            {
                                "card_key": f"{chat_id}:{int(msg_id)}",
                                "ca": ca_m,
                                "chat_id": str(chat_id),
                                "msg_id": int(msg_id),
                                "is_photo": _is_cached_alert_photo(chat_id, msg_id),
                                "entry_mcap": float(meta_d.get("entry_mcap") or 0.0),
                                "overview_html": new_canonical,
                                "markup": cur_mk,
                                "active_tab": active_tab,
                            }
                        ],
                    )
                )


async def process_fomo_radar_buys(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    stats: BotRuntimeStats,
) -> None:
    """Обрабатывает живые ончейн-покупки топов FOMO и Shadow Smart на Elysium и шлёт алерты."""
    if stats.paused or not cfg.enable_fomo_radar or "elysium" not in cfg.chains:
        return

    extra_w = _ALPHA_HUNTER.shadow_wallet_set() if _ALPHA_HUNTER is not None else None
    events = await fomo_radar.poll_new_buys(client, extra_wallets=extra_w)
    for ev in events:
        token_address = str(ev["token_address"])
        t_key = token_address.lower()
        if is_ignored_token(token_address) or fomo_radar.is_token_muted(token_address):
            continue

        trader = ev["trader"]
        handle = str(trader["handle"])
        is_repeat = bool(ev.get("is_repeat_buy"))
        is_shadow = bool(ev.get("is_shadow"))
        dedupe_key = (handle.lower(), t_key)
        if not is_repeat and dedupe_key in fomo_radar._recent_alerts:
            continue

        token_data = await request_json_safe(
            client, "GET", DEX_TOKENS_URL.format(address=token_address), timeout=10.0
        )
        pairs = (token_data or {}).get("pairs") if isinstance(token_data, dict) else None
        if not isinstance(pairs, list) or not pairs:
            continue

        best_pair = select_best_pair(pairs, "elysium", token_address)
        if not best_pair:
            continue

        sym_raw = str((best_pair.get("baseToken") or {}).get("symbol") or "TOKEN")
        if is_ignored_token(token_address, sym_raw):
            continue

        price_usd = float(best_pair.get("priceUsd") or 0.0)
        liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or 0.0)
        buy_usd = float(ev["token_amount"]) * price_usd

        # Отсекаем совсем пыль (< $50) и пустые пулы (< $3K ликвидности)
        if buy_usd < 50.0 or liq_usd < 3000.0:
            continue

        now_mono = time.monotonic()
        mcap_val = float(best_pair.get("marketCap") or best_pair.get("fdv") or 0.0)

        # Ветка SHADOW SMART (проверенные алмазные кошельки вне базы FOMO, без микро-скальперов!)
        shadow_promoted_combo = False
        if is_shadow:
            w_addr = str(ev.get("wallet") or "")
            short_w = f"{w_addr[:6]}..{w_addr[-4:]}" if len(w_addr) > 12 else w_addr
            sh_label = f"Shadow {short_w}"
            # Всегда учитываем Shadow-вход (>= $50) в общем окне COMBO и трекинге выходов!
            sh_buyers = fomo_radar.token_buyers.setdefault(t_key, {})
            if not sh_buyers or t_key not in fomo_radar.token_first_buy_ts:
                fomo_radar.token_first_buy_ts[t_key] = time.time()
            sh_buyers[sh_label] = sh_buyers.get(sh_label, 0.0) + buy_usd
            fomo_radar.add_buyer_to_tracked(token_address, w_addr, sh_label)

            sent_ms_sh = fomo_radar.alerted_milestones.setdefault(t_key, set())
            already_combo = any(m >= 2 for m in sent_ms_sh)
            combo_cnt_sh = len(sh_buyers)
            next_combo_ms = (
                next((m for m in (10, 5, 2) if combo_cnt_sh >= m), None)
                if (combo_cnt_sh >= 2 and mcap_val >= 15_000.0 and sum(sh_buyers.values()) >= 500.0)
                else None
            )
            # Если Shadow-кошелёк довёл монету до нового COMBO (2/5/10) — шлём COMBO вместо соло-дубля!
            if next_combo_ms is not None and next_combo_ms not in sent_ms_sh:
                handle = sh_label
                is_shadow = False
                shadow_promoted_combo = True
            else:
                # Соло SHADOW SMART: порог $200+ (как VIP), без дубля, если монета уже в COMBO
                if buy_usd < 200.0 or liq_usd < 5000.0 or is_repeat or already_combo:
                    continue
                shadow_meta = _ALPHA_HUNTER.lookup_shadow(w_addr) if _ALPHA_HUNTER else None
                prev_wins = [f"${x.get('symbol')}" for x in ((shadow_meta or {}).get("wins") or [])[-4:] if x.get("symbol")]
                wins_str = ", ".join(prev_wins) if prev_wins else "ранние иксы Elysium"
                symbol = html.escape(sym_raw)
                mcap = best_pair.get("marketCap") or best_pair.get("fdv")
                vol_h1 = (best_pair.get("volume") or {}).get("h1")
                pc_m5 = (best_pair.get("priceChange") or {}).get("m5")
                pc_h1 = (best_pair.get("priceChange") or {}).get("h1")
                created_ms = best_pair.get("pairCreatedAt")
                age_min: float | None = (
                    max(0.0, (time.time() * 1000.0 - float(created_ms)) / 60_000.0)
                    if created_ms
                    else None
                )
                w_url = html.escape(explorer_address_url("elysium", w_addr), quote=True)
                has_lp_risk = await check_elysium_v4_lp_trap(client, token_address)
                links = extract_links({}, best_pair)
                buys, sells, buys_pct = extract_buys_sells(best_pair, age_min)
                existing_sec = str((fomo_radar.tracked_alerts.get(t_key) or {}).get("sec_text") or "")
                s_head = [
                    f"{_ui_emoji('vip')} <b>SHADOW SMART · ${symbol}</b>",
                    f'{_ui_emoji("user")} <a href="{w_url}"><b>Shadow {html.escape(short_w)}</b></a> · <b>{format_usd(buy_usd)}</b> <i>(ранний в {html.escape(wins_str)})</i>',
                ]
                if has_lp_risk:
                    s_head.append(f"{_ui_emoji('alert')} <b>РИСК вывода LP</b>")
                s_head.append(
                    "\n"
                    + build_metrics_blockquote(
                        mcap,
                        liq_usd,
                        vol_h1,
                        pc_m5,
                        pc_h1,
                        age_min,
                        sec_text=existing_sec,
                        buys=buys,
                        sells=sells,
                        buys_pct=buys_pct,
                    )
                )
                soc_s = format_socials_inline(links)
                if soc_s:
                    s_head.append(soc_s)
                ca_line = f"<code>{html.escape(token_address)}</code>"
                dex_url = str(best_pair.get("url") or f"https://dexscreener.com/elysium/{token_address}")
                tx_url = explorer_tx_url("elysium", str(ev.get("tx_hash") or ""))
                s_markup = build_pro_keyboard(
                    cfg=cfg,
                    token_address=token_address,
                    dex_url=dex_url,
                    tx_url=tx_url,
                    cur_mcap=mcap,
                    entry_mcap=mcap_val,
                    topic_slot="vip",
                    token_muted=fomo_radar.is_token_muted(token_address),
                )
                s_chart_png = await _render_live_chart_for_pair(
                    client,
                    best_pair,
                    age_min,
                    entry_mcap=mcap_val,
                    buys_pct=buys_pct,
                )
                s_targets = await broadcast_alert(
                    client,
                    cfg,
                    "vip",
                    "\n".join(s_head + [ca_line]),
                    s_markup,
                    photo_bytes=s_chart_png,
                    meta={"entry_mcap": mcap_val, "ca": t_key},
                )
                if s_targets:
                    fomo_radar._recent_alerts[dedupe_key] = now_mono
                    sent_ms_sh.add(1)
                    stats.alerts_sent += 1
                    fomo_radar.mark_token_activity(token_address, is_mature=(age_min is not None and age_min >= 2880.0))
                    if _TRADER_STATS is not None and mcap_val > 0:
                        _TRADER_STATS.mark_alerted("elysium", token_address, sym_raw, mcap_val, alert_liq=liq_usd)
                    fomo_radar.register_alert_for_exit_tracking(
                        token_address=token_address,
                        symbol=sym_raw,
                        entry_mcap=mcap_val,
                        targets=s_targets,
                        buyer_wallet=w_addr,
                        handle=sh_label,
                        pool_address=str(best_pair.get("pairAddress") or ""),
                    )
                    _spawn_bg(
                        _bg_attach_dev_and_bundle(
                            client, cfg, s_targets, token_address, best_pair, pairs, age_min, buys, sells, buys_pct, entry_mcap=mcap_val
                        )
                    )
                    logger.info("🕵️ SHADOW SMART алерт: %s -> $%s ($%.0f)", short_w, sym_raw, buy_usd)
                continue

        buyers_map = fomo_radar.token_buyers.setdefault(t_key, {})
        if not shadow_promoted_combo:
            if not buyers_map or t_key not in fomo_radar.token_first_buy_ts:
                fomo_radar.token_first_buy_ts[t_key] = time.time()
            buyers_map[handle] = buyers_map.get(handle, 0.0) + buy_usd
            fomo_radar.add_buyer_to_tracked(token_address, str(ev.get("wallet") or ""), handle)

        # Всегда фиксируем вход в движок авто-статистики (кроме Shadow-адресов)
        if _TRADER_STATS is not None and mcap_val > 0 and not is_repeat and not shadow_promoted_combo:
            _TRADER_STATS.record_entry(
                "elysium", token_address, sym_raw, handle, mcap_val, buy_usd, entry_liq=liq_usd
            )

        combo_count = len(buyers_map)
        sent_milestones = fomo_radar.alerted_milestones.setdefault(t_key, set())
        if _TRADER_STATS is not None:
            tier = _TRADER_STATS.get_tier(handle, VIP_FOMO_TRADERS, MUTED_SOLO_TRADERS)
            is_vip = tier == "vip"
            is_muted_solo = tier == "muted"
            avg_buy_u, calls_n = _TRADER_STATS.get_avg_buy_usd(handle)
        else:
            h_low = handle.lower()
            is_vip = h_low in VIP_FOMO_TRADERS
            is_muted_solo = h_low in MUTED_SOLO_TRADERS
            avg_buy_u, calls_n = 0.0, 0
        if _GROUP_UI is not None and _GROUP_UI.is_trader_muted(handle):
            is_muted_solo = True

        # Детектор убеждённости (Conviction Size): сайз >= 3x от обычного среднего чека и >= $600
        cum_buy_usd = float(buyers_map.get(handle, buy_usd))
        size_mult = (buy_usd / avg_buy_u) if (calls_n >= 4 and avg_buy_u >= 80.0) else 0.0
        is_conviction = bool(size_mult >= 3.0 and buy_usd >= 600.0 and not is_muted_solo)

        # Авто-реплай докупки (DCA) от VIP-кита по уже алертованной монете (со звуком, кулдаун 3 мин, от $300)
        if is_repeat:
            rec = fomo_radar.tracked_alerts.get(t_key)
            if rec is not None and rec.get("targets"):
                last_dca = fomo_radar._recent_dca.get(dedupe_key, 0.0)
                if (
                    is_vip
                    and buy_usd >= 300.0
                    and not fomo_radar.is_token_muted(token_address)
                    and (now_mono - last_dca) >= 180.0
                ):
                    fomo_radar._recent_dca[dedupe_key] = now_mono
                    fomo_radar.save_state()
                    sym_esc = html.escape(sym_raw)
                    prof_esc = html.escape(_fomo_profile_url(handle), quote=True)
                    tx_esc = html.escape(explorer_tx_url("elysium", str(ev.get("tx_hash") or "")), quote=True)
                    dca_text = (
                        f"{_ui_emoji('vip')} <b>DCA · ${sym_esc}</b>  "
                        f'<a href="{prof_esc}"><b>@{html.escape(handle)}</b></a> <code>+{format_usd(buy_usd)}</code>\n'
                        f"<blockquote>"
                        f"<b>Всего</b> <code>{format_usd(cum_buy_usd)}</code> · <b>MC</b> <code>{format_usd(mcap_val)}</code> · "
                        f'<a href="{tx_esc}">Tx</a>'
                        f"</blockquote>"
                    )
                    for t_chat, t_reply_id, t_thread_id in _reply_targets_for(fomo_radar, token_address, rec.get("targets")):
                        await send_telegram_message(
                            client,
                            cfg,
                            dca_text,
                            chat_id=t_chat,
                            reply_to_message_id=t_reply_id,
                            message_thread_id=t_thread_id,
                        )
                    logger.info("➕ VIP DCA реплай: @%s добрал $%s (+$%.0f)", handle, sym_raw, buy_usd)
                continue
            # Если первый вход был мелким тестом (< порога) и алерт ещё НЕ выходил — проверяем добор по порогу ниже!
            if 1 in sent_milestones or is_muted_solo:
                continue

        # Чистые пороги (отсекаем шум и не дублируем монету в FEED/VIP после выхода в COMBO!):
        # - VIP SMART / Conviction (3x+ от чека): от $200
        # - LIVE FEED (обычные FOMO-киты): от $1,000
        # - FOMO COMBO (2 / 5 / 10 китов): MCap >= $15K и сумма >= $500
        already_combo = any(m >= 2 for m in sent_milestones)
        if combo_count == 1:
            if is_muted_solo or 1 in sent_milestones or already_combo:
                continue
            solo_floor = 200.0 if (is_vip or is_conviction) else max(cfg.min_fomo_buy_usd, 1000.0)
            effective_buy = cum_buy_usd
            if effective_buy < solo_floor:
                continue
            milestone = 1
            display_buy_usd = effective_buy
        else:
            if mcap_val < 15_000.0 or sum(buyers_map.values()) < 500.0:
                continue
            milestone = next((m for m in (10, 5, 2) if combo_count >= m), None)
            if milestone is None or milestone in sent_milestones:
                continue
            display_buy_usd = buy_usd

        base = best_pair.get("baseToken") or {}
        symbol = html.escape(str(base.get("symbol") or "TOKEN"))
        mcap = best_pair.get("marketCap") or best_pair.get("fdv")
        vol_h1 = (best_pair.get("volume") or {}).get("h1")
        pc_m5 = (best_pair.get("priceChange") or {}).get("m5")
        pc_h1 = (best_pair.get("priceChange") or {}).get("h1")
        created_ms = best_pair.get("pairCreatedAt")
        age_min = (
            max(0.0, (time.time() * 1000.0 - float(created_ms)) / 60_000.0)
            if created_ms
            else None
        )

        followers_n = int(trader.get("followers") or 0)
        pnl_30d = trader.get("pnl_30d") or trader.get("pnl_7d") or trader.get("pnl_all")
        pnl_badge = f"PnL {format_usd(float(pnl_30d))}" if pnl_30d and float(pnl_30d) > 0 else ""

        has_lp_risk = await check_elysium_v4_lp_trap(client, token_address)
        links = extract_links({}, best_pair)
        buys, sells, buys_pct = extract_buys_sells(best_pair, age_min)
        elapsed_s = (
            max(0.0, time.time() - float(fomo_radar.token_first_buy_ts.get(t_key) or time.time()))
            if combo_count >= 2
            else 9999.0
        )
        sig_tier, _ = compute_signal_score(
            combo_count=combo_count,
            elapsed_s=elapsed_s,
            is_vip=is_vip,
            is_conviction=is_conviction,
            buy_usd=display_buy_usd,
            liq_usd=liq_usd,
            mcap_val=mcap_val,
            buys_pct=buys_pct,
            has_lp_risk=has_lp_risk,
            has_socials=bool(links),
        )

        if combo_count >= 2:
            if elapsed_s < 60.0:
                speed_lbl = "<1м"
            elif elapsed_s < 3600.0:
                speed_lbl = f"{int(round(elapsed_s / 60.0))}м"
            else:
                speed_lbl = f"{elapsed_s / 3600.0:.1f}ч"
            combo_title = "FAST COMBO" if elapsed_s <= 300.0 else "COMBO"
            header = f"{_ui_emoji('combo')} <b>{combo_title} · ${symbol}</b>  <i>{_ru_whales(combo_count)} · {speed_lbl}</i>"
            topic_slot = "combo"
        elif is_vip or is_conviction:
            conv_hdr = f"  <i>Сайз ×{size_mult:.1f}</i>" if is_conviction else ""
            header = f"{_ui_emoji('vip')} <b>VIP SMART · ${symbol}</b>{conv_hdr}"
            topic_slot = "vip"
        else:
            header = f"{_ui_emoji('whale')} <b>SMART BUY · ${symbol}</b>"
            topic_slot = "feed"

        if handle.lower().startswith("shadow "):
            fomo_prof_url = html.escape(explorer_address_url("elysium", str(ev.get("wallet") or "")), quote=True)
            actor_disp = f"<b>{html.escape(handle)}</b>"
        else:
            fomo_prof_url = html.escape(_fomo_profile_url(handle), quote=True)
            actor_disp = f"<b>@{html.escape(handle)}</b>"
        vip_tag = f" {_ui_emoji('vip')}" if is_vip else ""
        avg_badge = _TRADER_STATS.format_badge(handle) if _TRADER_STATS is not None else ""
        meta_parts: list[str] = []
        if followers_n > 0:
            meta_parts.append(f"{format_compact_num(followers_n)} sub")
        if avg_badge:
            meta_parts.append(avg_badge)
        elif pnl_badge:
            meta_parts.append(pnl_badge)
        meta_suffix = f' <i>({" · ".join(meta_parts)})</i>' if meta_parts else ""

        head_prefix: list[str] = [
            header,
            f'{_ui_emoji("user")} <a href="{fomo_prof_url}">{actor_disp}</a>{vip_tag} · <b>{format_usd(display_buy_usd)}</b>{meta_suffix}',
        ]
        if is_conviction and combo_count >= 2:
            head_prefix.append(
                f"{_ui_emoji('combo')} <b>Сайз ×{size_mult:.1f}</b> <i>(обычно {format_usd(avg_buy_u)})</i>"
            )
        if combo_count >= 2:
            total_combo_u = sum(buyers_map.values())
            ranked_buyers = sorted(buyers_map.items(), key=lambda x: x[1], reverse=True)
            buyer_items = [
                (
                    f"<b>{html.escape(h)}</b> {format_usd(u)}"
                    if h.lower().startswith("shadow ")
                    else f'<a href="{html.escape(_fomo_profile_url(h), quote=True)}">@{html.escape(h)}</a>{"⭐️" if _is_vip_handle(h) else ""} {format_usd(u)}'
                )
                for h, u in ranked_buyers[:8]
            ]
            extra_cnt = len(ranked_buyers) - len(buyer_items)
            if combo_count >= 4:
                # 4+ китов прячем в нативный сворачиваемый <blockquote expandable>, чтобы карточка не раздувалась
                pairs_lines = [
                    " · ".join(buyer_items[j : j + 2]) for j in range(0, len(buyer_items), 2)
                ]
                if extra_cnt > 0:
                    pairs_lines.append(f"<i>+ ещё {extra_cnt}</i>")
                head_prefix.append(
                    f"<blockquote expandable><b>Внутри ({format_usd(total_combo_u)}):</b>\n"
                    + "\n".join(pairs_lines)
                    + "</blockquote>"
                )
            else:
                head_prefix.append(
                    f"{_ui_emoji('gem')} <b>Внутри ({format_usd(total_combo_u)}):</b> " + " · ".join(buyer_items)
                )
        if has_lp_risk:
            head_prefix.append(f"{_ui_emoji('alert')} <b>РИСК вывода LP</b>")

        existing_rec = fomo_radar.tracked_alerts.get(t_key) or {}
        existing_sec = str(existing_rec.get("sec_text") or "")
        existing_creator = str(existing_rec.get("creator_wallet") or "")
        metrics_block = build_metrics_blockquote(
            mcap,
            liq_usd,
            vol_h1,
            pc_m5,
            pc_h1,
            age_min,
            sec_text=existing_sec,
            buys=buys,
            sells=sells,
            buys_pct=buys_pct,
        )
        initial_socials = format_socials_inline(links)
        ca_line = f"<code>{html.escape(token_address)}</code>"

        dex_url = str(best_pair.get("url") or f"https://dexscreener.com/elysium/{token_address}")
        tx_url = explorer_tx_url("elysium", str(ev.get("tx_hash") or ""))
        reply_markup_obj = build_pro_keyboard(
            cfg=cfg,
            token_address=token_address,
            dex_url=dex_url,
            tx_url=tx_url,
            cur_mcap=mcap,
            entry_mcap=mcap_val,
            topic_slot=topic_slot,
            handle=handle,
            token_muted=fomo_radar.is_token_muted(token_address),
            trader_muted=bool(_GROUP_UI and _GROUP_UI.is_trader_muted(handle)),
        )

        # ТУРБО-РЕЖИМ: отправляем Pro-карточку со свечным PNG-графиком без ожидания Twitter, ончейна и Gemini!
        init_parts = list(head_prefix)
        init_parts.append(("\n" if not head_prefix[-1].endswith("</blockquote>") else "") + metrics_block)
        if initial_socials:
            init_parts.append(initial_socials)
        init_parts.append(ca_line)
        initial_text = "\n".join(init_parts)

        chart_png = await _render_live_chart_for_pair(
            client,
            best_pair,
            age_min,
            entry_mcap=mcap_val,
            tier=sig_tier,
            buys_pct=buys_pct,
        )
        sent_targets = await broadcast_alert(
            client,
            cfg,
            topic_slot,
            initial_text,
            reply_markup_obj,
            photo_bytes=chart_png,
            meta={"entry_mcap": mcap_val, "ca": t_key},
        )
        if sent_targets:
            sent_milestones.add(milestone)
            fomo_radar._recent_alerts[dedupe_key] = now_mono
            fomo_radar.mark_token_activity(token_address, is_mature=(age_min is not None and age_min >= 2880.0))
            stats.alerts_sent += 1
            if _TRADER_STATS is not None and mcap_val > 0:
                _TRADER_STATS.mark_alerted(
                    "elysium", token_address, sym_raw, mcap_val, alert_liq=liq_usd
                )
            fomo_radar.register_alert_for_exit_tracking(
                token_address=token_address,
                symbol=str(base.get("symbol") or "TOKEN"),
                entry_mcap=mcap_val,
                targets=sent_targets,
                buyer_wallet=str(ev.get("wallet") or ""),
                handle=handle,
                pool_address=str(best_pair.get("pairAddress") or ""),
            )
            logger.info(
                "🐋 Мгновенный FOMO BUY алерт: @%s -> $%s ($%.0f, [%s], milestone=%d, topic=%s, chart=%s)",
                handle,
                sym_raw,
                display_buy_usd,
                sig_tier,
                milestone,
                topic_slot,
                "png" if chart_png else "txt",
            )

            # Крупные монеты ($400K+) отдаём в AlphaHunter (фильтрация по peak_mult/возрасту внутри AlphaHunter)
            if _ALPHA_HUNTER is not None and mcap_val >= 400_000.0:
                _spawn_bg(
                    _ALPHA_HUNTER.analyze_winner_token(
                        client, token_address, sym_raw, mcap_val, 1.0, _FOMO_DIR
                    )
                )

            # В фоне тихо вклеиваем в исходный алерт: SEC + Анти-бандл + X + ИИ-сводку (без потери ref:/вкладок!)
            want_ai = bool(
                cfg.enable_ai_audit
                and milestone in (1, 2)
                and t_key not in _AUTO_AI_SUMMARY_SENT
                and not fomo_radar.has_ai_sent(token_address)
            )
            want_onchain = bool(
                cfg.enable_launch_check
                and (milestone in (1, 2) or not existing_sec or not existing_creator)
            )
            want_tw = bool(links.get("twitter"))
            if want_ai or want_tw or want_onchain:
                if want_ai:
                    _AUTO_AI_SUMMARY_SENT.add(t_key)
                    fomo_radar.mark_ai_sent(token_address)

                pair_addrs = {
                    str(p.get("pairAddress") or "").lower()
                    for p in pairs
                    if p.get("pairAddress")
                }

                async def _bg_enrich(
                    _targets: list[tuple[str, int, int | None]] = sent_targets,
                    _ca_line: str = ca_line,
                    _markup: dict[str, Any] = reply_markup_obj,
                    _pair: dict[str, Any] = best_pair,
                    _links: dict[str, str] = links,
                    _age: float | None = age_min,
                    _addr: str = token_address,
                    _mcap: Any = mcap,
                    _entry_mc: float = mcap_val,
                    _bpct: int | None = buys_pct,
                    _do_ai: bool = want_ai,
                    _do_oc: bool = want_onchain,
                    _do_fh: bool = bool(combo_count >= 2 and cfg.fomo_api_key and _FOMO_DIR is not None),
                    _p_addrs: set[str] = pair_addrs,
                ) -> None:
                    try:
                        tw_task = fetch_twitter_info(client, _links.get("twitter", ""), _addr)
                        oc_task = (
                            fetch_elysium_deep_snapshot(client, _addr, _p_addrs, _FOMO_DIR)
                            if _do_oc
                            else asyncio.sleep(0, result=None)
                        )
                        fh_task = (
                            _FOMO_DIR.fetch_token_fomo_holders(
                                client, _addr, cfg.fomo_api_key, limit=10, is_auto=True, radar=_FOMO_RADAR
                            )
                            if (_do_fh and _FOMO_DIR is not None)
                            else asyncio.sleep(0, result=None)
                        )
                        (tw_line, tw_ai), snap, _fh_res = await asyncio.gather(tw_task, oc_task, fh_task)
                        sec_compact = ""
                        heavy_bundle = False
                        age_f = float(_age or 0.0)
                        if isinstance(snap, dict) and snap.get("ok"):
                            if _FOMO_RADAR is not None and snap.get("creator"):
                                _FOMO_RADAR.set_token_dev_meta(
                                    _addr,
                                    str(snap.get("creator") or ""),
                                    int(snap.get("total_supply") or 0),
                                )
                            mc_f_bg = float(_mcap or 0.0)
                            if age_f < 2880.0 and (mc_f_bg <= 0 or mc_f_bg < 3_000_000.0):
                                snap["bundle"] = await detect_elysium_bundles(client, _addr, snap, _p_addrs)
                                heavy_bundle = float((snap.get("bundle") or {}).get("pct") or 0.0) >= 20.0
                            _SNAP_CACHE[_addr.lower()] = (time.monotonic(), snap)
                            sec_compact = format_sec_compact(snap)
                            if sec_compact and _FOMO_RADAR is not None:
                                _FOMO_RADAR.set_token_sec_text(_addr, sec_compact)
                            if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
                                hld_html = build_holders_blockquote(snap, _addr, fomo_holders_data=_fh_res)
                                flw_html = build_flow_blockquote(_addr, _FOMO_RADAR.tracked_alerts.get(_addr.lower()) if _FOMO_RADAR else None)
                                _spawn_bg(
                                    _CLOUD_BRIDGE.push_sync(
                                        client,
                                        snapshots=[{"ca": _addr.lower(), "holders_html": hld_html, "flow_html": flw_html}],
                                    )
                                )

                        ai_text = None
                        if _do_ai:
                            res_ai = await run_ai_audit(client, cfg, {}, _pair, _links, age_f, stats, tw_ai)
                            if (
                                res_ai
                                and not res_ai.startswith("⚠️")
                                and res_ai.strip().upper() != "SKIP"
                            ):
                                ai_text = re.sub(r"\s+", " ", res_ai.replace("**", "")).strip()
                        if not tw_line and not ai_text and not sec_compact and not heavy_bundle:
                            return

                        soc_line = format_socials_inline(_links, tw_line) if tw_line else None
                        downgraded_png: bytes | None = None
                        if heavy_bundle and any(_is_cached_alert_photo(tc, tm) for tc, tm, _ in _targets):
                            downgraded_png = await _render_live_chart_for_pair(
                                client,
                                _pair,
                                _age,
                                entry_mcap=_entry_mc,
                                tier="B",
                                buys_pct=_bpct,
                            )
                        for t_chat, t_msg_id, _ in _targets:
                            await _apply_bg_enrichment_to_target(
                                client,
                                cfg,
                                t_chat,
                                t_msg_id,
                                sec_compact=sec_compact,
                                heavy_bundle=heavy_bundle,
                                soc_line=soc_line,
                                ai_text=ai_text,
                                ca_line=_ca_line,
                                fallback_markup=_markup,
                                downgraded_png=downgraded_png,
                            )
                    except Exception as exc:
                        logger.debug("Фоновое обогащение FOMO-алерта не удалось: %s", _redact_secrets(exc))

                _spawn_bg(_bg_enrich())


async def _bg_attach_dev_and_bundle(
    client: httpx.AsyncClient,
    cfg: Config,
    targets: list[tuple[str, int, int | None]],
    token_address: str,
    best_pair: dict[str, Any],
    pairs: list[dict[str, Any]],
    age_min: float | None,
    buys: int = 0,
    sells: int = 0,
    buys_pct: int | None = None,
    entry_mcap: float = 0.0,
) -> None:
    """Лёгкий фоновый скан для SHADOW / THESIS / WS / WINNER DEV карточек: DEV DUMP + Анти-бандл + [B] PNG."""
    try:
        ca = token_address.lower()
        p_addrs = {str(p.get("pairAddress") or "").lower() for p in pairs if p.get("pairAddress")}
        snap = await fetch_elysium_deep_snapshot(client, ca, p_addrs, _FOMO_DIR)
        if not (isinstance(snap, dict) and snap.get("ok")):
            return
        if _FOMO_RADAR is not None and snap.get("creator"):
            _FOMO_RADAR.set_token_dev_meta(ca, str(snap.get("creator") or ""), int(snap.get("total_supply") or 0))
        mcap = best_pair.get("marketCap") or best_pair.get("fdv")
        mc_f = float(mcap or 0.0)
        age_f = float(age_min or 0.0)
        heavy_bundle = False
        if age_f < 2880.0 and (mc_f <= 0 or mc_f < 3_000_000.0):
            snap["bundle"] = await detect_elysium_bundles(client, ca, snap, p_addrs)
            heavy_bundle = float((snap.get("bundle") or {}).get("pct") or 0.0) >= 20.0
        _SNAP_CACHE[ca] = (time.monotonic(), snap)
        sec_compact = format_sec_compact(snap)
        if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
            hld_html = build_holders_blockquote(snap, ca)
            flw_html = build_flow_blockquote(ca, _FOMO_RADAR.tracked_alerts.get(ca) if _FOMO_RADAR else None)
            _spawn_bg(
                _CLOUD_BRIDGE.push_sync(
                    client,
                    snapshots=[{"ca": ca, "holders_html": hld_html, "flow_html": flw_html}],
                )
            )
        if not sec_compact and not heavy_bundle:
            return
        if sec_compact and _FOMO_RADAR is not None:
            _FOMO_RADAR.set_token_sec_text(ca, sec_compact)
        downgraded_png: bytes | None = None
        if heavy_bundle and any(_is_cached_alert_photo(tc, tm) for tc, tm, _ in targets):
            downgraded_png = await _render_live_chart_for_pair(
                client,
                best_pair,
                age_min,
                entry_mcap=entry_mcap or mc_f,
                tier="B",
                buys_pct=buys_pct,
            )
        for t_chat, t_msg_id, _ in targets:
            await _apply_bg_enrichment_to_target(
                client,
                cfg,
                t_chat,
                t_msg_id,
                sec_compact=sec_compact,
                heavy_bundle=heavy_bundle,
                downgraded_png=downgraded_png,
            )
    except Exception as exc:
        logger.debug("Фоновый скан дева/бандла (%s): %s", token_address[:10], _redact_secrets(exc))


def _reply_targets_for(
    fomo_radar: ElysiumFomoRadar | None,
    token_address: str,
    fallback_targets: list[tuple[str, int, int | None]] | None = None,
) -> list[tuple[str, int, int | None]]:
    """Возвращает строго 1 приоритетную цель для реплая на каждый chat_id (combo > vip > feed, самый свежий msg_id)."""
    topics_map = _GROUP_UI.topics if _GROUP_UI is not None else None
    if fomo_radar is not None and hasattr(fomo_radar, "get_primary_reply_targets"):
        primary = fomo_radar.get_primary_reply_targets(token_address, topics_map)
        if primary:
            return primary
    if not fallback_targets:
        return []
    seen_c: dict[str, tuple[str, int, int | None]] = {}
    for t in fallback_targets:
        if isinstance(t, (list, tuple)) and len(t) >= 2:
            c_id = str(t[0])
            m_id = int(t[1])
            th_id = int(t[2]) if len(t) >= 3 and t[2] is not None else None
            prev = seen_c.get(c_id)
            if prev is None or m_id > prev[1]:
                seen_c[c_id] = (c_id, m_id, th_id)
    return list(seen_c.values())


async def process_fomo_radar_exits(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    stats: BotRuntimeStats,
) -> None:
    """Отслеживает продажи (Smart Exit / громкий MASS EXIT / громкий DEV DUMP / DEV MOVE) по алертованным монетам."""
    if stats.paused or not cfg.enable_fomo_radar or "elysium" not in cfg.chains:
        return

    exit_events = await fomo_radar.poll_new_exits(client)
    for ev in exit_events:
        token_address = str(ev["token_address"])
        handle = str(ev["handle"])
        alert_meta = ev["alert_meta"]
        targets = _reply_targets_for(fomo_radar, token_address, alert_meta.get("targets") or [])
        if not targets:
            continue
        is_dev_transfer = bool(ev.get("is_dev_transfer"))
        is_dev_dump = bool(ev.get("is_dev_dump"))
        tx_hash = str(ev.get("tx_hash") or "")

        token_data = await request_json_safe(
            client, "GET", DEX_TOKENS_URL.format(address=token_address), timeout=10.0
        )
        pairs = (token_data or {}).get("pairs") if isinstance(token_data, dict) else None
        best_pair = (
            select_best_pair(pairs, "elysium", token_address)
            if isinstance(pairs, list) and pairs
            else None
        )
        if not best_pair and not is_dev_transfer:
            continue

        price_usd = float((best_pair or {}).get("priceUsd") or 0.0)
        sell_usd = float(ev["token_amount"]) * price_usd
        cur_mcap = float((best_pair or {}).get("marketCap") or (best_pair or {}).get("fdv") or 0.0)
        entry_mcap = float(alert_meta.get("entry_mcap") or 0.0)
        sym_raw = str(alert_meta.get("symbol") or ((best_pair or {}).get("baseToken") or {}).get("symbol") or "TOKEN")
        sym = html.escape(sym_raw)

        delta_s, _ = _format_mc_delta(cur_mcap, entry_mcap)
        mult_str = f" (<b>{delta_s}</b>)" if delta_s else ""
        tx_url = explorer_tx_url("elysium", tx_hash)
        tx_esc = html.escape(tx_url, quote=True)

        # ── ВЕТКА 1A: ГРОМКИЙ DEV MOVE (прямой перевод девом >= 2% supply на EOA без свапа) ──
        if is_dev_transfer:
            dumped_pct = float(ev.get("dumped_pct") or 0.0)
            rem_pct = float(ev.get("dev_remaining_pct") or 0.0)
            has_supply = bool(ev.get("has_supply", bool(alert_meta.get("total_supply_raw"))))
            if dumped_pct < 2.0:
                continue
            dev_w = str(ev.get("wallet") or "")
            dev_url = html.escape(explorer_address_url("elysium", dev_w), quote=True)
            usd_bit = f" · {format_usd(sell_usd)}" if sell_usd >= 1.0 else ""
            rem_part = f" · <b>Ост.</b> <code>{rem_pct:.1f}%</code>" if has_supply else ""
            mc_bit = f"<b>MC</b> <code>{format_usd(cur_mcap)}</code>{mult_str} · " if cur_mcap > 0 else ""
            text = (
                f"{_ui_emoji('alert')} <b>DEV MOVE · ${sym}</b>  "
                f"<code>-{dumped_pct:.1f}%{usd_bit}</code>\n"
                f"<blockquote>"
                f'<b>Дев</b> <a href="{dev_url}">{dev_w[:6]}..{dev_w[-4:]}</a>{rem_part}\n'
                f'{mc_bit}<a href="{tx_esc}">Tx</a>'
                f"</blockquote>"
            )
            for t_chat, t_reply_id, t_thread_id in targets:
                await send_telegram_message(
                    client,
                    cfg,
                    text,
                    chat_id=t_chat,
                    reply_to_message_id=t_reply_id,
                    message_thread_id=t_thread_id,
                    disable_notification=False,
                )
            if hasattr(fomo_radar, "commit_dev_dump"):
                fomo_radar.commit_dev_dump(token_address, tx_hash)
            fomo_radar.save_state()
            logger.info("🚨 Громкий DEV MOVE: дев $%s перевёл %.1f%% ($%.0f)", sym_raw, dumped_pct, sell_usd)
            continue

        # ── ВЕТКА 1B: ГРОМКИЙ DEV DUMP (слив девом >= 1% supply или >= $300, в т.ч. накопительно за 15м) ──
        if is_dev_dump:
            dumped_pct = float(ev.get("dumped_pct") or 0.0)
            rem_pct = float(ev.get("dev_remaining_pct") or 0.0)
            has_supply = bool(ev.get("has_supply", bool(alert_meta.get("total_supply_raw"))))
            now_ts = time.time()
            buf = [
                x
                for x in (alert_meta.get("dev_dump_buf") or [])
                if isinstance(x, list) and len(x) >= 4 and (now_ts - float(x[0])) <= 900.0
            ]
            seen_buf_txs = {str(x[1]).lower() for x in buf}
            if tx_hash.lower() not in seen_buf_txs:
                buf.append([now_ts, tx_hash, round(sell_usd, 1), round(dumped_pct, 2)])
            alert_meta["dev_dump_buf"] = buf[-15:]

            cum_usd = sum(float(x[2]) for x in buf)
            cum_pct = sum(float(x[3]) for x in buf)
            is_cum = len(buf) > 1
            if cum_usd < 300.0 and cum_pct < 1.0:
                continue

            dev_w = str(ev.get("wallet") or "")
            dev_url = html.escape(explorer_address_url("elysium", dev_w), quote=True)
            pct_show = cum_pct if is_cum else dumped_pct
            usd_show = cum_usd if is_cum else sell_usd
            pct_tag = f"-{pct_show:.1f}% · " if pct_show >= 0.1 else ""
            cum_suffix = " (15м)" if is_cum else ""
            rem_part = f" · <b>Ост.</b> <code>{rem_pct:.1f}%</code>" if has_supply else ""
            text = (
                f"{_ui_emoji('alert')} <b>DEV DUMP · ${sym}</b>  "
                f"<code>{pct_tag}-{format_usd(usd_show)}{cum_suffix}</code>\n"
                f"<blockquote>"
                f'<b>Дев</b> <a href="{dev_url}">{dev_w[:6]}..{dev_w[-4:]}</a>{rem_part}\n'
                f'<b>MC</b> <code>{format_usd(cur_mcap)}</code>{mult_str} · <a href="{tx_esc}">Tx</a>'
                f"</blockquote>"
            )
            for t_chat, t_reply_id, t_thread_id in targets:
                await send_telegram_message(
                    client,
                    cfg,
                    text,
                    chat_id=t_chat,
                    reply_to_message_id=t_reply_id,
                    message_thread_id=t_thread_id,
                    disable_notification=False,
                )
            if hasattr(fomo_radar, "commit_dev_dump"):
                for item_b in buf:
                    fomo_radar.commit_dev_dump(token_address, str(item_b[1]))
            alert_meta["dev_dump_buf"] = []
            fomo_radar.save_state()
            logger.info("🚨 Громкий DEV DUMP: дев $%s слил %.1f%% ($%.0f, buf=%d)", sym_raw, pct_show, usd_show, len(buf))
            continue

        # ── ВЕТКА 2: ВЫХОД КИТА (обычный тихий EXIT или громкий MASS EXIT при 2+ за 10м) ──
        # Динамический порог: на крупных монетах от $5M не спамим мелкими продажами по $200–$500
        min_exit_usd = 1500.0 if cur_mcap >= 5_000_000.0 else (500.0 if cur_mcap >= 1_000_000.0 else 150.0)
        if sell_usd < min_exit_usd:
            continue

        if hasattr(fomo_radar, "commit_whale_exit"):
            fomo_radar.commit_whale_exit(token_address, handle, sell_usd)
        else:
            exited_set_fb = alert_meta.setdefault("exited_handles", set())
            exited_set_fb.add(handle.lower())
            exited_usd_fb = alert_meta.setdefault("exited_usd", {})
            exited_usd_fb[handle] = round(float(exited_usd_fb.get(handle) or 0.0) + sell_usd, 1)

        exited_set = alert_meta.setdefault("exited_handles", set())
        exited_set.add(handle.lower())
        total_buyers = max(len(fomo_radar.token_buyers.get(token_address.lower(), {})), len(alert_meta.get("buyers_wallets", {})))
        exited_cnt = len(exited_set)

        # Трекинг 10-минутного окна выходов для детекта MASS EXIT (без дубля сообщений!)
        now_ts = time.time()
        recent_exits = [
            x for x in (alert_meta.get("exit_events_ts") or [])
            if isinstance(x, list) and len(x) >= 3 and (now_ts - float(x[0])) <= 600.0
        ]
        recent_exits.append([now_ts, handle, round(sell_usd, 1)])
        alert_meta["exit_events_ts"] = recent_exits[-20:]
        recent_unique = {str(x[1]).lower() for x in recent_exits}
        recent_sum_usd = sum(float(x[2]) for x in recent_exits)
        last_mass_ts = float(alert_meta.get("mass_exit_alerted_at") or 0.0)
        is_mass_exit = len(recent_unique) >= 2 and (now_ts - last_mass_ts) >= 300.0

        if handle.lower().startswith("shadow "):
            prof_url = explorer_address_url("elysium", str(ev.get("wallet") or ""))
            actor_label = html.escape("Shadow " + handle[7:])
        else:
            prof_url = _fomo_profile_url(handle)
            actor_label = f"@{html.escape(handle)}"

        if is_mass_exit:
            alert_meta["mass_exit_alerted_at"] = now_ts
            text = (
                f"{_ui_emoji('alert')} <b>MASS EXIT · ${sym}</b>  "
                f"<code>{_ru_whales(len(recent_unique))} за 10м · -{format_usd(recent_sum_usd)}</code>\n"
                f"<blockquote>"
                f'<a href="{html.escape(prof_url, quote=True)}"><b>{actor_label}</b></a> <code>-{format_usd(sell_usd)}</code> · '
                f"<b>Вышли</b> <code>{exited_cnt}/{total_buyers}</code>\n"
                f'<b>MC</b> <code>{format_usd(cur_mcap)}</code>{mult_str} · <a href="{tx_esc}">Tx</a>'
                f"</blockquote>"
            )
            quiet_flag = False
        else:
            text = (
                f"{_ui_emoji('alert')} <b>EXIT · ${sym}</b>  "
                f'<a href="{html.escape(prof_url, quote=True)}"><b>{actor_label}</b></a> '
                f"<code>-{format_usd(sell_usd)}</code>\n"
                f"<blockquote>"
                f"<b>MC</b> <code>{format_usd(cur_mcap)}</code>{mult_str} · "
                f"<b>Вышли</b> <code>{exited_cnt}/{total_buyers}</code> · "
                f'<a href="{tx_esc}">Tx</a>'
                f"</blockquote>"
            )
            quiet_flag = True

        for t_chat, t_reply_id, t_thread_id in targets:
            await send_telegram_message(
                client,
                cfg,
                text,
                chat_id=t_chat,
                reply_to_message_id=t_reply_id,
                message_thread_id=t_thread_id,
                disable_notification=quiet_flag,
            )
        fomo_radar.save_state()
        if is_mass_exit:
            logger.info("🚨 Громкий MASS EXIT: %d китов вышли из $%s за 10м (-$%.0f)", len(recent_unique), sym_raw, recent_sum_usd)
        else:
            logger.info("🔔 Отправлен SMART EXIT алерт: @%s продал $%s на $%.0f", handle, sym_raw, sell_usd)


async def process_fomo_radar_lp_removals(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    stats: BotRuntimeStats,
) -> None:
    """5-секундный громкий радар реального вывода LP Uniswap v4 (ModifyLiquidity с liquidityDelta < 0)."""
    if stats.paused or not cfg.enable_fomo_radar or "elysium" not in cfg.chains:
        return

    lp_events = await fomo_radar.poll_new_lp_removals(client)
    for ev in lp_events:
        ca = str(ev["token_address"])
        tx_hash = str(ev.get("tx_hash") or "")
        alert_meta = ev["alert_meta"]
        targets = _reply_targets_for(fomo_radar, ca, alert_meta.get("targets") or [])
        if not targets:
            continue

        tdata = await request_json_safe(
            client, "GET", DEX_TOKENS_URL.format(address=ca), timeout=8.0, max_retries=1
        )
        pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
        bp = select_best_pair(pairs, "elysium", ca) if isinstance(pairs, list) and pairs else None
        price_usd = float((bp or {}).get("priceUsd") or 0.0)
        cur_liq = float(((bp or {}).get("liquidity") or {}).get("usd") or 0.0)
        cur_mc = float((bp or {}).get("marketCap") or (bp or {}).get("fdv") or 0.0)
        token_amt = float(ev.get("token_amount") or 0.0)
        removed_pct = float(ev.get("removed_pct") or 0.0)
        tok_usd = token_amt * price_usd

        # Отсекаем мелкие снятия частных LP (<$350 по токен-стороне и <1.5% сапплая при живой ликве)
        if tok_usd < 350.0 and removed_pct < 1.5 and cur_liq >= 3000.0:
            continue

        sym_raw = str(alert_meta.get("symbol") or ((bp or {}).get("baseToken") or {}).get("symbol") or "TOKEN")
        sym = html.escape(sym_raw)
        actor = str(ev.get("actor") or "")
        actor_url = html.escape(explorer_address_url("elysium", actor), quote=True)
        tx_esc = html.escape(explorer_tx_url("elysium", tx_hash), quote=True)
        entry_mcap = float(alert_meta.get("entry_mcap") or 0.0)
        delta_s, _ = _format_mc_delta(cur_mc, entry_mcap)
        mult_str = f" (<b>{delta_s}</b>)" if delta_s else ""

        amt_bits: list[str] = []
        if removed_pct >= 0.1:
            amt_bits.append(f"-{removed_pct:.1f}%")
        if tok_usd >= 10.0:
            amt_bits.append(f"-{format_usd(tok_usd)}")
        amt_tag = " · ".join(amt_bits) or "вывод LP"
        liq_part = f"<b>LIQ</b> <code>{format_usd(cur_liq)}</code> · " if cur_liq > 0 else ""
        mc_part = f"<b>MC</b> <code>{format_usd(cur_mc)}</code>{mult_str} · " if cur_mc > 0 else ""

        text = (
            f"{_ui_emoji('alert')} <b>LP REMOVED · ${sym}</b>  <code>{amt_tag}</code>\n"
            f"<blockquote>"
            f'<b>Кто</b> <a href="{actor_url}">{actor[:6]}..{actor[-4:]}</a>\n'
            f'{liq_part}{mc_part}<a href="{tx_esc}">Tx</a>'
            f"</blockquote>"
        )
        for t_chat, t_reply_id, t_thread_id in targets:
            await send_telegram_message(
                client,
                cfg,
                text,
                chat_id=t_chat,
                reply_to_message_id=t_reply_id,
                message_thread_id=t_thread_id,
                disable_notification=False,
            )
        fomo_radar.commit_lp_removal(ca, tx_hash)
        logger.info("🚨 Громкий LP REMOVED: $%s (%s, liq=$%.0f)", sym_raw, amt_tag, cur_liq)


async def _handle_edge_refresh_card(
    client: httpx.AsyncClient,
    cfg: Config,
    payload: dict[str, Any],
) -> None:
    """Фоново обновляет PNG-график и <blockquote> карточки после мгновенного Edge-клика ref:."""
    try:
        ca = str(payload.get("ca") or "").strip().lower()
        chat_id = str(payload.get("chat_id") or "")
        msg_id = int(payload.get("msg_id") or 0)
        if not ca or not chat_id or not msg_id:
            return
        tdata = await request_json_safe(client, "GET", DEX_TOKENS_URL.format(address=ca), timeout=8.0, max_retries=1)
        pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
        bp = select_best_pair(pairs, "elysium", ca) if isinstance(pairs, list) and pairs else None
        if not bp:
            return
        cur_mc = float(bp.get("marketCap") or bp.get("fdv") or 0.0)
        liq_usd = float((bp.get("liquidity") or {}).get("usd") or 0.0)
        vol_h1 = (bp.get("volume") or {}).get("h1")
        pc_m5 = (bp.get("priceChange") or {}).get("m5")
        pc_h1 = (bp.get("priceChange") or {}).get("h1")
        created_ms = bp.get("pairCreatedAt")
        age_min = max(0.0, (time.time() * 1000.0 - float(created_ms)) / 60_000.0) if created_ms else None
        buys, sells, buys_pct = extract_buys_sells(bp, age_min)
        rec = _FOMO_RADAR.tracked_alerts.get(ca) if _FOMO_RADAR is not None else None
        entry_mc = float((rec or {}).get("entry_mcap") or 0.0)
        sec_text = str((rec or {}).get("sec_text") or "")
        saved_pool = str((rec or {}).get("pool_address") or "")
        fresh_png = await _render_live_chart_for_pair(
            client, bp, age_min, entry_mcap=entry_mc, buys_pct=buys_pct, fallback_pool=saved_pool
        )
        async with _get_msg_lock(chat_id, msg_id):
            cached_h = _get_cached_alert_html(chat_id, msg_id)
            cached_mk = _get_cached_alert_markup(chat_id, msg_id)
            if not cached_h or "<blockquote>" not in cached_h:
                return
            fresh_bq = build_metrics_blockquote(
                cur_mc, liq_usd, vol_h1, pc_m5, pc_h1, age_min, entry_mc, sec_text, buys=buys, sells=sells, buys_pct=buys_pct
            )
            upd_h = _replace_metrics_blockquote(cached_h, fresh_bq)
            new_mc_btn = build_live_mc_button(ca, cur_mc, entry_mc)
            upd_mk = _patch_keyboard_action_row(cached_mk, ca, new_mc_btn=new_mc_btn, tab="overview") if cached_mk else None
            await edit_alert_smart(
                client,
                cfg,
                chat_id,
                msg_id,
                upd_h,
                upd_mk,
                photo_bytes=fresh_png,
                update_canonical=True,
                active_tab="overview",
            )
            if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
                _spawn_bg(
                    _CLOUD_BRIDGE.push_sync(
                        client,
                        cards=[
                            {
                                "card_key": f"{chat_id}:{msg_id}",
                                "ca": ca,
                                "chat_id": chat_id,
                                "msg_id": msg_id,
                                "is_photo": _is_cached_alert_photo(chat_id, msg_id),
                                "entry_mcap": entry_mc,
                                "overview_html": upd_h,
                                "markup": upd_mk or cached_mk,
                                "active_tab": "overview",
                            }
                        ],
                    )
                )
    except Exception as exc:
        logger.debug("Ошибка фонового обновления карточки с Edge: %s", _redact_secrets(exc))


async def process_fomo_radar_milestones(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    stats: BotRuntimeStats,
) -> None:
    """Раз в ~60 сек батч-чекает все алертованные монеты и шлёт реплай при пробитии 2x / 3x / 5x / 10x."""
    global _LAST_MILESTONE_CHECK_MONO
    if stats.paused or not cfg.enable_fomo_radar or "elysium" not in cfg.chains:
        return

    now = time.monotonic()
    if now - _LAST_MILESTONE_CHECK_MONO < 60.0:
        return
    _LAST_MILESTONE_CHECK_MONO = now

    candidates: list[tuple[str, dict[str, Any]]] = [
        (ca, rec)
        for ca, rec in fomo_radar.tracked_alerts.items()
        if not fomo_radar.is_token_muted(ca)
        and float(rec.get("entry_mcap") or 0.0) >= 10_000.0
        and bool(rec.get("targets"))
    ]
    if not candidates:
        return

    state_dirty = False
    for i in range(0, len(candidates), 5):
        chunk = candidates[i : i + 5]
        addrs_csv = ",".join(ca for ca, _ in chunk)
        tdata = await request_json_safe(
            client, "GET", DEX_TOKENS_URL.format(address=addrs_csv), timeout=10.0, max_retries=1
        )
        pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
        if not isinstance(pairs, list) or not pairs:
            continue

        for ca, rec in chunk:
            best_pair = select_best_pair(pairs, "elysium", ca)
            if not best_pair:
                continue
            if str((best_pair.get("baseToken") or {}).get("address") or "").lower() != ca:
                continue
            liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or 0.0)
            cur_mcap = float(best_pair.get("marketCap") or best_pair.get("fdv") or 0.0)
            entry_mcap = float(rec.get("entry_mcap") or 0.0)
            if liq_usd < 3000.0 or cur_mcap <= 0 or entry_mcap <= 0:
                continue

            # 1. Тихое авто-обновление живой кнопки MC + <blockquote> через 5м / 15м / 60м после сигнала
            age_since_alert_min = (time.time() - float(rec.get("alerted_at_ts") or time.time())) / 60.0
            auto_marks = rec.setdefault("auto_refreshed_marks", set())
            due_marks = [m for m in (5, 15, 60) if age_since_alert_min >= float(m) and m not in auto_marks]
            if due_marks:
                top_mark = max(due_marks)
                for m in (5, 15, 60):
                    if m <= top_mark:
                        auto_marks.add(m)
                state_dirty = True
                vol_h1 = (best_pair.get("volume") or {}).get("h1")
                pc_m5 = (best_pair.get("priceChange") or {}).get("m5")
                pc_h1 = (best_pair.get("priceChange") or {}).get("h1")
                created_ms = best_pair.get("pairCreatedAt")
                pair_age_min: float | None = (
                    max(0.0, (time.time() * 1000.0 - float(created_ms)) / 60_000.0)
                    if created_ms
                    else None
                )
                sec_text = str(rec.get("sec_text") or "")
                saved_pool = str(rec.get("pool_address") or "")
                buys, sells, buys_pct = extract_buys_sells(best_pair, pair_age_min)
                # Если открыта вкладка Обзор, рендерим свежий PNG один раз на токен (даже для текстовых карточек -> Bot API 7.11+ апгрейд!)
                any_overview = any(
                    _get_active_tab(tc, tm) == "overview"
                    for tc, tm, _ in rec["targets"]
                )
                fresh_png: bytes | None = None
                if any_overview:
                    sample_h = next(
                        (_get_cached_alert_html(tc, tm) or "" for tc, tm, _ in rec["targets"]),
                        "",
                    )
                    tier_lbl = _extract_tier_from_html(sample_h)
                    fresh_png = await _render_live_chart_for_pair(
                        client,
                        best_pair,
                        pair_age_min,
                        entry_mcap=entry_mcap,
                        tier=tier_lbl,
                        buys_pct=buys_pct,
                        fallback_pool=saved_pool,
                    )
                for t_chat, t_msg_id, _ in rec["targets"]:
                    async with _get_msg_lock(t_chat, t_msg_id):
                        msg_meta = _ALERT_META_CACHE.get((str(t_chat), int(t_msg_id))) or {}
                        t_entry_mc = float(msg_meta.get("entry_mcap") or entry_mcap)
                        new_mc_btn = build_live_mc_button(ca, cur_mcap, t_entry_mc)
                        fresh_bq = build_metrics_blockquote(
                            cur_mcap,
                            liq_usd,
                            vol_h1,
                            pc_m5,
                            pc_h1,
                            pair_age_min,
                            t_entry_mc,
                            sec_text,
                            buys=buys,
                            sells=sells,
                            buys_pct=buys_pct,
                        )
                        cached_h = _get_cached_alert_html(t_chat, t_msg_id)
                        cached_mk = _get_cached_alert_markup(t_chat, t_msg_id)
                        active_tab = _get_active_tab(t_chat, t_msg_id, cached_mk, cached_h)
                        if cached_h and "<blockquote>" in cached_h and cached_mk:
                            upd_h = _replace_metrics_blockquote(cached_h, fresh_bq)
                            upd_mk = _patch_keyboard_action_row(cached_mk, ca, new_mc_btn=new_mc_btn)
                            if active_tab == "overview":
                                await edit_alert_smart(
                                    client,
                                    cfg,
                                    t_chat,
                                    t_msg_id,
                                    upd_h,
                                    upd_mk,
                                    photo_bytes=fresh_png,
                                    update_canonical=True,
                                    active_tab="overview",
                                )
                            else:
                                # Вкладка Холдеры/Поток открыта: обновляем канонический Обзор в кэше и кнопку MC!
                                _cache_alert_html(t_chat, t_msg_id, upd_h, upd_mk, active_tab=active_tab)
                                if upd_mk:
                                    await edit_telegram_reply_markup(client, cfg, t_chat, t_msg_id, upd_mk)
                        elif cached_mk:
                            upd_mk = _patch_keyboard_action_row(cached_mk, ca, new_mc_btn=new_mc_btn)
                            if upd_mk:
                                await edit_telegram_reply_markup(client, cfg, t_chat, t_msg_id, upd_mk)

            # 2. Реплаи иксов 2x / 3x / 5x / 10x (тихие, 2 строчки Pro-терминал <= 38 симв.)
            mult = cur_mcap / entry_mcap
            sent_set = fomo_radar.x_milestones_sent.setdefault(ca, set())
            crossed = [m for m in (2, 3, 5, 10) if mult >= float(m) and m not in sent_set]
            if not crossed:
                continue

            top_m = max(crossed)
            for m in (2, 3, 5, 10):
                if m <= top_m:
                    sent_set.add(m)
            state_dirty = True

            sym_raw = str(rec.get("symbol") or (best_pair.get("baseToken") or {}).get("symbol") or "TOKEN")
            sym = html.escape(sym_raw)
            pc_h1 = (best_pair.get("priceChange") or {}).get("h1")
            ico = _ui_emoji("combo") if top_m >= 5 else _ui_emoji("gem")
            msg_text = (
                f"{ico} <b>${sym} · ×{mult:.1f}</b>\n"
                f"<blockquote>"
                f"<b>MC</b> <code>{format_usd(entry_mcap)} → {format_usd(cur_mcap)}</code>\n"
                f"<b>LIQ</b> <code>{format_usd(liq_usd)}</code> · <b>1h</b> <code>{format_pct(pc_h1)}</code>"
                f"</blockquote>"
            )
            for t_chat, t_reply_id, t_thread_id in _reply_targets_for(fomo_radar, ca, rec.get("targets")):
                await send_telegram_message(
                    client,
                    cfg,
                    msg_text,
                    chat_id=t_chat,
                    reply_to_message_id=t_reply_id,
                    message_thread_id=t_thread_id,
                    disable_notification=True,
                )
            if _ALPHA_HUNTER is not None and (mult >= 2.5 or cur_mcap >= 400_000.0):
                _spawn_bg(
                    _ALPHA_HUNTER.analyze_winner_token(
                        client, ca, sym_raw, cur_mcap, mult, _FOMO_DIR
                    )
                )
            logger.info("🚀 Икс-реплай отправлен: $%s %.1fx (%s -> %s)", sym_raw, mult, format_usd(entry_mcap), format_usd(cur_mcap))

    if state_dirty:
        fomo_radar.save_state()


async def process_alpha_hunter(
    client: httpx.AsyncClient,
    cfg: Config,
    stats: BotRuntimeStats,
) -> None:
    """Фоновый цикл AlphaHunter: учится на ракетах Elysium (Shadow Smart) и ловит новые деплои Winner-девов."""
    global _LAST_ALPHA_SCAN_MONO
    if stats.paused or _ALPHA_HUNTER is None or "elysium" not in cfg.chains:
        return

    # 1. Раз в 3 мин проверяем новые деплои от Winner-девов (Pro-Terminal карточка + PNG + трекинг)
    launches = await _ALPHA_HUNTER.poll_winner_dev_launches(client)
    for item in launches:
        new_ca = str(item["new_token_address"])
        new_ca_l = new_ca.lower()
        if is_ignored_token(new_ca) or (_FOMO_RADAR is not None and _FOMO_RADAR.is_token_muted(new_ca)):
            continue
        dev_addr = str(item["dev_addr"])
        prev_sym = html.escape(str(item["prev_symbol"]))
        prev_mc = float(item["prev_mcap"])
        tx_url = explorer_tx_url("elysium", str(item["tx_hash"]))
        dev_url = html.escape(explorer_address_url("elysium", dev_addr), quote=True)
        dex_url = f"https://dexscreener.com/elysium/{new_ca}"

        sym_raw = "NEW"
        tdata = await request_json_safe(
            client, "GET", DEX_TOKENS_URL.format(address=new_ca), timeout=8.0, max_retries=1
        )
        pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
        bp = select_best_pair(pairs, "elysium", new_ca) if isinstance(pairs, list) and pairs else None

        mcap: Any = None
        mcap_val = 0.0
        liq_usd = 0.0
        age_min: float | None = None
        buys, sells, buys_pct = 0, 0, None
        links: dict[str, str] = {}
        has_lp_risk = await check_elysium_v4_lp_trap(client, new_ca)

        if bp:
            sym_raw = str((bp.get("baseToken") or {}).get("symbol") or "NEW")
            if is_ignored_token(new_ca, sym_raw):
                continue
            dex_url = str(bp.get("url") or dex_url)
            mcap = bp.get("marketCap") or bp.get("fdv")
            mcap_val = float(mcap or 0.0)
            liq_usd = float((bp.get("liquidity") or {}).get("usd") or 0.0)
            vol_h1 = (bp.get("volume") or {}).get("h1")
            pc_m5 = (bp.get("priceChange") or {}).get("m5")
            pc_h1 = (bp.get("priceChange") or {}).get("h1")
            created_ms = bp.get("pairCreatedAt")
            age_min = (
                max(0.0, (time.time() * 1000.0 - float(created_ms)) / 60_000.0)
                if created_ms
                else None
            )
            links = extract_links({}, bp)
            buys, sells, buys_pct = extract_buys_sells(bp, age_min)
            metrics_bq = build_metrics_blockquote(
                mcap, liq_usd, vol_h1, pc_m5, pc_h1, age_min, buys=buys, sells=sells, buys_pct=buys_pct
            )
        else:
            metrics_bq = "<blockquote><b>Статус</b> <code>Новый деплой · пул ждёт</code></blockquote>"

        sig_tier, _ = compute_signal_score(
            combo_count=1,
            is_vip=True,
            buy_usd=1000.0,
            liq_usd=liq_usd,
            mcap_val=mcap_val,
            buys_pct=buys_pct,
            has_lp_risk=has_lp_risk,
            has_socials=bool(links),
        )
        sym_new = html.escape(sym_raw)
        short_dev = f"{dev_addr[:6]}..{dev_addr[-4:]}"
        prev_info = f"${prev_sym} ({format_usd(prev_mc)})" if prev_mc > 0 else f"${prev_sym}"
        lines = [
            f"{_ui_emoji('combo')} <b>WINNER DEV · ${sym_new}</b>",
            f'{_ui_emoji("user")} Дев <a href="{dev_url}"><b>{short_dev}</b></a> · <i>от {prev_info}</i>',
        ]
        if has_lp_risk:
            lines.append(f"{_ui_emoji('alert')} <b>РИСК вывода LP</b>")
        lines.append("\n" + metrics_bq)
        soc_s = format_socials_inline(links)
        if soc_s:
            lines.append(soc_s)
        lines.append(f"<code>{html.escape(new_ca)}</code>")

        markup = build_pro_keyboard(
            cfg=cfg,
            token_address=new_ca,
            dex_url=dex_url,
            tx_url=tx_url,
            cur_mcap=mcap,
            entry_mcap=mcap_val,
            topic_slot="vip",
            token_muted=bool(_FOMO_RADAR and _FOMO_RADAR.is_token_muted(new_ca)),
        )
        chart_png = (
            await _render_live_chart_for_pair(
                client, bp, age_min, entry_mcap=mcap_val, tier=sig_tier, buys_pct=buys_pct
            )
            if bp
            else None
        )
        w_targets = await broadcast_alert(
            client,
            cfg,
            "vip",
            "\n".join(lines),
            markup,
            photo_bytes=chart_png,
            meta={"entry_mcap": mcap_val, "ca": new_ca_l},
        )
        if w_targets:
            stats.alerts_sent += 1
            if _FOMO_RADAR is not None:
                _FOMO_RADAR.mark_token_activity(new_ca, is_mature=False)
                _FOMO_RADAR.register_alert_for_exit_tracking(
                    token_address=new_ca,
                    symbol=sym_raw,
                    entry_mcap=mcap_val,
                    targets=w_targets,
                    buyer_wallet="",
                    handle="",
                    pool_address=str((bp or {}).get("pairAddress") or ""),
                )
                _FOMO_RADAR.set_token_dev_meta(new_ca, dev_addr, 0)
            if _TRADER_STATS is not None and mcap_val > 0:
                _TRADER_STATS.mark_alerted("elysium", new_ca, sym_raw, mcap_val, alert_liq=liq_usd)
            if bp:
                _spawn_bg(
                    _bg_attach_dev_and_bundle(
                        client, cfg, w_targets, new_ca, bp, pairs or [], age_min, buys, sells, buys_pct, entry_mcap=mcap_val
                    )
                )
            logger.info("🔥 WINNER DEV LAUNCH: дев $%s (%s) задеплоил %s", item["prev_symbol"], short_dev, new_ca)

    # 2. Раз в 10 мин доразбираем свежие ракеты из trader_stats (до 2 токенов за проход), чтобы база Shadow росла сама
    now_mono = time.monotonic()
    if now_mono - _LAST_ALPHA_SCAN_MONO < 600.0 or _TRADER_STATS is None:
        return
    _LAST_ALPHA_SCAN_MONO = now_mono

    to_analyze: list[tuple[str, str, float, float]] = []
    for item in _TRADER_STATS.recent_closed:
        ca = str(item.get("token_address") or "").lower()
        sym_c = str(item.get("symbol") or "TOKEN")
        if str(item.get("chain_id") or "").lower() != "elysium" or not ca or ca in _ALPHA_HUNTER.analyzed_winners:
            continue
        if is_ignored_token(ca, sym_c):
            continue
        pm = float(item.get("peak_mult") or 0.0)
        pk = float(item.get("peak_mcap") or 0.0)
        if pm >= 2.5 or (pk >= 400_000.0 and pm >= 2.0):
            to_analyze.append((ca, sym_c, pk, pm))

    for tr in _TRADER_STATS.active_trades.values():
        ca = str(tr.get("token_address") or "").lower()
        sym_a = str(tr.get("symbol") or "TOKEN")
        if str(tr.get("chain_id") or "").lower() != "elysium" or not ca or ca in _ALPHA_HUNTER.analyzed_winners:
            continue
        if is_ignored_token(ca, sym_a):
            continue
        pk = float(tr.get("peak_mcap") or 0.0)
        es = list((tr.get("entries") or {}).values())
        em = min((float(e.get("entry_mcap") or 0.0) for e in es if float(e.get("entry_mcap") or 0.0) > 0), default=0.0)
        pm = (pk / em) if em > 0 else 0.0
        if pm >= 2.5 or (pk >= 400_000.0 and pm >= 2.0):
            to_analyze.append((ca, sym_a, pk, pm))

    for ca, sym, pk, pm in to_analyze[:2]:
        _spawn_bg(_ALPHA_HUNTER.analyze_winner_token(client, ca, sym, pk, pm, _FOMO_DIR))


async def handle_fomo_ws_event(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    stats: BotRuntimeStats,
    ev: dict[str, Any],
) -> None:
    """
    Обрабатывает живые 0-кредитные события Elysium (99901) из FOMO WS /ws/alerts:
    1) THESIS: умный роутинг (тихий реплай под существующий алерт ИЛИ карточка в VIP SMART для VIP/603).
    2) BUY от нового кита вне базы 603 ($1,000+): LIVE FEED или авто-повышение в COMBO + тихий автодобор EVM.
    """
    try:
        if stats.paused or not cfg.enable_fomo_radar or "elysium" not in cfg.chains:
            return
        event_id = str(ev.get("event_id") or "")
        if not fomo_radar.mark_ws_event_seen(event_id):
            return

        alert_type = str(ev.get("alert_type") or "")
        handle = str(ev.get("trader") or "").strip().lstrip("@")
        ca = str(ev.get("token_address") or "").strip().lower()
        sym_hint = str(ev.get("token") or "TOKEN").strip().lstrip("$")
        usd_val = float(ev.get("usd_value") or 0.0)
        thesis_text = str(ev.get("thesis_text") or "").strip()

        if not handle or not ca or is_ignored_token(ca, sym_hint) or fomo_radar.is_token_muted(ca):
            return

        h_low = handle.lower()
        known_trader = _FOMO_DIR.by_handle.get(h_low) if _FOMO_DIR is not None else None
        if _TRADER_STATS is not None:
            t_tier = _TRADER_STATS.get_tier(handle, VIP_FOMO_TRADERS, MUTED_SOLO_TRADERS)
            is_vip = t_tier == "vip"
            is_muted_solo = t_tier == "muted"
        else:
            is_vip = h_low in VIP_FOMO_TRADERS
            is_muted_solo = h_low in MUTED_SOLO_TRADERS
        if _GROUP_UI is not None and _GROUP_UI.is_trader_muted(handle):
            is_muted_solo = True

        # ── ВЕТКА 1: ЖИВОЙ FOMO THESIS ──────────────────────────────────────────
        if alert_type == "thesis":
            if not thesis_text:
                return
            rec = fomo_radar.tracked_alerts.get(ca)
            prof_url = html.escape(_fomo_profile_url(handle), quote=True)
            # Если по этой монете уже есть живой алерт в группе — прикрепляем тезис тихим реплаем!
            if rec is not None and rec.get("targets"):
                sym_lbl = html.escape(str(rec.get("symbol") or sym_hint))
                reply_txt = (
                    f"{_ui_emoji('news')} <b>THESIS · ${sym_lbl}</b>  "
                    f'<a href="{prof_url}"><b>@{html.escape(handle)}</b></a>\n'
                    f"<blockquote><i>«{html.escape(thesis_text)}»</i></blockquote>"
                )
                for t_chat, t_reply_id, t_thread_id in _reply_targets_for(fomo_radar, ca, rec.get("targets")):
                    await send_telegram_message(
                        client,
                        cfg,
                        reply_txt,
                        chat_id=t_chat,
                        reply_to_message_id=t_reply_id,
                        message_thread_id=t_thread_id,
                        disable_notification=True,
                    )
                fomo_radar.save_state()
                logger.info("💬 FOMO THESIS реплай: @%s -> $%s", handle, sym_hint)
                return

            # Новая монета: уважаем is_muted_solo! Пропускаем VIP / наших 603+ / крупный чек >= $1K
            if is_muted_solo:
                return
            followers_n = int((known_trader or {}).get("followers") or 0)
            qualifies_new = bool(is_vip or known_trader is not None or usd_val >= 1000.0)
            if not qualifies_new:
                return

            dedupe_key = (f"th:{h_low}", ca)
            if dedupe_key in fomo_radar._recent_alerts:
                return

            tdata = await request_json_safe(
                client, "GET", DEX_TOKENS_URL.format(address=ca), timeout=8.0, max_retries=1
            )
            pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
            if not isinstance(pairs, list) or not pairs:
                return
            best_pair = select_best_pair(pairs, "elysium", ca)
            if not best_pair:
                return
            sym_raw = str((best_pair.get("baseToken") or {}).get("symbol") or sym_hint)
            if is_ignored_token(ca, sym_raw):
                return
            liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or 0.0)
            if liq_usd < 3000.0:
                return

            symbol = html.escape(sym_raw)
            mcap = best_pair.get("marketCap") or best_pair.get("fdv")
            mcap_val = float(mcap or 0.0)
            vol_h1 = (best_pair.get("volume") or {}).get("h1")
            pc_m5 = (best_pair.get("priceChange") or {}).get("m5")
            pc_h1 = (best_pair.get("priceChange") or {}).get("h1")
            created_ms = best_pair.get("pairCreatedAt")
            age_min: float | None = (
                max(0.0, (time.time() * 1000.0 - float(created_ms)) / 60_000.0)
                if created_ms
                else None
            )
            has_lp_risk = await check_elysium_v4_lp_trap(client, ca)
            links = extract_links({}, best_pair)
            buys, sells, buys_pct = extract_buys_sells(best_pair, age_min)
            sig_tier, _ = compute_signal_score(
                combo_count=1,
                is_vip=is_vip,
                buy_usd=max(usd_val, 500.0),
                liq_usd=liq_usd,
                mcap_val=mcap_val,
                buys_pct=buys_pct,
                has_lp_risk=has_lp_risk,
                has_socials=bool(links),
            )
            vip_tag = f" {_ui_emoji('vip')}" if is_vip else ""
            size_part = f" · <b>{format_usd(usd_val)}</b>" if usd_val >= 50.0 else ""
            sub_part = f" <i>({format_compact_num(followers_n)} sub)</i>" if followers_n > 0 else ""
            head_lines = [
                f"{_ui_emoji('news')} <b>FOMO THESIS · ${symbol}</b>",
                f'{_ui_emoji("user")} <a href="{prof_url}"><b>@{html.escape(handle)}</b></a>{vip_tag}{size_part}{sub_part}',
                f"💬 <i>«{html.escape(thesis_text)}»</i>",
            ]
            if has_lp_risk:
                head_lines.append(f"{_ui_emoji('alert')} <b>РИСК вывода LP</b>")
            head_lines.append(
                "\n"
                + build_metrics_blockquote(
                    mcap, liq_usd, vol_h1, pc_m5, pc_h1, age_min, buys=buys, sells=sells, buys_pct=buys_pct
                )
            )
            soc_s = format_socials_inline(links)
            if soc_s:
                head_lines.append(soc_s)
            head_lines.append(f"<code>{html.escape(ca)}</code>")

            dex_url = str(best_pair.get("url") or f"https://dexscreener.com/elysium/{ca}")
            expl_url = explorer_address_url("elysium", ca)
            markup = build_pro_keyboard(
                cfg=cfg,
                token_address=ca,
                dex_url=dex_url,
                tx_url=expl_url,
                cur_mcap=mcap,
                entry_mcap=mcap_val,
                topic_slot="vip",
                handle=handle,
                tx_label="Expl",
            )
            chart_png = await _render_live_chart_for_pair(
                client, best_pair, age_min, entry_mcap=mcap_val, tier=sig_tier, buys_pct=buys_pct
            )
            targets = await broadcast_alert(
                client,
                cfg,
                "vip",
                "\n".join(head_lines),
                markup,
                photo_bytes=chart_png,
                meta={"entry_mcap": mcap_val, "ca": ca},
            )
            if targets:
                fomo_radar._recent_alerts[dedupe_key] = time.monotonic()
                stats.alerts_sent += 1
                buyers_map = fomo_radar.token_buyers.setdefault(ca, {})
                if not buyers_map or ca not in fomo_radar.token_first_buy_ts:
                    fomo_radar.token_first_buy_ts[ca] = time.time()
                buyers_map[handle] = max(buyers_map.get(handle, 0.0), max(usd_val, 0.0))
                fomo_radar.mark_token_activity(ca, is_mature=(age_min is not None and age_min >= 2880.0))
                if _TRADER_STATS is not None and mcap_val > 0:
                    _TRADER_STATS.mark_alerted("elysium", ca, sym_raw, mcap_val, alert_liq=liq_usd)
                w_known = str((known_trader or {}).get("evm") or "")
                fomo_radar.register_alert_for_exit_tracking(
                    token_address=ca,
                    symbol=sym_raw,
                    entry_mcap=mcap_val,
                    targets=targets,
                    buyer_wallet=w_known,
                    handle=handle,
                    pool_address=str(best_pair.get("pairAddress") or ""),
                )
                _spawn_bg(
                    _bg_attach_dev_and_bundle(
                        client, cfg, targets, ca, best_pair, pairs, age_min, buys, sells, buys_pct, entry_mcap=mcap_val
                    )
                )
                if known_trader is None and _FOMO_DIR is not None and cfg.fomo_api_key:
                    _spawn_bg(
                        _FOMO_DIR.fetch_token_fomo_holders(
                            client, ca, cfg.fomo_api_key, limit=10, is_auto=True, radar=fomo_radar
                        )
                    )
                logger.info("💬 FOMO THESIS карточка в VIP SMART: @%s -> $%s", handle, sym_raw)
            return

        # ── ВЕТКА 2: КРУПНАЯ ПОКУПКА НОВОГО КИТА ИЗ WS (ВНЕ НАШИХ 603) ──────────
        if alert_type == "buy":
            # Если трейдер уже есть в нашей базе 603+ с EVM-кошельком, его поймает наш более быстрый RPC-радар
            if known_trader is not None and known_trader.get("evm"):
                return
            if is_muted_solo or usd_val < 1000.0:
                return
            dedupe_key = (h_low, ca)
            if dedupe_key in fomo_radar._recent_alerts:
                return

            tdata = await request_json_safe(
                client, "GET", DEX_TOKENS_URL.format(address=ca), timeout=8.0, max_retries=1
            )
            pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
            if not isinstance(pairs, list) or not pairs:
                return
            best_pair = select_best_pair(pairs, "elysium", ca)
            if not best_pair:
                return
            sym_raw = str((best_pair.get("baseToken") or {}).get("symbol") or sym_hint)
            if is_ignored_token(ca, sym_raw):
                return
            liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or 0.0)
            if liq_usd < 5000.0:
                return

            symbol = html.escape(sym_raw)
            mcap = best_pair.get("marketCap") or best_pair.get("fdv")
            mcap_val = float(mcap or 0.0)
            vol_h1 = (best_pair.get("volume") or {}).get("h1")
            pc_m5 = (best_pair.get("priceChange") or {}).get("m5")
            pc_h1 = (best_pair.get("priceChange") or {}).get("h1")
            created_ms = best_pair.get("pairCreatedAt")
            age_min = (
                max(0.0, (time.time() * 1000.0 - float(created_ms)) / 60_000.0)
                if created_ms
                else None
            )

            # Учитываем нового WS-кита в общем окне COMBO!
            buyers_map = fomo_radar.token_buyers.setdefault(ca, {})
            if not buyers_map or ca not in fomo_radar.token_first_buy_ts:
                fomo_radar.token_first_buy_ts[ca] = time.time()
            buyers_map[handle] = buyers_map.get(handle, 0.0) + usd_val
            combo_count = len(buyers_map)
            sent_milestones = fomo_radar.alerted_milestones.setdefault(ca, set())
            combo_ms = (
                next((m for m in (10, 5, 2) if combo_count >= m), None)
                if (combo_count >= 2 and mcap_val >= 15_000.0 and sum(buyers_map.values()) >= 500.0)
                else None
            )
            promote_combo = bool(combo_ms is not None and combo_ms not in sent_milestones)

            # Анти-спам: если токен уже алертовался (tracked_alerts / solo milestone) или недавно получал WS-карточку,
            # не плодим дубли FOMO WS в LIVE FEED (кита в token_buyers уже учли + тихо добираем его EVM-кошелёк).
            if not promote_combo and (
                ca in fomo_radar.tracked_alerts
                or 1 in sent_milestones
                or not fomo_radar.can_alert_ws_buy(ca, 7200.0)
            ):
                fomo_radar._recent_alerts[dedupe_key] = time.monotonic()
                fomo_radar.mark_token_activity(ca, is_mature=(age_min is not None and age_min >= 2880.0))
                if _TRADER_STATS is not None and mcap_val > 0:
                    _TRADER_STATS.record_entry("elysium", ca, sym_raw, handle, mcap_val, usd_val, entry_liq=liq_usd)
                if _FOMO_DIR is not None and cfg.fomo_api_key:
                    _spawn_bg(
                        _FOMO_DIR.fetch_token_fomo_holders(
                            client, ca, cfg.fomo_api_key, limit=10, is_auto=True, radar=fomo_radar
                        )
                    )
                logger.debug(
                    "🔇 Пропуск дубля FOMO WS solo (@%s -> $%s, уже в трекинге или 2ч кулдаун)",
                    handle,
                    sym_raw,
                )
                return

            has_lp_risk = await check_elysium_v4_lp_trap(client, ca)
            links = extract_links({}, best_pair)
            buys, sells, buys_pct = extract_buys_sells(best_pair, age_min)
            elapsed_s = (
                max(0.0, time.time() - float(fomo_radar.token_first_buy_ts.get(ca) or time.time()))
                if promote_combo
                else 9999.0
            )
            sig_tier, _ = compute_signal_score(
                combo_count=combo_count if promote_combo else 1,
                elapsed_s=elapsed_s,
                buy_usd=usd_val,
                liq_usd=liq_usd,
                mcap_val=mcap_val,
                buys_pct=buys_pct,
                has_lp_risk=has_lp_risk,
                has_socials=bool(links),
            )
            prof_url = html.escape(_fomo_profile_url(handle), quote=True)
            if promote_combo:
                if elapsed_s < 60.0:
                    speed_lbl = "<1м"
                elif elapsed_s < 3600.0:
                    speed_lbl = f"{int(round(elapsed_s / 60.0))}м"
                else:
                    speed_lbl = f"{elapsed_s / 3600.0:.1f}ч"
                combo_title = "FAST COMBO" if elapsed_s <= 300.0 else "COMBO"
                head_lines = [
                    f"{_ui_emoji('combo')} <b>{combo_title} · ${symbol}</b>  <i>{_ru_whales(combo_count)} · {speed_lbl}</i>",
                    f'{_ui_emoji("user")} <a href="{prof_url}"><b>@{html.escape(handle)}</b></a> · <b>{format_usd(usd_val)}</b> <i>(FOMO WS)</i>',
                ]
                total_combo_u = sum(buyers_map.values())
                ranked_b = sorted(buyers_map.items(), key=lambda x: x[1], reverse=True)
                b_items = [
                    (
                        f"<b>{html.escape(h)}</b> {format_usd(u)}"
                        if h.lower().startswith("shadow ")
                        else f'<a href="{html.escape(_fomo_profile_url(h), quote=True)}">@{html.escape(h)}</a>{"⭐️" if _is_vip_handle(h) else ""} {format_usd(u)}'
                    )
                    for h, u in ranked_b[:8]
                ]
                if combo_count >= 4:
                    p_lines = [" · ".join(b_items[j : j + 2]) for j in range(0, len(b_items), 2)]
                    if len(ranked_b) > 8:
                        p_lines.append(f"<i>+ ещё {len(ranked_b) - 8}</i>")
                    head_lines.append(
                        f"<blockquote expandable><b>Внутри ({format_usd(total_combo_u)}):</b>\n"
                        + "\n".join(p_lines)
                        + "</blockquote>"
                    )
                else:
                    head_lines.append(
                        f"{_ui_emoji('gem')} <b>Внутри ({format_usd(total_combo_u)}):</b> " + " · ".join(b_items)
                    )
                topic_slot = "combo"
            else:
                head_lines = [
                    f"{_ui_emoji('whale')} <b>SMART BUY · ${symbol}</b>  <i>FOMO WS</i>",
                    f'{_ui_emoji("user")} <a href="{prof_url}"><b>@{html.escape(handle)}</b></a> · <b>{format_usd(usd_val)}</b> <i>(новый кит)</i>',
                ]
                topic_slot = "feed"
            if has_lp_risk:
                head_lines.append(f"{_ui_emoji('alert')} <b>РИСК вывода LP</b>")
            existing_sec = str((fomo_radar.tracked_alerts.get(ca) or {}).get("sec_text") or "")
            head_lines.append(
                ("\n" if not head_lines[-1].endswith("</blockquote>") else "")
                + build_metrics_blockquote(
                    mcap, liq_usd, vol_h1, pc_m5, pc_h1, age_min, sec_text=existing_sec, buys=buys, sells=sells, buys_pct=buys_pct
                )
            )
            soc_s = format_socials_inline(links)
            if soc_s:
                head_lines.append(soc_s)
            head_lines.append(f"<code>{html.escape(ca)}</code>")

            dex_url = str(best_pair.get("url") or f"https://dexscreener.com/elysium/{ca}")
            expl_url = explorer_address_url("elysium", ca)
            markup = build_pro_keyboard(
                cfg=cfg,
                token_address=ca,
                dex_url=dex_url,
                tx_url=expl_url,
                cur_mcap=mcap,
                entry_mcap=mcap_val,
                topic_slot=topic_slot,
                handle=handle,
                tx_label="Expl",
            )
            chart_png = await _render_live_chart_for_pair(
                client, best_pair, age_min, entry_mcap=mcap_val, tier=sig_tier, buys_pct=buys_pct
            )
            targets = await broadcast_alert(
                client,
                cfg,
                topic_slot,
                "\n".join(head_lines),
                markup,
                photo_bytes=chart_png,
                meta={"entry_mcap": mcap_val, "ca": ca},
            )
            if targets:
                fomo_radar._recent_alerts[dedupe_key] = time.monotonic()
                if promote_combo and combo_ms is not None:
                    sent_milestones.add(combo_ms)
                else:
                    sent_milestones.add(1)
                    fomo_radar.mark_ws_buy_alerted(ca)
                stats.alerts_sent += 1
                fomo_radar.mark_token_activity(ca, is_mature=(age_min is not None and age_min >= 2880.0))
                if _TRADER_STATS is not None and mcap_val > 0:
                    _TRADER_STATS.record_entry("elysium", ca, sym_raw, handle, mcap_val, usd_val, entry_liq=liq_usd)
                    _TRADER_STATS.mark_alerted("elysium", ca, sym_raw, mcap_val, alert_liq=liq_usd)
                fomo_radar.register_alert_for_exit_tracking(
                    token_address=ca,
                    symbol=sym_raw,
                    entry_mcap=mcap_val,
                    targets=targets,
                    buyer_wallet="",
                    handle=handle,
                    pool_address=str(best_pair.get("pairAddress") or ""),
                )
                _spawn_bg(
                    _bg_attach_dev_and_bundle(
                        client, cfg, targets, ca, best_pair, pairs, age_min, buys, sells, buys_pct, entry_mcap=mcap_val
                    )
                )
                # Тихо добираем верифицированный EVM-кошелёк нового кита в fomo_kols.json (под дневным лимитом!)
                if _FOMO_DIR is not None and cfg.fomo_api_key:
                    _spawn_bg(
                        _FOMO_DIR.fetch_token_fomo_holders(
                            client, ca, cfg.fomo_api_key, limit=10, is_auto=True, radar=fomo_radar
                        )
                    )
                logger.info("⚡ Новый кит FOMO WS: @%s -> $%s ($%.0f, topic=%s)", handle, sym_raw, usd_val, topic_slot)
    except Exception as exc:
        logger.debug("Ошибка обработки события FOMO WS: %s", _redact_secrets(exc))


async def poll_once(
    client: httpx.AsyncClient,
    cfg: Config,
    stats: BotRuntimeStats,
    fomo_radar: ElysiumFomoRadar | None = None,
) -> None:
    """Один цикл опроса: FOMO + Shadow Smart + Winner Dev Radar каждые ~5 сек (чистый поток без DexScreener шума)."""
    stats.cycles += 1
    if stats.paused:
        return

    if fomo_radar is not None:
        try:
            await process_fomo_radar_buys(client, cfg, fomo_radar, stats)
            await process_fomo_radar_exits(client, cfg, fomo_radar, stats)
            await process_fomo_radar_lp_removals(client, cfg, fomo_radar, stats)
            await process_fomo_radar_milestones(client, cfg, fomo_radar, stats)
            await process_alpha_hunter(client, cfg, stats)
            # Тихий Watchdog: 1 уведомление в личку ТОЛЬКО если Elysium RPC лежит 15+ мин подряд
            if (
                fomo_radar.rpc_consecutive_errors >= 10
                and (time.monotonic() - fomo_radar.last_rpc_ok_mono) >= 900.0
                and not fomo_radar.rpc_alert_sent
            ):
                fomo_radar.rpc_alert_sent = True
                await send_telegram_message(
                    client,
                    cfg,
                    f"{_ui_emoji('alert')} <b>Watchdog:</b> Elysium RPC не отвечает уже 15+ мин "
                    f"(ошибок подряд: {fomo_radar.rpc_consecutive_errors}). Бот продолжает переподключаться.",
                    chat_id=cfg.telegram_chat_id,
                    disable_notification=True,
                )
            # Авто-обновление базы топов FOMO раз в 48 часов (24h + 7d top 150, 500 кредитов / 2 дня)
            if _FOMO_DIR is not None and cfg.fomo_api_key:
                now_ts = time.time()
                if fomo_radar.last_fomo_refresh_ts <= 0.0:
                    fomo_radar.last_fomo_refresh_ts = now_ts
                    fomo_radar.save_state()
                elif (now_ts - fomo_radar.last_fomo_refresh_ts) >= 48 * 3600.0:
                    fomo_radar.last_fomo_refresh_ts = now_ts
                    fomo_radar.save_state()
                    _spawn_bg(
                        _FOMO_DIR.refresh_leaderboard_from_fomo_api(
                            client, cfg.fomo_api_key, min_pnl_usd=5000.0, radar=fomo_radar
                        )
                    )
        except Exception as exc:
            logger.warning("Ошибка в цикле FOMO-радара: %s", _redact_secrets(exc))

    if _TRADER_STATS is not None:
        try:
            await _TRADER_STATS.evaluate_active_trades(client)
            # Ежедневный дайджест в 09:00 МСК (06:00 UTC), PNG-инфографика + вкладки + тихий автозакреп в FOMO COMBO
            if _TRADER_STATS.should_send_daily_digest(target_utc_hour=6):
                alerted_set = (
                    {k for k, v in fomo_radar.alerted_milestones.items() if v}
                    if fomo_radar is not None
                    else None
                )
                digest_data = _TRADER_STATS.get_daily_digest_data(24.0, alerted_addrs=alerted_set)
                sent = await post_and_pin_digest(client, cfg, digest_data)
                if sent:
                    _TRADER_STATS.mark_digest_sent()
                    await _TRADER_STATS.sync_to_github(client)
                    logger.info("📰 Ежедневный PNG-дайджест FOMO (09:00 МСК) отправлен, закреплён и сохранён!")
        except Exception as exc:
            logger.debug("Ошибка авто-оценки статистики / дайджеста: %s", _redact_secrets(exc))

    # Синхронизация с Cloudflare Edge + D1 (муты каждые 15с, полный снимок/heartbeat каждые 45с)
    if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
        now_m = time.monotonic()
        if (now_m - _CLOUD_BRIDGE.last_state_pull_mono) >= 15.0:
            _spawn_bg(_CLOUD_BRIDGE.sync_edge_mutes_into_local(client, fomo_radar, _GROUP_UI))
        if (now_m - _CLOUD_BRIDGE.last_sync_mono) >= 45.0:
            _CLOUD_BRIDGE.last_sync_mono = now_m
            sync_payload = build_full_sync_payload(
                fomo_radar=fomo_radar,
                trader_stats=_TRADER_STATS,
                alpha_hunter=_ALPHA_HUNTER,
                fomo_dir=_FOMO_DIR,
                group_ui=_GROUP_UI,
                stats=stats,
                vip_set=VIP_FOMO_TRADERS,
                muted_set=MUTED_SOLO_TRADERS,
            )
            _spawn_bg(_CLOUD_BRIDGE.push_sync(client, **sync_payload))


async def telegram_commands_loop(
    client: httpx.AsyncClient,
    cfg: Config,
    stats: BotRuntimeStats,
    stop_event: asyncio.Event,
) -> None:
    """
    Позволяет управлять ботом и проверять его работу удалённо с телефона прямо в Telegram:
    /status, /digest, /top, /stats, /check, /bind, /setup_group, /setref, /setemoji, /dm, /addfomo, /fomo, /ai, /pause, /resume, /help
    """
    offset = 0
    base_tg = f"https://api.telegram.org/bot{cfg.telegram_bot_token}"

    # Регистрируем меню команд в Telegram, чтобы на телефоне была удобная кнопка «Меню»
    await request_json_safe(
        client,
        "POST",
        f"{base_tg}/setMyCommands",
        json_body={
            "commands": [
                {"command": "status", "description": "Статус бота, группа, рефка и база FOMO"},
                {"command": "digest", "description": "Собрать ежедневный дайджест итогов за 24ч"},
                {"command": "top", "description": "Топ-10 FOMO-трейдеров по реальному винрейту"},
                {"command": "stats", "description": "Статистика конкретного чела (/stats realred)"},
                {"command": "check", "description": "Ончейн launch-check любого контракта (/check 0x...)"},
                {"command": "setup_group", "description": "Подключить закрытую группу с 3 ветками (Topics)"},
                {"command": "bind", "description": "Привязать ветку группы (/bind combo|vip|feed)"},
                {"command": "setref", "description": "Задать реферальный код FOMO (/setref код)"},
                {"command": "setemoji", "description": "Настроить премиум-эмодзи бота (/setemoji)"},
                {"command": "dm", "description": "Дублировать алерты в личку (/dm on|off)"},
                {"command": "addfomo", "description": "Добавить чела с FOMO (/addfomo realred)"},
                {"command": "fomo", "description": "Радар FOMO-кошельков (/fomo on или /fomo off)"},
                {"command": "chains", "description": "Текущие сети радара (/chains elysium)"},
                {"command": "ai", "description": "Вкл/выкл AI-сводку (/ai on или /ai off)"},
                {"command": "pause", "description": "Поставить сканирование на паузу"},
                {"command": "resume", "description": "Возобновить сканирование"},
                {"command": "help", "description": "Список всех команд управления"},
            ]
        },
    )

    public_group_cmds = {"/check", "/top", "/stats", "/help"}

    while not stop_event.is_set():
        try:
            updates_batch: list[dict[str, Any]] = []
            if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
                # Edge Webhook режим (Cloudflare Worker принимает обновления 24/7 без 409 Conflict с getUpdates!)
                cmds = await _CLOUD_BRIDGE.poll_commands(client)
                ack_ids: list[int] = []
                for item in cmds:
                    cid = int(item.get("id") or 0)
                    kind = str(item.get("kind") or "")
                    payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
                    if cid:
                        ack_ids.append(cid)
                    if kind == "refresh_card":
                        _spawn_bg(_handle_edge_refresh_card(client, cfg, payload))
                    elif kind in ("message", "callback_query") and payload:
                        updates_batch.append(payload)
                if ack_ids:
                    await _CLOUD_BRIDGE.ack_commands(client, ack_ids)
                if not updates_batch:
                    await asyncio.sleep(2.5)
                    continue
            else:
                resp = await client.get(
                    f"{base_tg}/getUpdates",
                    params={
                        "offset": offset,
                        "timeout": 20,
                        "allowed_updates": '["message","callback_query"]',
                    },
                    timeout=28.0,
                )
                if resp.status_code != 200:
                    if resp.status_code == 409:
                        logger.warning("Telegram getUpdates 409 Conflict (идёт ротация воркера), пауза 5с")
                    await asyncio.sleep(5.0)
                    continue
                data = resp.json()
                updates_batch = data.get("result") or []

            for upd in updates_batch:
                if "update_id" in upd:
                    offset = max(offset, int(upd["update_id"]) + 1)
                if upd.get("callback_query"):
                    _spawn_bg(handle_callback_query(client, cfg, upd["callback_query"]))
                    continue
                msg = upd.get("message") or {}
                chat_id = str((msg.get("chat") or {}).get("id") or "")
                from_user_id = str((msg.get("from") or {}).get("id") or "")
                thread_id_raw = msg.get("message_thread_id")
                thread_id = int(thread_id_raw) if thread_id_raw else None
                text = str(msg.get("text") or "").strip()

                is_owner = (from_user_id == cfg.telegram_chat_id) or (chat_id == cfg.telegram_chat_id)
                is_private_group = bool(_GROUP_UI and _GROUP_UI.group_chat_id and chat_id == _GROUP_UI.group_chat_id)

                # В личке владельца достаточно кинуть голый контракт 0x... без команды /check!
                if not text.startswith("/"):
                    if is_owner and chat_id == cfg.telegram_chat_id:
                        ca_match = re.search(r"\b(0x[0-9a-fA-F]{40})\b", text)
                        if ca_match:
                            target_ca = ca_match.group(1)
                            msg_id = int(msg.get("message_id") or 0) or None
                            _spawn_bg(
                                run_and_reply_launch_check(
                                    client=client,
                                    cfg=cfg,
                                    chain_id="",
                                    token_address=target_ca,
                                    reply_to_message_id=msg_id,
                                    chat_id=chat_id,
                                    message_thread_id=thread_id,
                                    manual=True,
                                    deep=False,
                                )
                            )
                    continue

                parts = text.split(maxsplit=1)
                cmd = parts[0].split("@")[0].lower()
                arg = parts[1].strip() if len(parts) > 1 else ""

                # Владелец может вызывать любые команды (в личке или в группе).
                # Участники закрытой группы могут вызывать только /check, /top, /stats, /help.
                if not is_owner:
                    if not (is_private_group and cmd in public_group_cmds):
                        continue

                if cmd in ("/start", "/status"):
                    state_str = f"{_ui_emoji('mute')} НА ПАУЗЕ" if stats.paused else f"{_ui_emoji('ok')} РАБОТАЕТ 24/7"
                    ai_str = (
                        f"ВКЛ (<code>{html.escape(cfg.openai_model)}</code> → fallback <code>{html.escape(cfg.openai_fallback_model)}</code>)"
                        if cfg.enable_ai_audit
                        else "ВЫКЛ"
                    )
                    fomo_cnt = len(_FOMO_DIR.by_handle) if _FOMO_DIR else 0
                    fomo_evm_cnt = len(_FOMO_DIR.by_evm) if _FOMO_DIR else 0
                    fomo_state = f"ВКЛ {_ui_emoji('whale')}" if cfg.enable_fomo_radar else "ВЫКЛ"
                    ws_state = "ВКЛ (0-кредит)" if cfg.fomo_api_key else "ВЫКЛ"
                    shadow_cnt = len(_ALPHA_HUNTER.shadow_wallets) if _ALPHA_HUNTER else 0
                    devs_cnt = len(_ALPHA_HUNTER.winner_devs) if _ALPHA_HUNTER else 0
                    tracked_cnt = len(_FOMO_RADAR.tracked_alerts) if _FOMO_RADAR else 0
                    auto_fh_used = int(_FOMO_RADAR.fomo_holders_auto_calls) if _FOMO_RADAR else 0
                    grp_state = (
                        f"ПОДКЛЮЧЕНА ({len(_GROUP_UI.topics)} ветки) | DM: {'ВКЛ' if _GROUP_UI.send_to_dm else 'ВЫКЛ'}"
                        if (_GROUP_UI and _GROUP_UI.group_chat_id)
                        else "не подключена (добавь бота в группу и напиши /setup_group)"
                    )
                    ref_state = f"<code>?r={html.escape(_GROUP_UI.fomo_ref)}</code>" if (_GROUP_UI and _GROUP_UI.fomo_ref) else "не задан (/setref)"
                    emoji_cnt = len(_GROUP_UI.custom_emojis) if _GROUP_UI else 0
                    live_floor = int(max(cfg.min_fomo_buy_usd, 500.0))
                    reply = (
                        f"{_ui_emoji('fomo')} <b>HEX // ORACLE:</b> {state_str}\n"
                        f"{_ui_emoji('time')} <b>Аптайм:</b> {format_uptime(time.time() - stats.started_at)}\n"
                        f"{_ui_emoji('net')} <b>Сеть:</b> <code>{', '.join(sorted(cfg.chains))}</code>\n"
                        f"{_ui_emoji('gem')} <b>FOMO Радар:</b> {fomo_state} ({fomo_cnt} топов / {fomo_evm_cnt} EVM) · WS: {ws_state}\n"
                        f"{_ui_emoji('vip')} <b>AlphaHunter:</b> Shadow <code>{shadow_cnt}</code> · Winner Devs <code>{devs_cnt}</code>\n"
                        f"{_ui_emoji('shield')} <b>Группа:</b> {grp_state}\n"
                        f"{_ui_emoji('link')} <b>Рефка:</b> {ref_state} | {_ui_emoji('star')} <b>Эмодзи:</b> {emoji_cnt}\n"
                        f"{_ui_emoji('brain')} <b>AI-сводка:</b> {ai_str}\n"
                        f"{_ui_emoji('news')} <b>Последняя модель:</b> <code>{html.escape(stats.last_model_used)}</code>\n\n"
                        f"{_ui_emoji('check')} <b>Пороги потока (без потолка MCap):</b>\n"
                        f"• LIVE FEED: от <code>${live_floor}</code> | VIP / Conviction: от <code>$200</code>\n"
                        f"• COMBO: <code>2+</code> кита, сумма <code>≥$500</code>, MC <code>≥$15K</code>\n"
                        f"• Shadow Smart: от <code>$400</code> | FOMO WS: от <code>$1K</code>\n"
                        f"• Лимит FOMO holders (авто): <code>{auto_fh_used}/20</code> за сегодня\n\n"
                        f"{_ui_emoji('money')} <b>Сессия:</b> циклов <code>{stats.cycles}</code> · "
                        f"алертов <code>{stats.alerts_sent}</code> · на трекинге <code>{tracked_cnt}</code>"
                    )
                    await send_telegram_message(client, cfg, reply, chat_id=chat_id, message_thread_id=thread_id)

                elif cmd == "/setup_group":
                    if _GROUP_UI is None:
                        await send_telegram_message(client, cfg, "⚠️ Модуль группы не инициализирован.", chat_id=chat_id, message_thread_id=thread_id)
                    elif chat_id == cfg.telegram_chat_id:
                        await send_telegram_message(
                            client,
                            cfg,
                            "🔒 <b>Как подключить закрытую группу с ветками:</b>\n"
                            "1. Создай новую <b>Приватную группу</b> в Telegram.\n"
                            "2. В настройках группы включи <b>Темы (Topics)</b>.\n"
                            "3. Добавь этого бота как <b>Администратора</b> (с правом <b>Управление темами</b>).\n"
                            "4. Напиши прямо в той группе команду <code>/setup_group</code> — бот сам создаст 3 ветки и привяжет группу!",
                            chat_id=chat_id,
                        )
                    else:
                        ok_setup, res_text = await _GROUP_UI.setup_forum_topics(client, cfg.telegram_bot_token, chat_id)
                        if ok_setup:
                            await _GROUP_UI.sync_to_github(client)
                        await send_telegram_message(client, cfg, res_text, chat_id=chat_id, message_thread_id=thread_id)

                elif cmd == "/bind":
                    if _GROUP_UI is None:
                        continue
                    slot = arg.strip().lower()
                    valid_slots = ("combo", "vip", "feed")
                    if chat_id == cfg.telegram_chat_id or slot not in valid_slots or not thread_id:
                        await send_telegram_message(
                            client,
                            cfg,
                            "🔗 Зайди внутрь нужной ветки твоей группы и напиши одну из команд:\n"
                            "• <code>/bind combo</code> — привязать ветку для FOMO COMBO\n"
                            "• <code>/bind vip</code> — привязать ветку для VIP SMART\n"
                            "• <code>/bind feed</code> — привязать ветку для LIVE FEED",
                            chat_id=chat_id,
                            message_thread_id=thread_id,
                        )
                    else:
                        _GROUP_UI.group_chat_id = chat_id
                        _GROUP_UI.topics[slot] = thread_id
                        _GROUP_UI.save()
                        synced = await _GROUP_UI.sync_to_github(client)
                        sync_note = " (сохранено в облако ☁️)" if synced else ""
                        await send_telegram_message(
                            client,
                            cfg,
                            f"{_ui_emoji('ok')} Ветка <b>{slot}</b> привязана (thread <code>{thread_id}</code>){sync_note}!",
                            chat_id=chat_id,
                            message_thread_id=thread_id,
                        )

                elif cmd == "/setref":
                    if _GROUP_UI is None:
                        continue
                    if not arg:
                        cur = f"<code>{html.escape(_GROUP_UI.fomo_ref)}</code>" if _GROUP_UI.fomo_ref else "не задан"
                        await send_telegram_message(
                            client,
                            cfg,
                            f"🔗 Текущий реф-код FOMO: {cur}\n"
                            f"Задать: <code>/setref твой_код</code>\n"
                            f"Убрать: <code>/setref off</code>",
                            chat_id=chat_id,
                            message_thread_id=thread_id,
                        )
                    elif arg.lower() in ("off", "none", "clear", "удалить"):
                        _GROUP_UI.fomo_ref = ""
                        _GROUP_UI.save()
                        await _GROUP_UI.sync_to_github(client)
                        await send_telegram_message(client, cfg, "✅ Реферальный код FOMO очищен.", chat_id=chat_id, message_thread_id=thread_id)
                    else:
                        clean_ref = arg.split("?r=")[-1].strip().split()[0]
                        _GROUP_UI.fomo_ref = clean_ref
                        _GROUP_UI.save()
                        await _GROUP_UI.sync_to_github(client)
                        await send_telegram_message(
                            client,
                            cfg,
                            f"✅ Реф-код FOMO сохранён: <code>?r={html.escape(clean_ref)}</code>\n"
                            f"Теперь все ссылки и кнопки FOMO в алертах ведут по твоей рефке!",
                            chat_id=chat_id,
                            message_thread_id=thread_id,
                        )

                elif cmd == "/dm":
                    if _GROUP_UI is None:
                        continue
                    if arg.lower() in ("on", "1", "true", "вкл"):
                        _GROUP_UI.send_to_dm = True
                        _GROUP_UI.save()
                        await _GROUP_UI.sync_to_github(client)
                        await send_telegram_message(client, cfg, "✅ Дублирование алертов в твою личку <b>ВКЛЮЧЕНО</b>.", chat_id=chat_id, message_thread_id=thread_id)
                    elif arg.lower() in ("off", "0", "false", "выкл"):
                        if not _GROUP_UI.group_chat_id:
                            await send_telegram_message(
                                client,
                                cfg,
                                "⚠️ Сначала подключи закрытую группу через <code>/setup_group</code> или <code>/bind</code>, иначе алерты будет некуда слать.",
                                chat_id=chat_id,
                                message_thread_id=thread_id,
                            )
                        else:
                            _GROUP_UI.send_to_dm = False
                            _GROUP_UI.save()
                            await _GROUP_UI.sync_to_github(client)
                            await send_telegram_message(
                                client,
                                cfg,
                                "✅ Дублирование в личку <b>ВЫКЛЮЧЕНО</b> — алерты идут только в ветки закрытой группы.",
                                chat_id=chat_id,
                                message_thread_id=thread_id,
                            )
                    else:
                        st = "ВКЛЮЧЕНО" if _GROUP_UI.send_to_dm else "ВЫКЛЮЧЕНО"
                        await send_telegram_message(
                            client,
                            cfg,
                            f"📩 Дублирование алертов в личку: <b>{st}</b>\nПереключить: <code>/dm on</code> или <code>/dm off</code>",
                            chat_id=chat_id,
                            message_thread_id=thread_id,
                        )

                elif cmd == "/setemoji":
                    if _GROUP_UI is None:
                        continue
                    if not arg:
                        slot_lines = [
                            "✨ <b>Кастомные премиум-эмодзи бота (Bot API 9.4+):</b>",
                            "",
                        ]
                        for s_key in DEFAULT_EMOJI_FALLBACKS:
                            slot_lines.append(f"• <code>{s_key}</code> → {_GROUP_UI.emoji(s_key)}")
                        slot_lines.extend(
                            [
                                "",
                                "<b>Как поставить свой премиум-эмодзи:</b>",
                                "Отправь команду, название слота и сам премиум-эмодзи из твоего пака:",
                                "<code>/setemoji combo</code> + <i>твой премиум-эмодзи</i>",
                                "<code>/setemoji vip</code> + <i>твой премиум-эмодзи</i>",
                                "",
                                "Сбросить всё на стандартные: <code>/setemoji reset</code>",
                            ]
                        )
                        await send_telegram_message(client, cfg, "\n".join(slot_lines), chat_id=chat_id, message_thread_id=thread_id)
                    elif arg.lower() in ("reset", "clear", "сброс"):
                        if hasattr(_GROUP_UI, "reset_custom_emojis"):
                            _GROUP_UI.reset_custom_emojis()
                        else:
                            _GROUP_UI.custom_emojis = {}
                            _GROUP_UI.save()
                        await _GROUP_UI.sync_to_github(client)
                        await send_telegram_message(client, cfg, "✅ Все премиум-эмодзи сброшены на стандартные.", chat_id=chat_id, message_thread_id=thread_id)
                    else:
                        slot = arg.split()[0].strip().lower()
                        if slot not in DEFAULT_EMOJI_FALLBACKS:
                            await send_telegram_message(
                                client,
                                cfg,
                                f"⚠️ Неизвестный слот <code>{html.escape(slot)}</code>.\n"
                                f"Доступные слоты: <code>{', '.join(DEFAULT_EMOJI_FALLBACKS.keys())}</code>",
                                chat_id=chat_id,
                                message_thread_id=thread_id,
                            )
                        else:
                            extracted = _extract_custom_emoji(text, msg.get("entities") or [])
                            if not extracted:
                                await send_telegram_message(
                                    client,
                                    cfg,
                                    f"⚠️ В сообщении не найден <b>Telegram Premium эмодзи</b>.\n"
                                    f"Выбери именно кастомный/анимированный эмодзи из премиум-пака и отправь:\n"
                                    f"<code>/setemoji {slot}</code> [премиум-эмодзи]",
                                    chat_id=chat_id,
                                    message_thread_id=thread_id,
                                )
                            else:
                                cid, fb = extracted
                                _GROUP_UI.set_custom_emoji(slot, cid, fb)
                                await _GROUP_UI.sync_to_github(client)
                                await send_telegram_message(
                                    client,
                                    cfg,
                                    f"✅ Премиум-эмодзи для слота <code>{slot}</code> сохранён!\n"
                                    f"Превью в боте: {_GROUP_UI.emoji(slot)} <b>Вот так будет выглядеть в алертах</b>",
                                    chat_id=chat_id,
                                    message_thread_id=thread_id,
                                )

                elif cmd == "/digest":
                    if _TRADER_STATS is None:
                        await send_telegram_message(client, cfg, "⚠️ Движок статистики не инициализирован.", chat_id=chat_id, message_thread_id=thread_id)
                    else:
                        await _TRADER_STATS.evaluate_active_trades(client, force=True)
                        alerted_set = (
                            {k for k, v in _FOMO_RADAR.alerted_milestones.items() if v}
                            if _FOMO_RADAR is not None
                            else None
                        )
                        digest_data = _TRADER_STATS.get_daily_digest_data(24.0, alerted_addrs=alerted_set)
                        if arg.lower() in ("post", "group", "send"):
                            sent = await post_and_pin_digest(client, cfg, digest_data)
                            if sent:
                                _TRADER_STATS.mark_digest_sent()
                                await _TRADER_STATS.sync_to_github(client)
                            else:
                                await send_telegram_message(
                                    client,
                                    cfg,
                                    "⚠️ Не удалось отправить дайджест в группу.",
                                    chat_id=chat_id,
                                    message_thread_id=thread_id,
                                )
                        else:
                            date_str = datetime.now(timezone.utc).strftime("%d.%m.%Y")
                            snap = dict(digest_data)
                            snap["date_str"] = date_str
                            png_b: bytes | None = None
                            try:
                                png_b = render_digest_card_png(
                                    date_str=date_str,
                                    digest=snap,
                                    fomo_flow_24h=float(snap.get("fomo_flow_24h") or 0.0),
                                    active_whales_24h=int(snap.get("active_whales_24h") or 0),
                                    shadow_count=len(_ALPHA_HUNTER.shadow_wallets) if _ALPHA_HUNTER else 0,
                                    devs_count=len(_ALPHA_HUNTER.winner_devs) if _ALPHA_HUNTER else 0,
                                )
                            except Exception as exc:
                                logger.warning("Ошибка рендера PNG в /digest: %s", exc)
                            cap = format_digest_tab_caption("coins", snap, _ALPHA_HUNTER)
                            mk = build_digest_keyboard("coins")
                            mid: int | None = None
                            used_ph = False
                            if png_b:
                                mid = await send_telegram_photo(
                                    client,
                                    cfg,
                                    png_b,
                                    cap,
                                    reply_markup=mk,
                                    chat_id=chat_id,
                                    message_thread_id=thread_id,
                                )
                                used_ph = bool(mid)
                            if not mid:
                                mid = await send_telegram_message(
                                    client, cfg, cap, reply_markup=mk, chat_id=chat_id, message_thread_id=thread_id
                                )
                            if mid:
                                _cache_alert_html(chat_id, mid, cap, mk, is_photo=used_ph, rendered_text=cap)
                                if _FOMO_RADAR is not None and hasattr(_FOMO_RADAR, "set_digest_snapshot"):
                                    # Сохраняем снимок только для превью-сообщения, не затирая утренний закреп!
                                    prev_last = dict(_FOMO_RADAR.last_digest_snapshot) if _FOMO_RADAR.last_digest_snapshot else {}
                                    _FOMO_RADAR.set_digest_snapshot(mid, snap)
                                    if prev_last:
                                        _FOMO_RADAR.last_digest_snapshot = prev_last
                                        _FOMO_RADAR.save_state()

                elif cmd == "/top":
                    if _TRADER_STATS is None:
                        await send_telegram_message(client, cfg, "⚠️ Движок статистики не инициализирован.", chat_id=chat_id, message_thread_id=thread_id)
                    else:
                        top_snipers, auto_muted = _TRADER_STATS.get_leaderboard(min_calls=5)
                        out_lines = [
                            f"{_ui_emoji('vip')} <b>Топ FOMO-трейдеров по реальному винрейту (2x+):</b>",
                            f"<i>В базе: {len(_TRADER_STATS.traders)} трейдеров | На 6ч-трекинге сейчас: {len(_TRADER_STATS.active_trades)} монет</i>",
                            "",
                        ]
                        if top_snipers:
                            for i, t in enumerate(top_snipers, 1):
                                vip_m = f" {_ui_emoji('star')}" if t["wr2"] >= 0.30 else ""
                                out_lines.append(
                                    f'{i}. <a href="{html.escape(_fomo_profile_url(t["handle"]), quote=True)}"><b>@{html.escape(t["handle"])}</b></a>{vip_m} — '
                                    f'<b>WR {t["wr2"]*100:.0f}%</b> ({t["w2"]}/{t["n"]}) • 3x: {t["w3"]} • avg {t["avg_mult"]:.1f}x • чек {format_usd(t["avg_usd"])}'
                                )
                        else:
                            out_lines.append("<i>Пока недостаточно закрытых сделок (нужно ≥5 на трейдера).</i>")
                        if auto_muted:
                            out_lines.extend(["", f"{_ui_emoji('mute')} <b>Авто-мут (много шума / низкий WR):</b>"])
                            for t in auto_muted:
                                out_lines.append(
                                    f'• @{html.escape(t["handle"])} — WR {t["wr2"]*100:.0f}% ({t["w2"]}/{t["n"]}) • чек {format_usd(t["avg_usd"])}'
                                )
                        await send_telegram_message(client, cfg, "\n".join(out_lines), chat_id=chat_id, message_thread_id=thread_id)

                elif cmd == "/stats":
                    if not arg or _TRADER_STATS is None:
                        await send_telegram_message(
                            client,
                            cfg,
                            "📊 Укажи ник трейдера: <code>/stats realred</code>",
                            chat_id=chat_id,
                            message_thread_id=thread_id,
                        )
                    else:
                        rec = _TRADER_STATS.get_stats(arg)
                        if not rec:
                            await send_telegram_message(
                                client,
                                cfg,
                                f"По трейдеру <code>@{html.escape(arg.lstrip('@'))}</code> пока нет завершённых сделок в статистике.",
                                chat_id=chat_id,
                                message_thread_id=thread_id,
                            )
                        else:
                            n = int(rec.get("total_calls") or 0)
                            w2 = int(rec.get("wins_2x") or 0)
                            w3 = int(rec.get("wins_3x") or 0)
                            rugs = int(rec.get("rugs") or 0)
                            wr2_pct = (w2 / n * 100.0) if n > 0 else 0.0
                            wr3_pct = (w3 / n * 100.0) if n > 0 else 0.0
                            avg_m = float(rec.get("sum_peak_mult") or 0.0) / n if n > 0 else 0.0
                            avg_u = float(rec.get("sum_buy_usd") or 0.0) / n if n > 0 else 0.0
                            tier = _TRADER_STATS.get_tier(rec["handle"], VIP_FOMO_TRADERS, MUTED_SOLO_TRADERS)
                            manual_muted = bool(_GROUP_UI and _GROUP_UI.is_trader_muted(rec["handle"]))
                            if manual_muted:
                                tier_label = f"{_ui_emoji('mute')} РУЧНОЙ МУТ (только КОМБО)"
                            else:
                                tier_label = {
                                    "vip": f"{_ui_emoji('vip')} VIP SMART MONEY",
                                    "muted": f"{_ui_emoji('mute')} АВТО-МУТ (только КОМБО)",
                                    "normal": f"{_ui_emoji('whale')} ОБЫЧНЫЙ",
                                }.get(tier, tier)
                            await send_telegram_message(
                                client,
                                cfg,
                                f'{_ui_emoji("news")} <b>Статистика <a href="{html.escape(_fomo_profile_url(rec["handle"]), quote=True)}">@{html.escape(rec["handle"])}</a></b>\n'
                                f"• Статус в боте: <b>{tier_label}</b>\n"
                                f"• Сделок учтено: <b>{n}</b>\n"
                                f"• Винрейт 2x+: <b>{wr2_pct:.0f}%</b> ({w2}/{n})\n"
                                f"• Дали 3x+: <b>{w3}</b> ({wr3_pct:.0f}%)\n"
                                f"• Средний пик: <b>{avg_m:.1f}x</b> | Средний чек: <b>{format_usd(avg_u)}</b>\n"
                                f"• Рагов (Liq &lt;$1.5K / -65%): <b>{rugs}</b>",
                                chat_id=chat_id,
                                message_thread_id=thread_id,
                            )

                elif cmd == "/addfomo":
                    if not arg or _FOMO_DIR is None:
                        await send_telegram_message(
                            client,
                            cfg,
                            "🟣 Кинь ник или ссылку на профиль FOMO:\n"
                            "<code>/addfomo realred</code>\n"
                            "или\n"
                            "<code>/addfomo https://fomo.family/profile/wrld_sol</code>",
                            chat_id=chat_id,
                            message_thread_id=thread_id,
                        )
                    else:
                        msg_id = int(msg.get("message_id") or 0) or None
                        await send_telegram_message(
                            client,
                            cfg,
                            f"🔍 Ищу кошельки FOMO для <code>{html.escape(arg)}</code>...",
                            chat_id=chat_id,
                            reply_to_message_id=msg_id,
                            message_thread_id=thread_id,
                        )
                        _, res_text = await _FOMO_DIR.resolve_and_add_handle(
                            client, arg, cfg.fomo_api_key, radar=_FOMO_RADAR
                        )
                        await send_telegram_message(
                            client,
                            cfg,
                            res_text,
                            chat_id=chat_id,
                            reply_to_message_id=msg_id,
                            message_thread_id=thread_id,
                        )

                elif cmd == "/fomo":
                    if arg.lower() in ("on", "1", "true", "вкл"):
                        cfg.enable_fomo_radar = True
                        await send_telegram_message(client, cfg, "🐋 Живой FOMO-радар покупок <b>ВКЛЮЧЁН</b>.", chat_id=chat_id, message_thread_id=thread_id)
                    elif arg.lower() in ("off", "0", "false", "выкл"):
                        cfg.enable_fomo_radar = False
                        await send_telegram_message(client, cfg, "⏸ Живой FOMO-радар покупок <b>ВЫКЛЮЧЕН</b> (подсветка в /check остаётся).", chat_id=chat_id, message_thread_id=thread_id)
                    else:
                        fomo_cnt = len(_FOMO_DIR.by_handle) if _FOMO_DIR else 0
                        st = "ВКЛЮЧЁН 🟢" if cfg.enable_fomo_radar else "ВЫКЛЮЧЕН ⏸"
                        await send_telegram_message(
                            client,
                            cfg,
                            f"🟣 <b>FOMO Smart-Money Радар:</b> {st}\n"
                            f"• Под прицелом: <b>{fomo_cnt}</b> топ-трейдеров (вкл. @wrld_sol, @realred, @unipcs)\n"
                            f"• Добавить нового: <code>/addfomo ник_или_ссылка</code>\n"
                            f"• Переключить: <code>/fomo on</code> или <code>/fomo off</code>",
                            chat_id=chat_id,
                            message_thread_id=thread_id,
                        )

                elif cmd == "/check":
                    if not arg:
                        await send_telegram_message(
                            client,
                            cfg,
                            f"{_ui_emoji('check')} Кинь контракт токена (в личке можно даже без /check):\n"
                            "<code>/check 0x0b2b4f680f75a9893a0b0796fe43073b5a1ea377</code>\n"
                            "или глубокий скан старта:\n"
                            "<code>/check 0x... deep</code>",
                            chat_id=chat_id,
                            message_thread_id=thread_id,
                        )
                    else:
                        cparts = arg.split()
                        target_ca = cparts[0].strip()
                        rest = [x.strip().lower() for x in cparts[1:]]
                        is_deep = "deep" in rest
                        chain_candidates = [x for x in rest if x != "deep"]
                        target_chain = chain_candidates[0] if chain_candidates else ""
                        if not target_chain and not target_ca.startswith("0x"):
                            target_chain = "solana"
                        msg_id = int(msg.get("message_id") or 0) or None
                        wait_hint = "глубокий скан (~30–90с)" if is_deep else "~4 сек"
                        await send_telegram_message(
                            client,
                            cfg,
                            f"{_ui_emoji('time')} Проверяю <code>{html.escape(target_ca)}</code> ({wait_hint})...",
                            chat_id=chat_id,
                            reply_to_message_id=msg_id,
                            message_thread_id=thread_id,
                        )
                        _spawn_bg(
                            run_and_reply_launch_check(
                                client=client,
                                cfg=cfg,
                                chain_id=target_chain,
                                token_address=target_ca,
                                reply_to_message_id=msg_id,
                                chat_id=chat_id,
                                message_thread_id=thread_id,
                                manual=True,
                                deep=is_deep,
                            )
                        )

                elif cmd == "/chains":
                    if arg:
                        new_chains = {c.strip().lower() for c in arg.replace(" ", ",").split(",") if c.strip()}
                        if new_chains:
                            cfg.chains = new_chains
                            await send_telegram_message(
                                client,
                                cfg,
                                f"✅ Активные сети обновлены: <code>{', '.join(sorted(cfg.chains))}</code>",
                                chat_id=chat_id,
                                message_thread_id=thread_id,
                            )
                    else:
                        await send_telegram_message(
                            client,
                            cfg,
                            f"🌐 Сейчас отслеживается: <code>{', '.join(sorted(cfg.chains))}</code>\n"
                            f"Переключить: <code>/chains elysium</code>",
                            chat_id=chat_id,
                            message_thread_id=thread_id,
                        )

                elif cmd == "/ai":
                    if arg.lower() in ("on", "1", "true", "вкл"):
                        cfg.enable_ai_audit = True
                        await send_telegram_message(client, cfg, "🤖 AI-аудит <b>ВКЛЮЧЁН</b>.", chat_id=chat_id, message_thread_id=thread_id)
                    elif arg.lower() in ("off", "0", "false", "выкл"):
                        cfg.enable_ai_audit = False
                        await send_telegram_message(client, cfg, "🤖 AI-аудит <b>ВЫКЛЮЧЕН</b>.", chat_id=chat_id, message_thread_id=thread_id)
                    else:
                        cfg.enable_ai_audit = not cfg.enable_ai_audit
                        st = "ВКЛЮЧЁН" if cfg.enable_ai_audit else "ВЫКЛЮЧЕН"
                        await send_telegram_message(client, cfg, f"🤖 AI-аудит переключён: <b>{st}</b>.", chat_id=chat_id, message_thread_id=thread_id)

                elif cmd == "/pause":
                    stats.paused = True
                    await send_telegram_message(client, cfg, "⏸ Сканирование поставлено на паузу. Для запуска жми /resume", chat_id=chat_id, message_thread_id=thread_id)

                elif cmd == "/resume":
                    stats.paused = False
                    await send_telegram_message(client, cfg, "▶️ Сканирование снова активно!", chat_id=chat_id, message_thread_id=thread_id)

                elif cmd == "/help":
                    if is_owner:
                        help_text = (
                            "📱 <b>Управление HEX // ORACLE (Админ):</b>\n\n"
                            "/status — статус радара, WS, AlphaHunter и квот\n"
                            "/digest [post] — превью или публикация PNG-дайджеста за 24ч\n"
                            "/top — топ-10 FOMO-трейдеров по реальному винрейту\n"
                            "/stats &lt;ник&gt; — подробная статистика трейдера\n"
                            "/check &lt;CA&gt; [deep] — ончейн-снимок + FOMO-холдеры\n"
                            "/setup_group — подключить закрытую группу с 3 ветками (Topics)\n"
                            "/bind combo|vip|feed — привязать существующую ветку группы\n"
                            "/setref &lt;код&gt; — привязать свою рефку FOMO ко всем ссылкам\n"
                            "/setemoji — настроить кастомные премиум-эмодзи бота\n"
                            "/dm on|off — дублировать алерты в личку или слать только в группу\n"
                            "/addfomo &lt;ник/URL&gt; — добавить трейдера с FOMO под прицел\n"
                            "/fomo on|off — вкл/выкл живой FOMO-радар\n"
                            "/ai — переключить AI-сводку\n"
                            "/pause / /resume — пауза / запуск"
                        )
                    else:
                        help_text = (
                            "🕵️‍♂️ <b>Доступные команды в группе:</b>\n\n"
                            "/check &lt;CA&gt; — пробить любой токен через ончейн <b>launch-check</b>\n"
                            "/top — топ-10 FOMO-трейдеров по реальному винрейту (2x+)\n"
                            "/stats &lt;ник&gt; — статистика конкретного FOMO-трейдера"
                        )
                    await send_telegram_message(client, cfg, help_text, chat_id=chat_id, message_thread_id=thread_id)

        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.debug("Ошибка в цикле Telegram getUpdates: %s", _redact_secrets(exc))
            await asyncio.sleep(5.0)


async def start_health_server(port: int, stats: BotRuntimeStats) -> asyncio.AbstractServer | None:
    """Лёгкий встроенный HTTP health-check сервер для бесплатных облаков (Koyeb / Render + UptimeRobot)."""
    if port <= 0:
        return None

    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await asyncio.wait_for(reader.read(1024), timeout=2.0)
            body = json.dumps(
                {
                    "ok": True,
                    "uptime_sec": int(time.time() - stats.started_at),
                    "cycles": stats.cycles,
                    "alerts_sent": stats.alerts_sent,
                }
            ).encode("utf-8")
            response = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                + body
            )
            writer.write(response)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle_client, "0.0.0.0", port)
    logger.info("Health-check сервер запущен на порту %d", port)
    return server


async def main() -> None:
    global _FOMO_DIR, _FOMO_RADAR, _ALPHA_HUNTER, _TRADER_STATS, _GROUP_UI, _CLOUD_BRIDGE
    try:
        cfg = Config.from_env()
        cfg.validate()
    except Exception as exc:
        logger.critical("Ошибка конфигурации: %s", exc)
        sys.exit(1)

    stats = BotRuntimeStats()
    _FOMO_DIR = FomoDirectory(cfg.fomo_kols_file)
    _TRADER_STATS = TraderStatsEngine(cfg.trader_stats_file)
    _GROUP_UI = GroupUIConfig(cfg.group_config_file)
    _ALPHA_HUNTER = AlphaHunter(cfg.alpha_wallets_file)
    _CLOUD_BRIDGE = CloudBridge(cfg.cloud_bridge_url, cfg.cloud_bridge_secret) if (cfg.cloud_bridge_url and cfg.cloud_bridge_secret) else None
    fomo_radar = ElysiumFomoRadar(
        _FOMO_DIR,
        min_buy_usd=cfg.min_fomo_buy_usd,
        state_path=cfg.fomo_state_file,
    )
    _FOMO_RADAR = fomo_radar

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    logger.info(
        "Старт HEX // ORACLE | Сеть: %s | Интервал: %d сек | AI: %s (primary=%s, fallback=%s) | FOMO: %d EVM | Shadow: %d | Devs: %d",
        ", ".join(sorted(cfg.chains)),
        cfg.poll_interval_seconds,
        "ВКЛ" if cfg.enable_ai_audit else "ВЫКЛ",
        cfg.openai_model,
        cfg.openai_fallback_model,
        len(_FOMO_DIR.by_evm),
        len(_ALPHA_HUNTER.shadow_wallets),
        len(_ALPHA_HUNTER.winner_devs),
    )

    health_server = await start_health_server(cfg.health_port, stats)

    limits = httpx.Limits(max_keepalive_connections=15, max_connections=30)
    async with httpx.AsyncClient(
        limits=limits,
        headers={"Accept": "application/json", "User-Agent": "DexScreenerElysiumBot/2.0"},
    ) as client:
        if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
            logger.info("☁️ Cloudflare Edge + D1 Bridge активен (%s) — Webhook-очередь включена", _CLOUD_BRIDGE.base_url)
            await _CLOUD_BRIDGE.sync_edge_mutes_into_local(client, fomo_radar, _GROUP_UI)
            _spawn_bg(
                _CLOUD_BRIDGE.push_sync(
                    client,
                    **build_full_sync_payload(
                        fomo_radar=fomo_radar,
                        trader_stats=_TRADER_STATS,
                        alpha_hunter=_ALPHA_HUNTER,
                        fomo_dir=_FOMO_DIR,
                        group_ui=_GROUP_UI,
                        stats=stats,
                        vip_set=VIP_FOMO_TRADERS,
                        muted_set=MUTED_SOLO_TRADERS,
                    ),
                )
            )
        tg_task = asyncio.create_task(
            telegram_commands_loop(client, cfg, stats, stop_event)
        )
        ws_task = asyncio.create_task(
            run_fomo_ws_loop(
                cfg.fomo_api_key,
                stop_event,
                lambda ev: handle_fomo_ws_event(client, cfg, fomo_radar, stats, ev),
            )
        )

        try:
            while not stop_event.is_set():
                # Поддержка плановой ротации для бесплатного 24/7 воркера GitHub Actions
                if cfg.max_runtime_minutes > 0:
                    elapsed_min = (time.time() - stats.started_at) / 60.0
                    if elapsed_min >= cfg.max_runtime_minutes:
                        logger.info(
                            "Достигнут плановый лимит сессии (%.1f мин). Сохраняем базу для бесшовного перезапуска...",
                            elapsed_min,
                        )
                        break

                cycle_start = time.monotonic()
                try:
                    await poll_once(client, cfg, stats, fomo_radar)
                except Exception as exc:
                    logger.exception("Непредвиденная ошибка в цикле опроса: %s", _redact_secrets(exc))

                elapsed = time.monotonic() - cycle_start
                sleep_for = max(1.0, cfg.poll_interval_seconds - elapsed)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=sleep_for)
                except asyncio.TimeoutError:
                    pass
        finally:
            stop_event.set()
            try:
                fomo_radar.save_state()
                if _ALPHA_HUNTER is not None:
                    _ALPHA_HUNTER.save()
            except Exception:
                pass
            tg_task.cancel()
            ws_task.cancel()
            pending_bg = list(_BACKGROUND_TASKS)
            for t in pending_bg:
                t.cancel()
            await asyncio.gather(tg_task, ws_task, *pending_bg, return_exceptions=True)
            if health_server:
                health_server.close()
                await health_server.wait_closed()

    logger.info("Скринер корректно остановлен.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass

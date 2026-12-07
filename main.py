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
from config import Config
from elysium_explorer import detect_elysium_bundles, fetch_elysium_deep_snapshot
from fomo_tracker import (
    ElysiumFomoRadar,
    FomoDirectory,
    IGNORED_ELYSIUM_TOKENS,
    MUTED_SOLO_TRADERS,
    VIP_FOMO_TRADERS,
    check_elysium_v4_lp_trap,
    explorer_address_url,
    explorer_tx_url,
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
_AUTO_LAUNCH_CHECK_SENT: set[str] = set()
_AUTO_AI_SUMMARY_SENT: set[str] = set()
_LAST_DEX_PROFILES_MONO: float = 0.0
_LAST_MILESTONE_CHECK_MONO: float = 0.0
_LAST_ALPHA_SCAN_MONO: float = 0.0
_ALERT_HTML_CACHE: dict[tuple[str, int], str] = {}
_ALERT_MARKUP_CACHE: dict[tuple[str, int], dict[str, Any]] = {}
_ALERT_IS_PHOTO_CACHE: dict[tuple[str, int], bool] = {}
_SNAP_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_FOMO_DIR: FomoDirectory | None = None
_FOMO_RADAR: ElysiumFomoRadar | None = None
_ALPHA_HUNTER: AlphaHunter | None = None
_TRADER_STATS: TraderStatsEngine | None = None
_GROUP_UI: GroupUIConfig | None = None

# Адаптивные tgmacicons IDs для нативных кнопок Telegram Bot API 9.4
BTN_ICON_REFRESH = "5258420634785947640"
BTN_ICON_CHART = "5258391025281408576"
BTN_ICON_HOLDERS = "5258513401784573443"
BTN_ICON_FLOW = "5258152182150077732"
BTN_ICON_BACK = "5258236805890710909"
BTN_ICON_MUTE = "5258267368877989660"
BTN_ICON_OK = "5260726538302660868"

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


def _cache_alert_html(
    chat_id: str,
    message_id: int,
    html_text: str,
    reply_markup: dict[str, Any] | None = None,
    is_photo: bool | None = None,
) -> None:
    key = (str(chat_id), int(message_id))
    _ALERT_HTML_CACHE[key] = html_text
    if len(_ALERT_HTML_CACHE) > 400:
        for old_key in list(_ALERT_HTML_CACHE.keys())[:100]:
            _ALERT_HTML_CACHE.pop(old_key, None)
    if isinstance(reply_markup, dict):
        _ALERT_MARKUP_CACHE[key] = reply_markup
        if len(_ALERT_MARKUP_CACHE) > 400:
            for old_key in list(_ALERT_MARKUP_CACHE.keys())[:100]:
                _ALERT_MARKUP_CACHE.pop(old_key, None)
    if is_photo is not None:
        _ALERT_IS_PHOTO_CACHE[key] = bool(is_photo)
        if len(_ALERT_IS_PHOTO_CACHE) > 400:
            for old_key in list(_ALERT_IS_PHOTO_CACHE.keys())[:100]:
                _ALERT_IS_PHOTO_CACHE.pop(old_key, None)
    if _FOMO_RADAR is not None:
        _FOMO_RADAR.cache_alert_html(
            str(chat_id), int(message_id), html_text, reply_markup, is_photo=is_photo
        )


def _get_cached_alert_html(chat_id: str, message_id: int) -> str | None:
    cached = _ALERT_HTML_CACHE.get((str(chat_id), int(message_id)))
    if cached:
        return cached
    if _FOMO_RADAR is not None:
        return _FOMO_RADAR.get_cached_alert_html(str(chat_id), int(message_id))
    return None


def _get_cached_alert_markup(chat_id: str, message_id: int) -> dict[str, Any] | None:
    cached = _ALERT_MARKUP_CACHE.get((str(chat_id), int(message_id)))
    if cached:
        return cached
    if _FOMO_RADAR is not None:
        return _FOMO_RADAR.get_cached_alert_markup(str(chat_id), int(message_id))
    return None


def _is_cached_alert_photo(chat_id: str, message_id: int) -> bool:
    key = (str(chat_id), int(message_id))
    if key in _ALERT_IS_PHOTO_CACHE:
        return _ALERT_IS_PHOTO_CACHE[key]
    if _FOMO_RADAR is not None:
        return _FOMO_RADAR.is_cached_alert_photo(str(chat_id), int(message_id))
    return False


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

DEX_PROFILES_URL = "https://api.dexscreener.com/token-profiles/latest/v1"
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
        self.tokens_evaluated: int = 0
        self.alerts_sent: int = 0
        self.paused: bool = False
        self.last_model_used: str = "-"


class SeenTokensStore:
    """Хранилище уже отправленных/отсеянных токенов (с сохранением на диск)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._sent: set[str] = self._load()

    def _load(self) -> set[str]:
        if not self.path.exists():
            return set()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                return {str(item).lower() for item in raw}
        except Exception as exc:
            logger.warning("Не удалось прочитать %s: %s. Начинаем с пустого списка.", self.path, exc)
        return set()

    def is_sent(self, chain_id: str, token_address: str) -> bool:
        key = f"{chain_id.lower()}:{token_address.lower()}"
        return key in self._sent or token_address.lower() in self._sent

    def mark_sent(self, chain_id: str, token_address: str) -> None:
        key = f"{chain_id.lower()}:{token_address.lower()}"
        self._sent.add(key)
        self._save()

    def _save(self) -> None:
        try:
            tmp_path = self.path.with_suffix(".tmp")
            tmp_path.write_text(
                json.dumps(sorted(self._sent), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp_path.replace(self.path)
        except Exception as exc:
            logger.error("Ошибка сохранения %s: %s", self.path, exc)


def format_usd(value: float | None) -> str:
    if value is None:
        return "N/A"
    if value >= 1_000_000:
        return f"${value / 1_000_000:.2f}M"
    if value >= 1_000:
        return f"${value / 1_000:.1f}K"
    return f"${value:.0f}"


def format_pct(value: float | None) -> str:
    if value is None:
        return "0.0%"
    sign = "+" if value > 0 else ""
    return f"{sign}{value:.1f}%"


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


def format_age(age_minutes: float) -> str:
    """Форматирует возраст пары читаемо: до 2ч в минутах, до 48ч в часах, старше — в днях."""
    m = max(0.0, float(age_minutes))
    if m < 120.0:
        return f"{m:.0f}м"
    hours = m / 60.0
    if hours < 48.0:
        return f"{hours:.1f}ч"
    days = hours / 24.0
    return f"{days:.1f}д" if days < 10.0 else f"{days:.0f}д"


def _ru_whales(n: int) -> str:
    """Корректное склонение: 2 кита, 5 китов, 10 китов."""
    if 11 <= (n % 100) <= 14:
        return f"{n} китов"
    last = n % 10
    if last == 1:
        return f"{n} кит"
    if last in (2, 3, 4):
        return f"{n} кита"
    return f"{n} китов"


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
) -> Any | None:
    """Выполняет HTTP-запрос с обработкой таймаутов, 5xx и 429 Rate Limit."""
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
                    url,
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
                    url,
                    attempt,
                    max_retries + 1,
                )
                await asyncio.sleep(2 * attempt)
                continue

            resp.raise_for_status()
            return resp.json()

        except httpx.TimeoutException:
            logger.warning("Таймаут запроса к %s (попытка %d/%d)", url, attempt, max_retries + 1)
        except httpx.HTTPStatusError as exc:
            body_preview = exc.response.text[:200] if exc.response else ""
            logger.error("HTTP ошибка %s для %s: %s", exc.response.status_code, url, body_preview)
            return None
        except httpx.RequestError as exc:
            logger.warning("Сетевая ошибка при запросе к %s: %s", url, exc)
        except ValueError as exc:
            logger.error("Некорректный JSON от %s: %s", url, exc)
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
    if v >= 1_000_000:
        return f"{v / 1_000_000:.1f}M"
    if v >= 1_000:
        return f"{v / 1_000:.1f}K"
    return f"{int(v)}"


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

                tg_line = (
                    f'{_ui_emoji("fomo")} <b>X:</b> <a href="{html.escape(twitter_url, quote=True)}">@{html.escape(str(screen_name))}</a> '
                    f"({followers} sub · {tweets_cnt} постов{ca_badge})"
                )
                ai_info = (
                    f"Профиль X @{screen_name}: {followers} подписчиков, {tweets_cnt} постов. "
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
        flags.append("тонкая ликвидность относительно капы (<8% Liq/MCap — высокий проскальзывание/риск дампа)")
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


def evaluate_pair(
    pair: dict[str, Any],
    cfg: Config,
) -> tuple[bool, str, float]:
    """Проверяет пару по фильтрам из конфига. Возвращает (passed, reason, age_minutes)."""
    created_at_ms = pair.get("pairCreatedAt")
    if not created_at_ms:
        return False, "отсутствует pairCreatedAt", 0.0

    now_ms = time.time() * 1000.0
    age_minutes = max(0.0, (now_ms - float(created_at_ms)) / 60_000.0)
    if age_minutes > cfg.max_age_minutes:
        return (
            False,
            f"возраст {age_minutes:.1f}м > MAX_AGE_MINUTES ({cfg.max_age_minutes:.0f}м)",
            age_minutes,
        )

    liq_usd = float((pair.get("liquidity") or {}).get("usd") or 0.0)
    if liq_usd < cfg.min_liquidity_usd:
        return (
            False,
            f"ликвидность ${liq_usd:,.0f} < ${cfg.min_liquidity_usd:,.0f}",
            age_minutes,
        )

    mcap_raw = pair.get("marketCap")
    if mcap_raw is None:
        mcap_raw = pair.get("fdv")
    if mcap_raw is None:
        return False, "отсутствует marketCap/fdv", age_minutes

    mcap = float(mcap_raw)
    if mcap < cfg.min_mcap_usd or mcap > cfg.max_mcap_usd:
        return (
            False,
            f"капа ${mcap:,.0f} вне диапазона [${cfg.min_mcap_usd:,.0f} .. ${cfg.max_mcap_usd:,.0f}]",
            age_minutes,
        )

    price_change = pair.get("priceChange") or {}
    h1_change = float(price_change.get("h1") or 0.0)
    if h1_change <= cfg.min_price_change_h1:
        return (
            False,
            f"слив цены h1 ({h1_change:.1f}% <= {cfg.min_price_change_h1:.1f}%)",
            age_minutes,
        )

    return True, "OK", age_minutes


def build_telegram_payload(
    cfg: Config,
    chain_id: str,
    token_address: str,
    pair: dict[str, Any],
    links: dict[str, str],
    age_minutes: float,
    ai_audit_text: str | None,
    twitter_tg_line: str | None = None,
    fomo_buyers: dict[str, float] | None = None,
    has_v4_lp_trap: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Формирует HTML-сообщение и Inline-клавиатуру для Telegram."""
    base = pair.get("baseToken") or {}
    symbol = html.escape(str(base.get("symbol") or "UNKNOWN"))
    name = html.escape(str(base.get("name") or "Unknown Token"))
    safe_addr = html.escape(token_address)
    safe_chain = html.escape(chain_id.upper())

    mcap = pair.get("marketCap") or pair.get("fdv")
    liq_usd = (pair.get("liquidity") or {}).get("usd")
    vol_h1 = (pair.get("volume") or {}).get("h1")
    pc_m5 = (pair.get("priceChange") or {}).get("m5")
    pc_h1 = (pair.get("priceChange") or {}).get("h1")

    txns_m5 = (pair.get("txns") or {}).get("m5") or {}
    txns_h1 = (pair.get("txns") or {}).get("h1") or {}
    buys_h1, sells_h1 = txns_h1.get("buys", 0), txns_h1.get("sells", 0)
    buys_m5, sells_m5 = txns_m5.get("buys", 0), txns_m5.get("sells", 0)

    lines = [
        f"{_ui_emoji('combo')} <b>NEW PAIR · ${symbol}</b> · <code>{safe_chain}</code>",
    ]
    if has_v4_lp_trap:
        lines.append(
            f"{_ui_emoji('alert')} <b>РИСК LP (v4-хук):</b> прямой доступ контракта к пулу Uniswap v4."
        )

    lines.append(
        f"<blockquote>{_ui_emoji('money')} <b>MC</b> {format_usd(mcap)}  ·  <b>Liq</b> {format_usd(liq_usd)}  ·  <b>Vol 1h</b> {format_usd(vol_h1)}\n"
        f"{_ui_emoji('news')} <b>5m/1h</b> {format_pct(pc_m5)} / {format_pct(pc_h1)}  ·  <b>Tx 1h</b> {buys_h1}B/{sells_h1}S  ·  {_ui_emoji('time')} <b>{format_age(age_minutes)}</b></blockquote>"
    )

    if fomo_buyers:
        fb_str = ", ".join(
            f'<a href="{html.escape(_fomo_profile_url(h), quote=True)}">@{html.escape(h)}</a> ({format_usd(u)})'
            for h, u in list(fomo_buyers.items())[:5]
        )
        lines.append(f"{_ui_emoji('gem')} <b>FOMO внутри:</b> {fb_str}")

    if twitter_tg_line:
        lines.append(twitter_tg_line)

    lines.append(f"{_ui_emoji('ca')} <code>{safe_addr}</code>")

    if ai_audit_text and ai_audit_text.strip().upper() != "SKIP" and not ai_audit_text.startswith("⚠️"):
        clean_ai = ai_audit_text.replace("**", "").strip()
        lines.extend(["", f"{_ui_emoji('brain')} <i>{html.escape(clean_ai)}</i>"])

    dex_url = str(pair.get("url") or f"https://dexscreener.com/{chain_id}/{token_address}")
    gmgn_url = cfg.gmgn_url_template.format(chain=chain_id, address=token_address)
    fomo_token_url = _fomo_token_url(chain_id, token_address)
    expl_url = explorer_address_url(chain_id, token_address)

    row1 = [
        {"text": "GMGN", "url": gmgn_url},
        {"text": "FOMO", "url": fomo_token_url},
        {"text": "DexScreener", "url": dex_url},
        {"text": "Explorer", "url": expl_url},
    ]
    row2: list[dict[str, str]] = []
    if links.get("twitter"):
        row2.append({"text": "X", "url": links["twitter"]})
    if links.get("website"):
        row2.append({"text": "Site", "url": links["website"]})
    if links.get("telegram"):
        row2.append({"text": "TG", "url": links["telegram"]})
    cb_addr = token_address.lower() if token_address.startswith("0x") else token_address
    if len(cb_addr) <= 55:
        row2.append({"text": "↻ MC", "callback_data": f"ref:{cb_addr}"})
        row2.append({"text": "Мут", "callback_data": f"mute:{cb_addr}"})

    inline_keyboard = [row1]
    if row2:
        inline_keyboard.append(row2)

    return "\n".join(lines), {"inline_keyboard": inline_keyboard}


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
            f"{_ui_emoji('alert')} <b>РИСК LP (v4-хук):</b> прямой доступ контракта к пулу Uniswap v4."
        )

    # Компактный терминальный блок метрик и безопасности в <blockquote>
    bq_lines: list[str] = []
    if best_pair:
        mcap = best_pair.get("marketCap") or best_pair.get("fdv")
        liq = (best_pair.get("liquidity") or {}).get("usd")
        vol24 = (best_pair.get("volume") or {}).get("h24")
        pc24 = (best_pair.get("priceChange") or {}).get("h24")
        bq_lines.append(
            f"{_ui_emoji('money')} <b>MC</b> {format_usd(mcap)}  ·  <b>Liq</b> {format_usd(liq)}  ·  <b>24h</b> {format_usd(vol24)} ({format_pct(pc24)})"
        )

    ver_ico = _ui_emoji("ok") if snap.get("is_verified") else _ui_emoji("alert")
    trap_ico = _ui_emoji("alert") if snap.get("has_v4_lp_trap") else _ui_emoji("ok")
    sec_parts = [f"{_ui_emoji('shield')} Код: {ver_ico}", f"v4-хук: {trap_ico}"]
    if snap.get("is_proxy"):
        sec_parts.append(f"{_ui_emoji('alert')} Proxy")
    if snap.get("owner_renounced") is True:
        sec_parts.append("Renounced")
    if float(snap.get("pool_pct") or 0.0) > 0:
        sec_parts.append(f"Пулы <b>{float(snap['pool_pct']):.1f}%</b>")
    if float(snap.get("burn_pct") or 0.0) > 0:
        sec_parts.append(f"Burn <b>{float(snap['burn_pct']):.1f}%</b>")
    top10_p = float(snap.get("people_top10_pct") or 0.0)
    if top10_p > 0:
        sec_parts.append(f"Топ-10 <b>{top10_p:.1f}%</b>")
    bq_lines.append("  ·  ".join(sec_parts))

    lines.append("\n<blockquote>" + "\n".join(bq_lines) + "</blockquote>")

    # Дев + спонсор
    creator = str(snap.get("creator") or "")
    if creator:
        short_dev = f"{creator[:6]}..{creator[-4:]}"
        dev_url = explorer_address_url("elysium", creator)
        dev_pct = float(snap.get("creator_pct") or 0.0)
        txs = int(snap.get("creator_txs") or 0)
        deploys = int(snap.get("creator_deploys") or 0)
        dev_meta = [f"<b>{dev_pct:.1f}%</b>"]
        if txs:
            dev_meta.append(f"{txs}+ tx" if txs >= 50 else f"{txs} tx")
        if deploys > 1:
            dev_meta.append(f"{deploys} деплоев")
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
            norm_chain = str(pairs[0].get("chainId") or "").lower()
        best_pair = select_best_pair(pairs, norm_chain, token_address) or pairs[0]
        for p in pairs:
            if str(p.get("chainId") or "").lower() == norm_chain and p.get("pairAddress"):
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

    # При ручном /check или вставке CA в ветке Чекер добавляем 1 чистый ряд кнопок
    check_markup: dict[str, Any] | None = None
    if manual and norm_chain:
        dex_u = str((best_pair or {}).get("url") or f"https://dexscreener.com/{norm_chain}/{token_address}")
        check_markup = {
            "inline_keyboard": [[
                {"text": "GMGN", "url": cfg.gmgn_url_template.format(chain=norm_chain, address=token_address)},
                {"text": "FOMO", "url": _fomo_token_url(norm_chain, token_address)},
                {"text": "DexScreener", "url": dex_u},
                {"text": "Explorer", "url": explorer_address_url(norm_chain, token_address)},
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
    payload: dict[str, Any] = {
        "chat_id": chat_id or cfg.telegram_chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if disable_notification:
        payload["disable_notification"] = True
    if reply_markup:
        payload["reply_markup"] = reply_markup
    if reply_to_message_id:
        payload["reply_to_message_id"] = reply_to_message_id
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
    """Компактная строка безопасности для вклейки в <blockquote> (без слова SEC/v4 и лишнего шума)."""
    if not snap or not snap.get("ok"):
        return ""
    parts: list[str] = []
    if snap.get("has_v4_lp_trap"):
        parts.append("⚠️ РИСК LP")
    creator_pct = float(snap.get("creator_pct") or 0.0)
    if creator_pct >= 5.0:
        parts.append(f"⚠️ Дев {creator_pct:.0f}%")
    elif snap.get("creator"):
        parts.append(f"Дев {creator_pct:.0f}%")
    bundle = snap.get("bundle") if isinstance(snap.get("bundle"), dict) else None
    b_pct = float((bundle or {}).get("pct") or 0.0)
    if b_pct >= 12.0:
        parts.append(f"⚠️ Бандл {b_pct:.0f}%")
    else:
        top10 = float(snap.get("people_top10_pct") or 0.0)
        if top10 >= 50.0:
            parts.append(f"⚠️ Топ-10 {top10:.0f}%")
        elif top10 > 0:
            parts.append(f"Топ-10 {top10:.0f}%")
    if not snap.get("is_verified"):
        parts.append("не вериф.")
    if snap.get("is_proxy"):
        parts.append("Proxy")
    return " · ".join(parts)


def format_inline_onchain_line(snap: dict[str, Any] | None) -> str | None:
    """Обратная совместимость: возвращает 1 строчку безопасности."""
    sec = format_sec_compact(snap)
    if not sec:
        return None
    ico = _ui_emoji("alert") if "⚠️" in sec else _ui_emoji("shield")
    return f"{ico} {sec}"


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
    mc_f = float(cur_mcap or 0.0)
    if entry_mcap > 0 and mc_f > 0:
        ratio = mc_f / entry_mcap
        if ratio >= 1.05:
            delta_s = f"×{ratio:.1f}" if ratio >= 1.2 else f"+{int(round((ratio - 1.0) * 100))}%"
            btn["text"] = f"{mc_s} · {delta_s}"
            btn["icon_custom_emoji_id"] = BTN_ICON_CHART
            btn["style"] = "success"
        elif ratio <= 0.95:
            pct = int(round((ratio - 1.0) * 100))
            btn["text"] = f"{mc_s} · {pct}%"
            btn["icon_custom_emoji_id"] = BTN_ICON_CHART
            btn["style"] = "danger"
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
    holders_open: bool = False,
    token_muted: bool = False,
    trader_muted: bool = False,
) -> dict[str, Any]:
    """Идеальная 2-рядная терминальная клавиатура без прыгающего 3-го ряда."""
    ca = token_address.lower() if token_address.startswith("0x") else token_address
    gmgn_url = cfg.gmgn_url_template.format(chain="elysium", address=token_address)
    fomo_url = _fomo_token_url("elysium", token_address)

    row1: list[dict[str, Any]] = [
        {"text": "GMGN", "url": gmgn_url},
        {"text": "FOMO", "url": fomo_url},
        {"text": "Dex", "url": dex_url},
        {"text": "Tx", "url": tx_url},
    ]
    row2: list[dict[str, Any]] = [
        build_live_mc_button(ca, cur_mcap, entry_mcap),
        (
            {"text": "Обзор", "callback_data": f"ref:{ca}", "icon_custom_emoji_id": BTN_ICON_BACK}
            if holders_open
            else {"text": "Холдеры", "callback_data": f"hld:{ca}", "icon_custom_emoji_id": BTN_ICON_HOLDERS}
        ),
        {
            "text": "В муте" if token_muted else "Мут",
            "callback_data": f"mute:{ca}",
            "icon_custom_emoji_id": BTN_ICON_OK if token_muted else BTN_ICON_MUTE,
        },
    ]
    if topic_slot == "feed" and handle:
        row2.append(
            {
                "text": "Кит",
                "callback_data": f"mt:{handle.lower()[:40]}",
                "icon_custom_emoji_id": BTN_ICON_OK if trader_muted else BTN_ICON_MUTE,
            }
        )
    return {"inline_keyboard": [row1, row2]}


def extract_buys_sells(pair: dict[str, Any], age_min: float = 0.0) -> tuple[int, int, int | None]:
    """Извлекает (buys, sells, buys_pct) из DexScreener txns (m5 для совсем свежих, h1 для остальных)."""
    txns = pair.get("txns") or {}
    bucket = txns.get("m5") if (age_min > 0 and age_min < 15.0 and txns.get("m5")) else (txns.get("h1") or txns.get("m5") or {})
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
    """Возвращает фирменный премиум-эмодзи бейдж [S] / [A] / [B]."""
    t = tier.upper()
    entry = TIER_EMOJI_MAP.get(t)
    if entry:
        cid, fb = entry
        return f'<tg-emoji emoji-id="{cid}">{fb}</tg-emoji>'
    return f"<code>[{html.escape(t)}]</code>"


def _extract_tier_from_html(html_text: str) -> str:
    """Определяет тир S/A/B из кэшированной HTML-карточки (по премиум-эмодзи ID или legacy [S])."""
    for t_key, (cid, _) in TIER_EMOJI_MAP.items():
        if cid in html_text:
            return t_key
    m = re.search(r"\[(S|A|B)\]", html_text)
    return m.group(1) if m else "A"


def _downgrade_tier_badge_html(html_text: str, new_tier: str = "B") -> str:
    """Понижает премиум-бейдж [S]/[A] в шапке до [B], если анти-бандл нашёл тяжёлый кластер >= 20%."""
    new_badge = _tier_badge_html(new_tier)
    out = html_text
    for old_t in ("S", "A"):
        if old_t == new_tier:
            continue
        old_badge = _tier_badge_html(old_t)
        if old_badge in out:
            out = out.replace(old_badge, new_badge, 1)
            return out
    return re.sub(r"<code>\[(S|A)\]</code>", new_badge, out, count=1)


def build_metrics_blockquote(
    cur_mcap: float | int | None,
    liq_usd: float | int | None,
    vol_h1: float | int | None,
    pc_m5: float | int | None,
    pc_h1: float | int | None,
    age_min: float,
    entry_mcap: float = 0.0,
    sec_text: str = "",
    buys: int = 0,
    sells: int = 0,
    buys_pct: int | None = None,
) -> str:
    """Строгий Pro-терминал <blockquote> (моноширинные цифры + премиум-полоска Buy/Sell, без лишнего слова SEC)."""
    delta_html = ""
    mc_f = float(cur_mcap or 0.0)
    if entry_mcap > 0 and mc_f > 0:
        ratio = mc_f / entry_mcap
        if ratio >= 1.05:
            delta_html = f" (<b>×{ratio:.1f}</b>)"
        elif ratio <= 0.95:
            delta_html = f" (<b>{(ratio - 1.0) * 100:+.0f}%</b>)"
    sec_part = f" · <code>{html.escape(sec_text)}</code>" if sec_text else ""
    rows = [
        f"<b>MC</b> <code>{format_usd(cur_mcap)}</code>{delta_html} · <b>LIQ</b> <code>{format_usd(liq_usd)}</code>",
        f"<b>1H</b> <code>{format_usd(vol_h1)}</code> · <b>5m/1h</b> <code>{format_pct(pc_m5)} / {format_pct(pc_h1)}</code>",
    ]
    if buys_pct is not None and (buys + sells) > 0:
        rows.append(
            f"{render_buys_emoji_bar(buys_pct)} <code>{buys_pct}% · {buys}/{sells}</code>"
        )
    rows.append(f"<b>AGE</b> <code>{format_age(age_min)}</code>{sec_part}")
    return "<blockquote>" + "\n".join(rows) + "</blockquote>"


def build_flow_blockquote(ca: str, rec: dict[str, Any] | None) -> str:
    """Третья вкладка [Поток]: живой баланс входов/выходов FOMO+Shadow и чистый приток в $."""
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
        h_str = " · ".join(
            (
                f"<b>{html.escape(h)}</b> <code>{format_usd(u)}</code>"
                if h.startswith("Shadow ")
                else f'<a href="{html.escape(_fomo_profile_url(h), quote=True)}">@{html.escape(h)}</a> <code>{format_usd(u)}</code>'
            )
            for h, u in sorted(holding_list, key=lambda x: x[1], reverse=True)[:4]
        )
        lines.append(f"<b>Держат</b> {h_str}")

    if exited_usd_map:
        e_str = " · ".join(
            (
                f"{html.escape(h)} <code>-{format_usd(u)}</code>"
                if h.startswith("Shadow ")
                else f"@{html.escape(h)} <code>-{format_usd(u)}</code>"
            )
            for h, u in list(exited_usd_map.items())[:4]
        )
        lines.append(f"<b>Вышли</b> {e_str}")
    elif exited_set:
        e_str = " · ".join(
            html.escape(h) if h.startswith("shadow ") else f"@{html.escape(h)}"
            for h in list(exited_set)[:4]
        )
        lines.append(f"<b>Вышли</b> {e_str}")

    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def build_holders_blockquote(
    snap: dict[str, Any],
    token_address: str,
    fomo_holders_data: dict[str, Any] | None = None,
) -> str:
    """Вкладка [Холдеры] прямо внутри <blockquote>: ончейн-снимок + живые FOMO-сумки и PnL."""
    lines = ["<b>ХОЛДЕРЫ · ОНЧЕЙН</b>"]
    if snap.get("has_v4_lp_trap"):
        lines.append("⚠️ <b>РИСК вывода LP</b>")

    creator = str(snap.get("creator") or "")
    if creator:
        short_dev = f"{creator[:6]}..{creator[-4:]}"
        dev_url = html.escape(explorer_address_url("elysium", creator), quote=True)
        dev_pct = float(snap.get("creator_pct") or 0.0)
        txs = int(snap.get("creator_txs") or 0)
        tx_str = f" <i>({txs}+ tx)</i>" if txs >= 50 else (f" <i>({txs} tx)</i>" if txs else "")
        lines.append(f'<b>Дев</b> <a href="{dev_url}">{short_dev}</a> · <code>{dev_pct:.1f}%</code>{tx_str}')

    meta_bits: list[str] = []
    if float(snap.get("pool_pct") or 0.0) > 0:
        meta_bits.append(f"<b>Пулы</b> <code>{float(snap['pool_pct']):.1f}%</code>")
    if float(snap.get("burn_pct") or 0.0) > 0:
        meta_bits.append(f"<b>Burn</b> <code>{float(snap['burn_pct']):.1f}%</code>")
    if float(snap.get("people_top10_pct") or 0.0) > 0:
        meta_bits.append(f"<b>Топ-10</b> <code>{float(snap['people_top10_pct']):.1f}%</code>")
    if meta_bits:
        lines.append(" · ".join(meta_bits))

    p_top = (snap.get("people_top") or [])[:5]
    if p_top:
        top_str = " · ".join(f"{p:.1f}" for _, p in p_top) + "%"
        lines.append(f"<b>Топ-5</b> <code>{top_str}</code>")

    bundle = snap.get("bundle") if isinstance(snap.get("bundle"), dict) else None
    b_pct = float((bundle or {}).get("pct") or 0.0)
    b_cnt = int((bundle or {}).get("wallets") or 0)
    if b_pct >= 8.0 and b_cnt >= 2:
        b_reasons = " · ".join(str(r) for r in ((bundle or {}).get("reasons") or [])[:2])
        r_part = f" <i>({html.escape(b_reasons)})</i>" if b_reasons else ""
        warn_ico = "⚠️ " if b_pct >= 12.0 else ""
        lines.append(f"{warn_ico}<b>Бандл</b> <code>{b_pct:.0f}% · {b_cnt} кош.</code>{r_part}")

    big_c = [(a, p) for a, p in (snap.get("contracts_top") or []) if p >= 3.0][:2]
    if big_c:
        c_str = " · ".join(
            f'<a href="{html.escape(explorer_address_url("elysium", a), quote=True)}">{a[:6]}..{a[-4:]}</a> <code>{p:.1f}%</code>'
            for a, p in big_c
        )
        lines.append(f"<b>Контракты</b> {c_str}")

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
                t_raw = str(h_row["thesis"]).strip().replace("\n", " ")
                thesis_note = t_raw[:85] + ("…" if len(t_raw) > 85 else "")
        if thesis_note:
            lines.append(f"💬 <i>«{html.escape(thesis_note)}»</i>")
    else:
        fomo_h = (snap.get("fomo_holders") or [])[:5]
        if fomo_h:
            f_str = " · ".join(
                f'<a href="{html.escape(_fomo_profile_url(h), quote=True)}">@{html.escape(h)}</a> <code>{p:.1f}%</code>'
                for h, p in fomo_h
            )
            lines.append(f"<b>FOMO</b> {f_str}")

    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def format_socials_inline(links: dict[str, str], tw_line: str | None = None) -> str | None:
    """Компактная строка X + Site над CA, чтобы соцсети не плодили 3-й ряд кнопок."""
    parts: list[str] = []
    if tw_line:
        # Чистим ведущую иконку и '<b>X:</b> ' из fetch_twitter_info -> 'X <a ...>@handle</a> ...'
        cleaned = re.sub(r"^(?:<tg-emoji[^>]*>.*?</tg-emoji>\s*)?(?:<b>X:</b>\s*)?", "", tw_line).strip()
        if cleaned:
            parts.append(f"X {cleaned}")
    elif links.get("twitter"):
        tw_u = links["twitter"]
        m = re.search(r"(?:x\.com|twitter\.com)/([A-Za-z0-9_]{1,30})", tw_u, re.I)
        lbl = f"@{m.group(1)}" if m and m.group(1).lower() not in ("i", "intent", "search", "communities") else "Twitter"
        parts.append(f'<a href="{html.escape(tw_u, quote=True)}">X {html.escape(lbl)}</a>')

    if links.get("website"):
        site_u = links["website"]
        dom = urlparse(site_u).netloc.lower().removeprefix("www.") or "Site"
        parts.append(f'<a href="{html.escape(site_u, quote=True)}">{html.escape(dom[:24])}</a>')

    return " · ".join(parts) if parts else None


def _replace_metrics_blockquote(html_text: str, new_bq: str) -> str:
    """Заменяет строго основной <blockquote> (не трогая <blockquote expandable> со списком китов!)."""
    return re.sub(r"<blockquote>.*?</blockquote>", lambda _: new_bq, html_text, count=1, flags=re.DOTALL)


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
    """Считает видимую длину HTML-текста (Telegram проверяет лимит 1024 именно по видимым символам)."""
    plain = re.sub(r"<[^>]+>", "", text)
    return len(html.unescape(plain))


def _trim_caption_html(text: str, limit: int = 1018) -> str:
    """Безопасно подрезает подпись фото под лимит Telegram 1024 видимых символа, не ломая HTML-теги."""
    if _visible_html_len(text) <= limit:
        return text
    # 1. Сначала пробуем убрать ИИ-хвост (если последний абзац — курсивный AI-вывод без <blockquote>)
    if "\n\n" in text:
        head, tail = text.rsplit("\n\n", 1)
        if "<i>" in tail and "<blockquote>" not in tail and _visible_html_len(head) <= limit:
            return head
    # 2. Подрезаем построчно с конца (сохраняя шапку и <blockquote>)
    lines = text.splitlines()
    while len(lines) > 1 and _visible_html_len("\n".join(lines)) > limit:
        removed = lines.pop()
        if "</blockquote>" in removed and "<blockquote>" not in removed:
            lines[-1] = lines[-1] + "</blockquote>"
    return "\n".join(lines)


async def _render_live_chart_for_pair(
    client: httpx.AsyncClient,
    best_pair: dict[str, Any],
    age_min: float,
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
    candles, tf_lbl = await fetch_elysium_ohlcv(client, pool_addr, age_min)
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
    """Отправляет PNG-график/инфографику с HTML-подписью и инлайн-кнопками."""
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
    try:
        r = await client.post(
            url,
            data=data,
            files={"photo": ("chart.png", photo_bytes, "image/png")},
            timeout=15.0,
        )
        res = r.json() if r.status_code == 200 else None
        if isinstance(res, dict) and res.get("ok"):
            return int((res.get("result") or {}).get("message_id") or 1)
        logger.debug("sendPhoto failed (%s): %s", r.status_code, r.text[:200])
    except Exception as exc:
        logger.debug("sendPhoto error: %s", exc)
    return None


async def edit_telegram_caption(
    client: httpx.AsyncClient,
    cfg: Config,
    chat_id: str,
    message_id: int,
    caption: str,
    reply_markup: dict[str, Any] | None = None,
) -> bool:
    """Мгновенно обновляет подпись и кнопки у фото-карточки (без перезагрузки картинки)."""
    url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/editMessageCaption"
    safe_cap = _trim_caption_html(caption)
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": int(message_id),
        "caption": safe_cap,
        "parse_mode": "HTML",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    resp = await request_json_safe(client, "POST", url, json_body=payload, timeout=10.0, max_retries=1)
    ok = bool(resp and resp.get("ok"))
    if ok:
        _cache_alert_html(chat_id, message_id, safe_cap, reply_markup, is_photo=True)
    return ok


async def edit_telegram_media_photo(
    client: httpx.AsyncClient,
    cfg: Config,
    chat_id: str,
    message_id: int,
    photo_bytes: bytes,
    caption: str,
    reply_markup: dict[str, Any] | None = None,
) -> bool:
    """Атомарно обновляет И саму PNG-картинку графика, И подпись, И цветные кнопки прямо на месте!"""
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
    try:
        r = await client.post(
            url,
            data=data,
            files={"chart": ("chart.png", photo_bytes, "image/png")},
            timeout=15.0,
        )
        res = r.json() if r.status_code == 200 else None
        if isinstance(res, dict) and res.get("ok"):
            _cache_alert_html(chat_id, message_id, safe_cap, reply_markup, is_photo=True)
            return True
    except Exception as exc:
        logger.debug("editMessageMedia error: %s", exc)
    return False


async def edit_alert_smart(
    client: httpx.AsyncClient,
    cfg: Config,
    chat_id: str,
    message_id: int,
    text: str,
    reply_markup: dict[str, Any] | None = None,
    photo_bytes: bytes | None = None,
    force_is_photo: bool | None = None,
) -> bool:
    """Универсальный редактор карточки: сам выбирает editMessageMedia / editMessageCaption / editMessageText."""
    is_ph = force_is_photo if force_is_photo is not None else _is_cached_alert_photo(chat_id, message_id)
    if is_ph:
        if photo_bytes:
            ok = await edit_telegram_media_photo(
                client, cfg, chat_id, message_id, photo_bytes, text, reply_markup
            )
            if ok:
                return True
        return await edit_telegram_caption(client, cfg, chat_id, message_id, text, reply_markup)
    return await edit_telegram_message(client, cfg, chat_id, message_id, text, reply_markup)


async def edit_telegram_message(
    client: httpx.AsyncClient,
    cfg: Config,
    chat_id: str,
    message_id: int,
    text: str,
    reply_markup: dict[str, Any] | None = None,
) -> bool:
    """Тихо обновляет уже отправленное сообщение в Telegram (для фоновой догрузки, авто-обновлений и вкладок)."""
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
        client, "POST", url, json_body=payload, timeout=10.0, max_retries=1
    )
    ok = bool(resp and resp.get("ok"))
    if ok:
        _cache_alert_html(chat_id, message_id, text, reply_markup)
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
    url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/editMessageReplyMarkup"
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "reply_markup": reply_markup,
    }
    resp = await request_json_safe(
        client, "POST", url, json_body=payload, timeout=8.0, max_retries=1
    )
    return bool(resp and resp.get("ok"))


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

    if data.startswith("dig:"):
        tab = data[4:].strip().lower()
        if tab not in ("coins", "traders", "alpha"):
            await answer_callback_query(client, cfg, cb_id)
            return
        digest_data: dict[str, Any] = {}
        if _FOMO_RADAR is not None and _FOMO_RADAR.last_digest_snapshot:
            digest_data = dict(_FOMO_RADAR.last_digest_snapshot)
        elif _TRADER_STATS is not None:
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
            )
        tab_toast = {
            "coins": "Монеты дня (пик от сигнала)",
            "traders": "Топ трейдеров по винрейту",
            "alpha": "Shadow Smart & Winner Devs",
        }.get(tab, "Дайджест обновлён")
        await answer_callback_query(client, cfg, cb_id, tab_toast)
        return

    if data.startswith("mt:"):
        target_handle = data[3:].strip().lower().lstrip("@")
        if not target_handle or _GROUP_UI is None:
            await answer_callback_query(client, cfg, cb_id, "Не удалось обновить мут")
            return
        now_muted = _GROUP_UI.toggle_mute_trader(target_handle)
        asyncio.create_task(_GROUP_UI.sync_to_github(client))
        markup = msg.get("reply_markup")
        if isinstance(markup, dict) and msg_id:
            kb = markup.get("inline_keyboard") or []
            new_kb: list[list[dict[str, Any]]] = []
            for row in kb:
                new_row: list[dict[str, Any]] = []
                for btn in row:
                    b_copy = dict(btn)
                    if b_copy.get("callback_data") == data:
                        b_copy["icon_custom_emoji_id"] = BTN_ICON_OK if now_muted else BTN_ICON_MUTE
                        if b_copy.get("text") != "Кит":
                            short_h = target_handle[:12]
                            b_copy["text"] = f"🔔 @{short_h}" if now_muted else f"🔇 @{short_h}"
                    new_row.append(b_copy)
                new_kb.append(new_row)
            await edit_telegram_reply_markup(
                client, cfg, chat_id, msg_id, {"inline_keyboard": new_kb}
            )
            cur_h = _get_cached_alert_html(chat_id, msg_id)
            if cur_h:
                _cache_alert_html(chat_id, msg_id, cur_h, {"inline_keyboard": new_kb})
        toast = (
            f"🔇 @{target_handle} убран из соло-ленты (остаётся в COMBO)"
            if now_muted
            else f"🔔 @{target_handle} возвращён в соло-ленту"
        )
        await answer_callback_query(client, cfg, cb_id, toast)
        return

    if data.startswith("mute:"):
        ca = data[5:].strip()
        if not ca or _FOMO_RADAR is None:
            await answer_callback_query(client, cfg, cb_id, "Радар не активен")
            return
        now_muted = _FOMO_RADAR.toggle_mute_token(ca)
        markup = msg.get("reply_markup")
        if isinstance(markup, dict) and msg_id:
            kb = markup.get("inline_keyboard") or []
            new_kb: list[list[dict[str, Any]]] = []
            for row in kb:
                new_row: list[dict[str, Any]] = []
                for btn in row:
                    b_copy = dict(btn)
                    if b_copy.get("callback_data") == data:
                        b_copy["text"] = "В муте" if now_muted else "Мут"
                        b_copy["icon_custom_emoji_id"] = BTN_ICON_OK if now_muted else BTN_ICON_MUTE
                    new_row.append(b_copy)
                new_kb.append(new_row)
            await edit_telegram_reply_markup(
                client, cfg, chat_id, msg_id, {"inline_keyboard": new_kb}
            )
            cur_h = _get_cached_alert_html(chat_id, msg_id)
            if cur_h:
                _cache_alert_html(chat_id, msg_id, cur_h, {"inline_keyboard": new_kb})
        toast = (
            "🔕 Токен в муте на 24ч (без Exit / DCA / иксов)"
            if now_muted
            else "🔔 Мут снят — сигналы по токену снова активны"
        )
        await answer_callback_query(client, cfg, cb_id, toast)
        return

    if data.startswith("hld:"):
        ca = data[4:].strip().lower()
        if not ca:
            await answer_callback_query(client, cfg, cb_id)
            return
        cached_snap = _SNAP_CACHE.get(ca)
        snap: dict[str, Any] | None = None
        fomo_h_task = (
            _FOMO_DIR.fetch_token_fomo_holders(
                client, ca, cfg.fomo_api_key, limit=10, is_auto=False, radar=_FOMO_RADAR
            )
            if (_FOMO_DIR is not None and cfg.fomo_api_key)
            else asyncio.sleep(0, result=None)
        )
        if cached_snap and (time.monotonic() - cached_snap[0] < 180.0):
            snap = cached_snap[1]
            fomo_h_data = await fomo_h_task
        else:
            await answer_callback_query(client, cfg, cb_id, "Загружаю холдеров…")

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
            await answer_callback_query(client, cfg, cb_id, "Не удалось загрузить холдеров")
            return

        dev_p = float(snap.get("creator_pct") or 0.0)
        t10_p = float(snap.get("people_top10_pct") or 0.0)
        f_cnt = int((fomo_h_data or {}).get("total_holders") or len(snap.get("fomo_holders") or []))
        if cached_snap:
            await answer_callback_query(
                client, cfg, cb_id, f"Дев {dev_p:.1f}% · Топ-10 {t10_p:.1f}% · FOMO: {f_cnt}"
            )

        cached_html = _get_cached_alert_html(chat_id, msg_id)
        if cached_html and "<blockquote>" in cached_html and msg_id:
            hld_bq = build_holders_blockquote(snap, ca, fomo_holders_data=fomo_h_data)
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
            )
        return

    if data.startswith("flw:"):
        ca = data[4:].strip().lower()
        if not ca:
            await answer_callback_query(client, cfg, cb_id)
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

        cached_html = _get_cached_alert_html(chat_id, msg_id)
        if cached_html and "<blockquote>" in cached_html and msg_id:
            flw_bq = build_flow_blockquote(ca, rec)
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
        best_pair = select_best_pair(pairs, "elysium", ca) or max(
            pairs, key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0.0)
        )
        sym = str((best_pair.get("baseToken") or {}).get("symbol") or "TOKEN")
        cur_mcap = float(best_pair.get("marketCap") or best_pair.get("fdv") or 0.0)
        liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or 0.0)
        vol_h1 = (best_pair.get("volume") or {}).get("h1")
        pc_m5 = (best_pair.get("priceChange") or {}).get("m5")
        pc_h1 = (best_pair.get("priceChange") or {}).get("h1")
        created_ms = best_pair.get("pairCreatedAt")
        age_min = (
            max(0.0, (time.time() * 1000.0 - float(created_ms)) / 60_000.0)
            if created_ms
            else 0.0
        )
        buys, sells, buys_pct = extract_buys_sells(best_pair, age_min)

        rec = _FOMO_RADAR.tracked_alerts.get(ca) if _FOMO_RADAR is not None else None
        entry_mcap = float((rec or {}).get("entry_mcap") or 0.0)
        sec_text = str((rec or {}).get("sec_text") or "")
        saved_pool = str((rec or {}).get("pool_address") or "")

        delta_toast = ""
        if entry_mcap > 0 and cur_mcap > 0:
            ratio = cur_mcap / entry_mcap
            delta_toast = f" (×{ratio:.1f})" if ratio >= 1.0 else f" ({(ratio - 1.0) * 100:+.0f}%)"

        toast = (
            f"${sym} · MC {format_usd(cur_mcap)}{delta_toast} · "
            f"Liq {format_usd(liq_usd)} · 5m {format_pct(pc_m5)}"
        )
        await answer_callback_query(client, cfg, cb_id, toast)

        new_mc_btn = build_live_mc_button(ca, cur_mcap, entry_mcap)
        cur_mk = msg.get("reply_markup") or _get_cached_alert_markup(chat_id, msg_id)
        new_mk = _patch_keyboard_action_row(cur_mk, ca, new_mc_btn=new_mc_btn, tab="overview")

        cached_html = _get_cached_alert_html(chat_id, msg_id)
        if cached_html and "<blockquote>" in cached_html and msg_id:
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
            )
        elif new_mk and msg_id:
            await edit_telegram_reply_markup(client, cfg, chat_id, msg_id, new_mk)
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
            cached_txt = _trim_caption_html(text) if used_photo else text
            _cache_alert_html(cfg.telegram_chat_id, dm_id, cached_txt, reply_markup, is_photo=used_photo)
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
            cached_txt = _trim_caption_html(text) if used_photo else text
            _cache_alert_html(_GROUP_UI.group_chat_id, grp_id, cached_txt, reply_markup, is_photo=used_photo)
            targets.append((_GROUP_UI.group_chat_id, grp_id, thread_id))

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
    """Компактная HTML-подпись под инфографикой дайджеста (строго <= 1000 символов для фото-caption)."""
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
                p_url = html.escape(_fomo_profile_url(h), quote=True)
                rugs_t = int(t.get("rugs") or 0)
                bq.append(
                    f'{i}. <a href="{p_url}"><b>@{html.escape(h)}</b></a> · '
                    f'<code>avg ×{float(t.get("avg_mult") or 0.0):.1f}</code> · '
                    f'{int(t.get("n") or 0)} сд. ({rugs_t} раг.)'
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
            f"<b>Shadow Smart</b> <code>{len(s_map)}</code> · <b>Winner Devs</b> <code>{len(d_map)}</code> · "
            f"<b>FOMO база</b> <code>{fomo_cnt}</code>"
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
                lines.append(
                    f'• <a href="{w_url}"><code>{addr[:6]}..{addr[-4:]}</code></a> · '
                    f"<b>{len(wins)} хитов</b> ({syms})"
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
        f"<b>24h</b> <code>{total} сигн.</code> · <b>Плюс/Раг</b> <code>{green}/{rugs}</code> · <b>Пик</b> <code>×{avg_peak:.1f}</code>",
        f"<b>Приток FOMO</b> <code>{format_usd(flow_24h)}</code> · <b>Активных китов</b> <code>{whales_24h}</code>",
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
            rug_tag = " ⚠️раг" if item.get("is_rug") else ""
            f_url = html.escape(_fomo_token_url(ch, addr), quote=True)
            d_url = html.escape(f"https://dexscreener.com/{ch}/{addr}", quote=True)
            lines.append(
                f'{i}. <a href="{f_url}"><b>${sym}</b></a> <code>×{pm:.1f}</code> '
                f'({format_usd(em)}→{format_usd(pk)}){rug_tag} · <a href="{d_url}">Dex</a>'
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
    if _FOMO_RADAR is not None:
        _FOMO_RADAR.last_digest_snapshot = snap
        _FOMO_RADAR.save_state()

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
        logger.debug("Ошибка рендера PNG-инфографики дайджеста: %s", exc)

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


async def process_fomo_radar_buys(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    stats: BotRuntimeStats,
) -> None:
    """Обрабатывает живые ончейн-покупки 400+ топов FOMO на Elysium и шлёт алерты."""
    if stats.paused or not cfg.enable_fomo_radar or "elysium" not in cfg.chains:
        return

    extra_w = _ALPHA_HUNTER.shadow_wallet_set() if _ALPHA_HUNTER is not None else None
    events = await fomo_radar.poll_new_buys(client, extra_wallets=extra_w)
    for ev in events:
        token_address = str(ev["token_address"])
        trader = ev["trader"]
        handle = str(trader["handle"])
        is_repeat = bool(ev.get("is_repeat_buy"))
        is_shadow = bool(ev.get("is_shadow"))
        dedupe_key = (handle.lower(), token_address.lower())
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

        price_usd = float(best_pair.get("priceUsd") or 0.0)
        liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or 0.0)
        buy_usd = float(ev["token_amount"]) * price_usd

        # Отсекаем совсем пыль (< $50) и пустые пулы (< $3K ликвидности)
        if buy_usd < 50.0 or liq_usd < 3000.0:
            continue

        now_mono = time.monotonic()
        fomo_radar._recent_alerts[dedupe_key] = now_mono
        t_key = token_address.lower()
        mcap_val = float(best_pair.get("marketCap") or best_pair.get("fdv") or 0.0)
        sym_raw = str((best_pair.get("baseToken") or {}).get("symbol") or "TOKEN")

        # Ветка SHADOW SMART (скрытый кошелёк-победитель вне базы FOMO!)
        if is_shadow:
            if buy_usd < 400.0 or liq_usd < 5000.0 or is_repeat:
                continue
            shadow_meta = _ALPHA_HUNTER.lookup_shadow(str(ev.get("wallet") or "")) if _ALPHA_HUNTER else None
            prev_wins = [f"${x.get('symbol')}" for x in ((shadow_meta or {}).get("wins") or [])[-4:] if x.get("symbol")]
            wins_str = ", ".join(prev_wins) if prev_wins else "ранние иксы Elysium"
            symbol = html.escape(sym_raw)
            mcap = best_pair.get("marketCap") or best_pair.get("fdv")
            vol_h1 = (best_pair.get("volume") or {}).get("h1")
            pc_m5 = (best_pair.get("priceChange") or {}).get("m5")
            pc_h1 = (best_pair.get("priceChange") or {}).get("h1")
            created_ms = best_pair.get("pairCreatedAt")
            age_min = (
                max(0.0, (time.time() * 1000.0 - float(created_ms)) / 60_000.0)
                if created_ms
                else 0.0
            )
            w_addr = str(ev.get("wallet") or "")
            w_url = html.escape(explorer_address_url("elysium", w_addr), quote=True)
            short_w = f"{w_addr[:6]}..{w_addr[-4:]}" if len(w_addr) > 12 else w_addr
            has_lp_risk = await check_elysium_v4_lp_trap(client, token_address)
            links = extract_links({}, best_pair)
            buys, sells, buys_pct = extract_buys_sells(best_pair, age_min)
            sig_tier, _ = compute_signal_score(
                combo_count=1,
                is_shadow=True,
                buy_usd=buy_usd,
                liq_usd=liq_usd,
                mcap_val=mcap_val,
                buys_pct=buys_pct,
                has_lp_risk=has_lp_risk,
                has_socials=bool(links),
            )
            s_head = [
                f"{_ui_emoji('vip')} <b>SHADOW SMART · ${symbol}</b> {_tier_badge_html(sig_tier)}",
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
            )
            s_chart_png = await _render_live_chart_for_pair(
                client,
                best_pair,
                age_min,
                entry_mcap=mcap_val,
                tier=sig_tier,
                buys_pct=buys_pct,
            )
            s_targets = await broadcast_alert(
                client,
                cfg,
                "vip",
                "\n".join(s_head + [ca_line]),
                s_markup,
                photo_bytes=s_chart_png,
            )
            if s_targets:
                stats.alerts_sent += 1
                sh_label = f"Shadow {short_w}"
                sh_buyers = fomo_radar.token_buyers.setdefault(t_key, {})
                sh_buyers[sh_label] = sh_buyers.get(sh_label, 0.0) + buy_usd
                fomo_radar.mark_token_activity(token_address, is_mature=(age_min >= 2880.0))
                fomo_radar.register_alert_for_exit_tracking(
                    token_address=token_address,
                    symbol=sym_raw,
                    entry_mcap=mcap_val,
                    targets=s_targets,
                    buyer_wallet=w_addr,
                    handle=sh_label,
                    pool_address=str(best_pair.get("pairAddress") or ""),
                )
                asyncio.create_task(
                    _bg_attach_dev_and_bundle(
                        client, cfg, s_targets, token_address, best_pair, pairs, age_min, buys, sells, buys_pct
                    )
                )
                logger.info("🕵️ SHADOW SMART алерт: %s -> $%s ($%.0f, [%s])", short_w, sym_raw, buy_usd, sig_tier)
            continue

        buyers_map = fomo_radar.token_buyers.setdefault(t_key, {})
        if not buyers_map or t_key not in fomo_radar.token_first_buy_ts:
            fomo_radar.token_first_buy_ts[t_key] = time.time()
        buyers_map[handle] = buyers_map.get(handle, 0.0) + buy_usd
        fomo_radar.add_buyer_to_tracked(token_address, str(ev.get("wallet") or ""), handle)

        # Всегда фиксируем вход в движок авто-статистики (даже для приглушённых трейдеров!)
        if _TRADER_STATS is not None and mcap_val > 0 and not is_repeat:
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
        size_mult = (buy_usd / avg_buy_u) if (calls_n >= 4 and avg_buy_u >= 80.0) else 0.0
        is_conviction = bool(size_mult >= 3.0 and buy_usd >= 600.0 and not is_muted_solo)

        # Авто-реплай докупки (DCA) от VIP-кита по уже алертованной монете (со звуком, кулдаун 3 мин, от $300)
        if is_repeat:
            rec = fomo_radar.tracked_alerts.get(t_key)
            last_dca = fomo_radar._recent_dca.get(dedupe_key, 0.0)
            if (
                is_vip
                and buy_usd >= 300.0
                and rec is not None
                and rec.get("targets")
                and not fomo_radar.is_token_muted(token_address)
                and (now_mono - last_dca) >= 180.0
            ):
                fomo_radar._recent_dca[dedupe_key] = now_mono
                fomo_radar.save_state()
                sym_esc = html.escape(sym_raw)
                prof_esc = html.escape(_fomo_profile_url(handle), quote=True)
                tx_esc = html.escape(explorer_tx_url("elysium", str(ev.get("tx_hash") or "")), quote=True)
                total_u = buyers_map.get(handle, buy_usd)
                dca_text = (
                    f"{_ui_emoji('vip')} <b>DCA · ${sym_esc}</b>  "
                    f'<a href="{prof_esc}"><b>@{html.escape(handle)}</b></a> <code>+{format_usd(buy_usd)}</code>\n'
                    f"<blockquote>"
                    f"<b>Всего</b> <code>{format_usd(total_u)}</code> · <b>MC</b> <code>{format_usd(mcap_val)}</code> · "
                    f'<a href="{tx_esc}">Tx</a>'
                    f"</blockquote>"
                )
                for t_chat, t_reply_id, t_thread_id in rec["targets"]:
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

        # Чистые пороги (отсекаем мелочь!):
        # - VIP SMART / Conviction (3x+ от чека): от $200
        # - LIVE FEED (обычные FOMO-киты): от $500
        # - FOMO COMBO (2 / 5 / 10 китов): MCap >= $15K и сумма >= $500
        if combo_count == 1:
            if is_muted_solo or 1 in sent_milestones:
                continue
            solo_floor = 200.0 if (is_vip or is_conviction) else max(cfg.min_fomo_buy_usd, 500.0)
            if buy_usd < solo_floor:
                continue
            milestone = 1
        else:
            if mcap_val < 15_000.0 or sum(buyers_map.values()) < 500.0:
                continue
            milestone = next((m for m in (10, 5, 2) if combo_count >= m), None)
            if milestone is None or milestone in sent_milestones:
                continue

        sent_milestones.add(milestone)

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
            else 0.0
        )
        fomo_radar.mark_token_activity(token_address, is_mature=(age_min >= 2880.0))

        followers = format_compact_num(trader.get("followers") or 0)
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
            buy_usd=buy_usd,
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
            header = f"{_ui_emoji('combo')} <b>{combo_title} · ${symbol}</b> {_tier_badge_html(sig_tier)}  <i>{_ru_whales(combo_count)} · {speed_lbl}</i>"
            topic_slot = "combo"
        elif is_vip or is_conviction:
            conv_hdr = f"  <i>Сайз ×{size_mult:.1f}</i>" if is_conviction else ""
            header = f"{_ui_emoji('vip')} <b>VIP SMART · ${symbol}</b> {_tier_badge_html(sig_tier)}{conv_hdr}"
            topic_slot = "vip"
        else:
            header = f"{_ui_emoji('whale')} <b>SMART BUY · ${symbol}</b> {_tier_badge_html(sig_tier)}"
            topic_slot = "feed"

        fomo_prof_url = html.escape(_fomo_profile_url(handle), quote=True)
        vip_tag = f" {_ui_emoji('vip')}" if is_vip else ""
        avg_badge = _TRADER_STATS.format_badge(handle) if _TRADER_STATS is not None else ""
        meta_parts = [f"{followers} sub"]
        if avg_badge:
            meta_parts.append(avg_badge)
        elif pnl_badge:
            meta_parts.append(pnl_badge)

        head_prefix: list[str] = [
            header,
            f'{_ui_emoji("user")} <a href="{fomo_prof_url}"><b>@{html.escape(handle)}</b></a>{vip_tag} · <b>{format_usd(buy_usd)}</b> <i>({" · ".join(meta_parts)})</i>',
        ]
        if is_conviction and combo_count >= 2:
            head_prefix.append(
                f"{_ui_emoji('combo')} <b>Сайз ×{size_mult:.1f}</b> <i>(обычно {format_usd(avg_buy_u)})</i>"
            )
        if combo_count >= 2:
            total_combo_u = sum(buyers_map.values())
            buyer_items = [
                (
                    f"<b>{html.escape(h)}</b> {format_usd(u)}"
                    if h.startswith("Shadow ")
                    else f'<a href="{html.escape(_fomo_profile_url(h), quote=True)}">@{html.escape(h)}</a>{"⭐️" if h.lower() in VIP_FOMO_TRADERS else ""} {format_usd(u)}'
                )
                for h, u in list(buyers_map.items())[:8]
            ]
            if combo_count >= 4:
                # 4+ китов прячем в нативный сворачиваемый <blockquote expandable>, чтобы карточка не раздувалась
                pairs_lines = [
                    " · ".join(buyer_items[j : j + 2]) for j in range(0, len(buyer_items), 2)
                ]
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

        metrics_block = build_metrics_blockquote(
            mcap,
            liq_usd,
            vol_h1,
            pc_m5,
            pc_h1,
            age_min,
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
        )
        if sent_targets:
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
                symbol,
                buy_usd,
                sig_tier,
                milestone,
                topic_slot,
                "png" if chart_png else "txt",
            )

            # Крупные монеты ($400K+) сразу отдаём в AlphaHunter на разбор ранних покупателей и дева
            if _ALPHA_HUNTER is not None and mcap_val >= 400_000.0:
                asyncio.create_task(
                    _ALPHA_HUNTER.analyze_winner_token(
                        client, token_address, sym_raw, mcap_val, 1.0, _FOMO_DIR
                    )
                )

            # В фоне тихо вклеиваем в исходный алерт: SEC прямо в <blockquote> + X + ИИ-сводку (без второго сообщения!)
            want_ai = bool(
                cfg.enable_ai_audit
                and milestone in (1, 2)
                and t_key not in _AUTO_AI_SUMMARY_SENT
                and not fomo_radar.has_ai_sent(token_address)
            )
            want_onchain = bool(cfg.enable_launch_check and milestone in (1, 2))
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
                    _prefix: list[str] = list(head_prefix),
                    _ca_line: str = ca_line,
                    _markup: dict[str, Any] = reply_markup_obj,
                    _pair: dict[str, Any] = best_pair,
                    _links: dict[str, str] = links,
                    _age: float = age_min,
                    _addr: str = token_address,
                    _mcap: Any = mcap,
                    _liq: float = liq_usd,
                    _vol1: Any = vol_h1,
                    _pm5: Any = pc_m5,
                    _ph1: Any = pc_h1,
                    _buys: int = buys,
                    _sells: int = sells,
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
                        if isinstance(snap, dict) and snap.get("ok"):
                            if _FOMO_RADAR is not None and snap.get("creator"):
                                _FOMO_RADAR.set_token_dev_meta(
                                    _addr,
                                    str(snap.get("creator") or ""),
                                    int(snap.get("total_supply") or 0),
                                )
                            mc_f_bg = float(_mcap or 0.0)
                            if _age < 2880.0 and (mc_f_bg <= 0 or mc_f_bg < 3_000_000.0):
                                snap["bundle"] = await detect_elysium_bundles(client, _addr, snap, _p_addrs)
                                heavy_bundle = float((snap.get("bundle") or {}).get("pct") or 0.0) >= 20.0
                            _SNAP_CACHE[_addr.lower()] = (time.monotonic(), snap)
                            sec_compact = format_sec_compact(snap)
                            if sec_compact and _FOMO_RADAR is not None:
                                _FOMO_RADAR.set_token_sec_text(_addr, sec_compact)

                        ai_text = None
                        if _do_ai:
                            res_ai = await run_ai_audit(client, cfg, {}, _pair, _links, _age, stats, tw_ai)
                            if (
                                res_ai
                                and not res_ai.startswith("⚠️")
                                and res_ai.strip().upper() != "SKIP"
                            ):
                                ai_text = res_ai.replace("**", "").strip()
                        if not tw_line and not ai_text and not sec_compact:
                            return

                        fresh_bq = build_metrics_blockquote(
                            _mcap,
                            _liq,
                            _vol1,
                            _pm5,
                            _ph1,
                            _age,
                            sec_text=sec_compact,
                            buys=_buys,
                            sells=_sells,
                            buys_pct=_bpct,
                        )
                        soc_line = format_socials_inline(_links, tw_line)
                        new_lines = list(_prefix)
                        if heavy_bundle and new_lines:
                            new_lines[0] = _downgrade_tier_badge_html(new_lines[0], "B")
                        new_lines.append(
                            ("\n" if not _prefix[-1].endswith("</blockquote>") else "") + fresh_bq
                        )
                        if soc_line:
                            new_lines.append(soc_line)
                        new_lines.append(_ca_line)
                        if ai_text:
                            new_lines.append(f"\n{_ui_emoji('brain')} <i>{html.escape(ai_text)}</i>")
                        updated_text = "\n".join(new_lines)
                        for t_chat, t_msg_id, _ in _targets:
                            cur_h = _get_cached_alert_html(t_chat, t_msg_id) or ""
                            if "ХОЛДЕРЫ · ОНЧЕЙН" in cur_h or "ПОТОК FOMO" in cur_h:
                                continue
                            cur_mk = _get_cached_alert_markup(t_chat, t_msg_id) or _markup
                            await edit_alert_smart(client, cfg, t_chat, t_msg_id, updated_text, cur_mk)
                    except Exception as exc:
                        logger.debug("Фоновое обогащение FOMO-алерта не удалось: %s", exc)

                asyncio.create_task(_bg_enrich())


async def _bg_attach_dev_and_bundle(
    client: httpx.AsyncClient,
    cfg: Config,
    targets: list[tuple[str, int, int | None]],
    token_address: str,
    best_pair: dict[str, Any],
    pairs: list[dict[str, Any]],
    age_min: float,
    buys: int = 0,
    sells: int = 0,
    buys_pct: int | None = None,
) -> None:
    """Лёгкий фоновый скан для SHADOW / THESIS / WS-карточек: регистрирует дева на DEV DUMP и вклеивает Анти-бандл."""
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
        heavy_bundle = False
        if age_min < 2880.0 and (mc_f <= 0 or mc_f < 3_000_000.0):
            snap["bundle"] = await detect_elysium_bundles(client, ca, snap, p_addrs)
            heavy_bundle = float((snap.get("bundle") or {}).get("pct") or 0.0) >= 20.0
        _SNAP_CACHE[ca] = (time.monotonic(), snap)
        sec_compact = format_sec_compact(snap)
        if not sec_compact:
            return
        if _FOMO_RADAR is not None:
            _FOMO_RADAR.set_token_sec_text(ca, sec_compact)
        liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or 0.0)
        vol_h1 = (best_pair.get("volume") or {}).get("h1")
        pc_m5 = (best_pair.get("priceChange") or {}).get("m5")
        pc_h1 = (best_pair.get("priceChange") or {}).get("h1")
        fresh_bq = build_metrics_blockquote(
            mcap, liq_usd, vol_h1, pc_m5, pc_h1, age_min, sec_text=sec_compact, buys=buys, sells=sells, buys_pct=buys_pct
        )
        for t_chat, t_msg_id, _ in targets:
            cur_h = _get_cached_alert_html(t_chat, t_msg_id) or ""
            if not cur_h or "<blockquote>" not in cur_h or "ХОЛДЕРЫ · ОНЧЕЙН" in cur_h or "ПОТОК FOMO" in cur_h:
                continue
            upd_h = _replace_metrics_blockquote(cur_h, fresh_bq)
            if heavy_bundle:
                upd_h = _downgrade_tier_badge_html(upd_h, "B")
            cur_mk = _get_cached_alert_markup(t_chat, t_msg_id)
            await edit_alert_smart(client, cfg, t_chat, t_msg_id, upd_h, cur_mk)
    except Exception as exc:
        logger.debug("Фоновый скан дева/бандла (%s): %s", token_address[:10], exc)


async def process_fomo_radar_exits(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    stats: BotRuntimeStats,
) -> None:
    """Отслеживает продажи (Smart Exit / громкий MASS EXIT / громкий DEV DUMP) по алертованным монетам."""
    if stats.paused or not cfg.enable_fomo_radar or "elysium" not in cfg.chains:
        return

    exit_events = await fomo_radar.poll_new_exits(client)
    for ev in exit_events:
        token_address = str(ev["token_address"])
        handle = str(ev["handle"])
        alert_meta = ev["alert_meta"]
        targets = alert_meta.get("targets") or []
        if not targets:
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

        price_usd = float(best_pair.get("priceUsd") or 0.0)
        sell_usd = float(ev["token_amount"]) * price_usd
        cur_mcap = float(best_pair.get("marketCap") or best_pair.get("fdv") or 0.0)
        entry_mcap = float(alert_meta.get("entry_mcap") or 0.0)
        sym = html.escape(str(alert_meta.get("symbol") or (best_pair.get("baseToken") or {}).get("symbol") or "TOKEN"))

        mult_str = ""
        if entry_mcap > 0 and cur_mcap > 0:
            ratio = cur_mcap / entry_mcap
            if ratio >= 1.0:
                mult_str = f" (<b>×{ratio:.1f}</b>)"
            else:
                pct_drop = (ratio - 1.0) * 100.0
                mult_str = f" (<b>{pct_drop:+.0f}%</b>)"

        tx_url = explorer_tx_url("elysium", str(ev.get("tx_hash") or ""))

        # ── ВЕТКА 1: ГРОМКИЙ DEV DUMP (слив девом >= 1% supply или >= $300) ────
        if ev.get("is_dev_dump"):
            dumped_pct = float(ev.get("dumped_pct") or 0.0)
            rem_pct = float(ev.get("dev_remaining_pct") or 0.0)
            if sell_usd < 300.0 and dumped_pct < 1.0:
                continue
            dev_w = str(ev.get("wallet") or "")
            dev_url = html.escape(explorer_address_url("elysium", dev_w), quote=True)
            pct_tag = f"-{dumped_pct:.1f}% · " if dumped_pct >= 0.1 else ""
            text = (
                f"{_ui_emoji('alert')} <b>DEV DUMP · ${sym}</b>  "
                f'<code>{pct_tag}-{format_usd(sell_usd)}</code>\n'
                f"<blockquote>"
                f'<b>Дев</b> <a href="{dev_url}">{dev_w[:6]}..{dev_w[-4:]}</a> · '
                f"<b>Осталось</b> <code>{rem_pct:.1f}%</code> · "
                f"<b>MC</b> <code>{format_usd(cur_mcap)}</code>{mult_str} · "
                f'<a href="{html.escape(tx_url, quote=True)}">Tx</a>'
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
            fomo_radar.save_state()
            logger.info("🚨 Громкий DEV DUMP: дев $%s слил %.1f%% ($%.0f, осталось %.1f%%)", sym, dumped_pct, sell_usd, rem_pct)
            continue

        # ── ВЕТКА 2: ВЫХОД КИТА (обычный тихий EXIT или громкий MASS EXIT при 2+ за 10м) ──
        # Динамический порог: на крупных монетах от $5M не спамим мелкими продажами по $200–$500
        min_exit_usd = 1500.0 if cur_mcap >= 5_000_000.0 else (500.0 if cur_mcap >= 1_000_000.0 else 150.0)
        if sell_usd < min_exit_usd:
            continue

        exited_set = alert_meta.setdefault("exited_handles", set())
        exited_set.add(handle.lower())
        exited_usd = alert_meta.setdefault("exited_usd", {})
        exited_usd[handle] = round(float(exited_usd.get(handle) or 0.0) + sell_usd, 1)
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

        if handle.startswith("Shadow "):
            prof_url = explorer_address_url("elysium", str(ev.get("wallet") or ""))
            actor_label = html.escape(handle)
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
                f"<b>MC</b> <code>{format_usd(cur_mcap)}</code>{mult_str} · "
                f"<b>Вышли</b> <code>{exited_cnt}/{total_buyers}</code> · "
                f'<a href="{html.escape(tx_url, quote=True)}">Tx</a>'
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
                f'<a href="{html.escape(tx_url, quote=True)}">Tx</a>'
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
            logger.info("🚨 Громкий MASS EXIT: %d китов вышли из $%s за 10м (-$%.0f)", len(recent_unique), sym, recent_sum_usd)
        else:
            logger.info("🔔 Отправлен SMART EXIT алерт: @%s продал $%s на $%.0f", handle, sym, sell_usd)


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
                pair_age_min = (
                    max(0.0, (time.time() * 1000.0 - float(created_ms)) / 60_000.0)
                    if created_ms
                    else 0.0
                )
                sec_text = str(rec.get("sec_text") or "")
                saved_pool = str(rec.get("pool_address") or "")
                buys, sells, buys_pct = extract_buys_sells(best_pair, pair_age_min)
                new_mc_btn = build_live_mc_button(ca, cur_mcap, entry_mcap)
                fresh_bq = build_metrics_blockquote(
                    cur_mcap,
                    liq_usd,
                    vol_h1,
                    pc_m5,
                    pc_h1,
                    pair_age_min,
                    entry_mcap,
                    sec_text,
                    buys=buys,
                    sells=sells,
                    buys_pct=buys_pct,
                )
                # Если хоть одна карточка — фото-график и открыта вкладка Обзор, рендерим свежий PNG один раз на токен
                any_photo_overview = any(
                    _is_cached_alert_photo(tc, tm)
                    and "ХОЛДЕРЫ · ОНЧЕЙН" not in (_get_cached_alert_html(tc, tm) or "")
                    and "ПОТОК FOMO" not in (_get_cached_alert_html(tc, tm) or "")
                    for tc, tm, _ in rec["targets"]
                )
                fresh_png: bytes | None = None
                if any_photo_overview:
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
                    cached_h = _get_cached_alert_html(t_chat, t_msg_id)
                    cached_mk = _get_cached_alert_markup(t_chat, t_msg_id)
                    if (
                        cached_h
                        and "<blockquote>" in cached_h
                        and "ХОЛДЕРЫ · ОНЧЕЙН" not in cached_h
                        and "ПОТОК FOMO" not in cached_h
                    ):
                        upd_h = _replace_metrics_blockquote(cached_h, fresh_bq)
                        upd_mk = _patch_keyboard_action_row(cached_mk, ca, new_mc_btn=new_mc_btn)
                        await edit_alert_smart(
                            client,
                            cfg,
                            t_chat,
                            t_msg_id,
                            upd_h,
                            upd_mk,
                            photo_bytes=fresh_png,
                        )
                    elif cached_mk:
                        upd_mk = _patch_keyboard_action_row(cached_mk, ca, new_mc_btn=new_mc_btn)
                        if upd_mk:
                            await edit_telegram_reply_markup(client, cfg, t_chat, t_msg_id, upd_mk)

            # 2. Реплаи иксов 2x / 3x / 5x / 10x (тихие, 2 строчки Pro-терминал)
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

            sym = html.escape(str(rec.get("symbol") or (best_pair.get("baseToken") or {}).get("symbol") or "TOKEN"))
            pc_h1 = (best_pair.get("priceChange") or {}).get("h1")
            ico = _ui_emoji("combo") if top_m >= 5 else _ui_emoji("gem")
            msg_text = (
                f"{ico} <b>${sym} · ×{mult:.1f}</b>\n"
                f"<blockquote>"
                f"<b>MC</b> <code>{format_usd(entry_mcap)} → {format_usd(cur_mcap)}</code> · "
                f"<b>LIQ</b> <code>{format_usd(liq_usd)}</code> · <b>1h</b> <code>{format_pct(pc_h1)}</code>"
                f"</blockquote>"
            )
            for t_chat, t_reply_id, t_thread_id in rec["targets"]:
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
                asyncio.create_task(
                    _ALPHA_HUNTER.analyze_winner_token(
                        client, ca, str(rec.get("symbol") or "TOKEN"), cur_mcap, mult, _FOMO_DIR
                    )
                )
            logger.info("🚀 Икс-реплай отправлен: $%s %.1fx (%s -> %s)", sym, mult, format_usd(entry_mcap), format_usd(cur_mcap))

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

    # 1. Раз в 3 мин проверяем новые деплои от Winner-девов
    launches = await _ALPHA_HUNTER.poll_winner_dev_launches(client)
    for item in launches:
        new_ca = str(item["new_token_address"])
        dev_addr = str(item["dev_addr"])
        prev_sym = html.escape(str(item["prev_symbol"]))
        prev_mc = float(item["prev_mcap"])
        tx_url = explorer_tx_url("elysium", str(item["tx_hash"]))
        dev_url = html.escape(explorer_address_url("elysium", dev_addr), quote=True)
        expl_url = explorer_address_url("elysium", new_ca)
        dex_url = f"https://dexscreener.com/elysium/{new_ca}"
        fomo_url = _fomo_token_url("elysium", new_ca)

        sym_new = "NEW"
        tdata = await request_json_safe(
            client, "GET", DEX_TOKENS_URL.format(address=new_ca), timeout=8.0, max_retries=1
        )
        pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
        bp = select_best_pair(pairs, "elysium", new_ca) if isinstance(pairs, list) and pairs else None
        bq_part = ""
        if bp:
            sym_new = html.escape(str((bp.get("baseToken") or {}).get("symbol") or "NEW"))
            mc_n = bp.get("marketCap") or bp.get("fdv")
            liq_n = (bp.get("liquidity") or {}).get("usd")
            bq_part = f"\n<blockquote>{_ui_emoji('money')} <b>MC</b> {format_usd(mc_n)}  ·  <b>Liq</b> {format_usd(liq_n)}</blockquote>"

        short_dev = f"{dev_addr[:6]}..{dev_addr[-4:]}"
        prev_info = f"${prev_sym} ({format_usd(prev_mc)})" if prev_mc > 0 else f"${prev_sym}"
        text = (
            f"{_ui_emoji('combo')} <b>WINNER DEV LAUNCH · ${sym_new}</b>\n"
            f'{_ui_emoji("user")} Дев <a href="{dev_url}"><b>{short_dev}</b></a> от <b>{prev_info}</b> задеплоил новый контракт'
            f"{bq_part}\n"
            f"{_ui_emoji('ca')} <code>{html.escape(new_ca)}</code>"
        )
        gmgn_url_new = cfg.gmgn_url_template.format(chain="elysium", address=new_ca)
        markup = {
            "inline_keyboard": [
                [
                    {"text": "GMGN", "url": gmgn_url_new},
                    {"text": "FOMO", "url": fomo_url},
                    {"text": "DexScreener", "url": dex_url},
                    {"text": "Tx", "url": tx_url},
                ]
            ]
        }
        await broadcast_alert(client, cfg, "vip", text, markup)
        stats.alerts_sent += 1
        logger.info("🔥 WINNER DEV LAUNCH: дев $%s (%s) задеплоил %s", item["prev_symbol"], short_dev, new_ca)

    # 2. Раз в 10 мин доразбираем свежие ракеты из trader_stats (до 2 токенов за проход), чтобы база Shadow росла сама
    now_mono = time.monotonic()
    if now_mono - _LAST_ALPHA_SCAN_MONO < 600.0 or _TRADER_STATS is None:
        return
    _LAST_ALPHA_SCAN_MONO = now_mono

    to_analyze: list[tuple[str, str, float, float]] = []
    for item in _TRADER_STATS.recent_closed:
        ca = str(item.get("token_address") or "").lower()
        if str(item.get("chain_id") or "").lower() != "elysium" or not ca or ca in _ALPHA_HUNTER.analyzed_winners:
            continue
        pm = float(item.get("peak_mult") or 0.0)
        pk = float(item.get("peak_mcap") or 0.0)
        if pm >= 2.5 or pk >= 400_000.0:
            to_analyze.append((ca, str(item.get("symbol") or "TOKEN"), pk, pm))

    for tr in _TRADER_STATS.active_trades.values():
        ca = str(tr.get("token_address") or "").lower()
        if str(tr.get("chain_id") or "").lower() != "elysium" or not ca or ca in _ALPHA_HUNTER.analyzed_winners:
            continue
        pk = float(tr.get("peak_mcap") or 0.0)
        es = list((tr.get("entries") or {}).values())
        em = min((float(e.get("entry_mcap") or 0.0) for e in es if float(e.get("entry_mcap") or 0.0) > 0), default=0.0)
        pm = (pk / em) if em > 0 else 0.0
        if pm >= 2.5 or pk >= 400_000.0:
            to_analyze.append((ca, str(tr.get("symbol") or "TOKEN"), pk, pm))

    for ca, sym, pk, pm in to_analyze[:2]:
        asyncio.create_task(_ALPHA_HUNTER.analyze_winner_token(client, ca, sym, pk, pm, _FOMO_DIR))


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
    2) BUY от нового кита вне базы 603 ($1,000+): карточка в LIVE FEED + тихий автодобор EVM-кошелька в fomo_kols.json.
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

        if not handle or not ca or ca in IGNORED_ELYSIUM_TOKENS or fomo_radar.is_token_muted(ca):
            return

        h_low = handle.lower()
        known_trader = _FOMO_DIR.by_handle.get(h_low) if _FOMO_DIR is not None else None
        is_vip = h_low in VIP_FOMO_TRADERS
        is_muted_solo = h_low in MUTED_SOLO_TRADERS or bool(
            _GROUP_UI is not None and _GROUP_UI.is_trader_muted(handle)
        )
        if _TRADER_STATS is not None:
            t_tier = _TRADER_STATS.get_tier(handle, VIP_FOMO_TRADERS, MUTED_SOLO_TRADERS)
            if t_tier == "vip":
                is_vip = True
            elif t_tier == "muted":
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
                for t_chat, t_reply_id, t_thread_id in rec["targets"]:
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

            # Новая монета: пропускаем только VIP / наших 603+ / 5K+ фолловеров (или крупный чек >= $1K)
            followers_n = int((known_trader or {}).get("followers") or 0)
            qualifies_new = bool(
                is_vip
                or (known_trader is not None and not is_muted_solo)
                or followers_n >= 5000
                or usd_val >= 1000.0
            )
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
            liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or 0.0)
            if liq_usd < 3000.0:
                return

            fomo_radar._recent_alerts[dedupe_key] = time.monotonic()
            sym_raw = str((best_pair.get("baseToken") or {}).get("symbol") or sym_hint)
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
                else 0.0
            )
            has_lp_risk = await check_elysium_v4_lp_trap(client, ca)
            links = extract_links({}, best_pair)
            buys, sells, buys_pct = extract_buys_sells(best_pair, age_min)
            sig_tier, _ = compute_signal_score(
                combo_count=1,
                is_vip=True,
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
                f"{_ui_emoji('news')} <b>FOMO THESIS · ${symbol}</b> {_tier_badge_html(sig_tier)}",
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
            )
            chart_png = await _render_live_chart_for_pair(
                client, best_pair, age_min, entry_mcap=mcap_val, tier=sig_tier, buys_pct=buys_pct
            )
            targets = await broadcast_alert(
                client, cfg, "vip", "\n".join(head_lines), markup, photo_bytes=chart_png
            )
            if targets:
                stats.alerts_sent += 1
                fomo_radar.mark_token_activity(ca, is_mature=(age_min >= 2880.0))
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
                asyncio.create_task(
                    _bg_attach_dev_and_bundle(
                        client, cfg, targets, ca, best_pair, pairs, age_min, buys, sells, buys_pct
                    )
                )
                if known_trader is None and _FOMO_DIR is not None and cfg.fomo_api_key:
                    asyncio.create_task(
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
            liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or 0.0)
            if liq_usd < 5000.0:
                return

            fomo_radar._recent_alerts[dedupe_key] = time.monotonic()
            sym_raw = str((best_pair.get("baseToken") or {}).get("symbol") or sym_hint)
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
                else 0.0
            )
            has_lp_risk = await check_elysium_v4_lp_trap(client, ca)
            links = extract_links({}, best_pair)
            buys, sells, buys_pct = extract_buys_sells(best_pair, age_min)
            sig_tier, _ = compute_signal_score(
                combo_count=1,
                buy_usd=usd_val,
                liq_usd=liq_usd,
                mcap_val=mcap_val,
                buys_pct=buys_pct,
                has_lp_risk=has_lp_risk,
                has_socials=bool(links),
            )
            prof_url = html.escape(_fomo_profile_url(handle), quote=True)
            head_lines = [
                f"{_ui_emoji('whale')} <b>SMART BUY · ${symbol}</b> {_tier_badge_html(sig_tier)}  <i>FOMO WS</i>",
                f'{_ui_emoji("user")} <a href="{prof_url}"><b>@{html.escape(handle)}</b></a> · <b>{format_usd(usd_val)}</b> <i>(новый кит)</i>',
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
                topic_slot="feed",
                handle=handle,
            )
            chart_png = await _render_live_chart_for_pair(
                client, best_pair, age_min, entry_mcap=mcap_val, tier=sig_tier, buys_pct=buys_pct
            )
            targets = await broadcast_alert(
                client, cfg, "feed", "\n".join(head_lines), markup, photo_bytes=chart_png
            )
            if targets:
                stats.alerts_sent += 1
                buyers_map = fomo_radar.token_buyers.setdefault(ca, {})
                buyers_map[handle] = buyers_map.get(handle, 0.0) + usd_val
                fomo_radar.mark_token_activity(ca, is_mature=(age_min >= 2880.0))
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
                asyncio.create_task(
                    _bg_attach_dev_and_bundle(
                        client, cfg, targets, ca, best_pair, pairs, age_min, buys, sells, buys_pct
                    )
                )
                # Тихо добираем верифицированный EVM-кошелёк нового кита в fomo_kols.json (под дневным лимитом!)
                if _FOMO_DIR is not None and cfg.fomo_api_key:
                    asyncio.create_task(
                        _FOMO_DIR.fetch_token_fomo_holders(
                            client, ca, cfg.fomo_api_key, limit=10, is_auto=True, radar=fomo_radar
                        )
                    )
                logger.info("⚡ Новый кит FOMO WS: @%s -> $%s ($%.0f)", handle, sym_raw, usd_val)
    except Exception as exc:
        logger.debug("Ошибка обработки события FOMO WS: %s", exc)


def format_daily_digest_html(digest: dict[str, Any]) -> str:
    """Формирует честный ежедневный дайджест строго по сигналам, вышедшим в группу за 24ч."""
    date_str = datetime.now(timezone.utc).strftime("%d.%m.%Y")
    total = int(digest.get("total_tokens") or 0)
    green = int(digest.get("green_count") or 0)
    rugs = int(digest.get("rugs") or 0)
    avg_peak = float(digest.get("avg_peak_mult") or 0.0)
    best = digest.get("best_runner")

    bq_lines = [
        f"{_ui_emoji('fomo')} <b>24h:</b> {total} сигналов  ·  <b>В плюсе:</b> {green}  ·  <b>Рагов/сливов:</b> {rugs}"
    ]
    if total > 0 and isinstance(best, dict):
        b_sym = html.escape(str(best.get("symbol") or "TOKEN"))
        b_mult = float(best.get("peak_mult") or 0.0)
        bq_lines.append(
            f"{_ui_emoji('gem')} <b>Лучший:</b> ${b_sym} ×{b_mult:.1f}  ·  <b>Средний пик:</b> ×{avg_peak:.1f}"
        )

    lines = [
        f"{_ui_emoji('combo')} <b>FOMO DIGEST · {date_str}</b>",
        "",
        "<blockquote>" + "\n".join(bq_lines) + "</blockquote>",
    ]

    runners = digest.get("top_runners") or []
    if runners:
        lines.append(f"{_ui_emoji('gem')} <b>Итоги по монетам (пик от сигнала):</b>")
        for i, item in enumerate(runners, 1):
            sym = html.escape(str(item.get("symbol") or "TOKEN"))
            ch = str(item.get("chain_id") or "elysium")
            addr = str(item.get("token_address") or "")
            pm = float(item.get("peak_mult") or 0.0)
            em = float(item.get("entry_mcap") or 0.0)
            pk = float(item.get("peak_mcap") or 0.0)
            lm = float(item.get("last_mcap") or 0.0)
            buyers = [str(b) for b in (item.get("buyers") or [])[:2]]
            b_str = f" · {', '.join(f'@{html.escape(b)}' for b in buyers)}" if buyers else ""
            now_str = f", сейчас {format_usd(lm)}" if lm > 0 and abs(lm - pk) / max(pk, 1.0) >= 0.08 else ""
            rug_tag = f" {_ui_emoji('alert')}раг" if item.get("is_rug") else ""
            f_url = html.escape(_fomo_token_url(ch, addr), quote=True)
            d_url = html.escape(f"https://dexscreener.com/{ch}/{addr}", quote=True)
            lines.append(
                f'{i}. <b>${sym}</b> · <b>×{pm:.1f}</b> ({format_usd(em)} → {format_usd(pk)}{now_str}){rug_tag}{b_str} '
                f'[<a href="{f_url}">FOMO</a> · <a href="{d_url}">Dex</a>]'
            )
    else:
        lines.append("<i>За 24ч сигналов в группе пока не было.</i>")

    snipers = digest.get("top_snipers") or []
    if snipers:
        lines.extend(["", f"{_ui_emoji('vip')} <b>Топ-5 трейдеров:</b>"])
        for i, t in enumerate(snipers, 1):
            p_url = html.escape(_fomo_profile_url(t["handle"]), quote=True)
            rugs_t = int(t.get("rugs") or 0)
            lines.append(
                f'{i}. <a href="{p_url}"><b>@{html.escape(t["handle"])}</b></a> · '
                f'<b>avg ×{t["avg_mult"]:.1f}</b> ({t["n"]} сд. · {rugs_t} раг.)'
            )

    muted = digest.get("auto_muted") or []
    if muted:
        m_str = ", ".join(f'@{html.escape(t["handle"])}' for t in muted)
        lines.extend(["", f"{_ui_emoji('mute')} <b>Авто-мут:</b> {m_str}"])

    return "\n".join(lines)


async def poll_once(
    client: httpx.AsyncClient,
    cfg: Config,
    store: SeenTokensStore,
    session_checked_cache: dict[str, float],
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
                    asyncio.create_task(
                        _FOMO_DIR.refresh_leaderboard_from_fomo_api(
                            client, cfg.fomo_api_key, min_pnl_usd=5000.0
                        )
                    )
        except Exception as exc:
            logger.warning("Ошибка в цикле FOMO-радара: %s", exc)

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
            logger.debug("Ошибка авто-оценки статистики / дайджеста: %s", exc)


async def telegram_commands_loop(
    client: httpx.AsyncClient,
    cfg: Config,
    store: SeenTokensStore,
    stats: BotRuntimeStats,
    stop_event: asyncio.Event,
) -> None:
    """
    Позволяет управлять ботом и проверять его работу удалённо с телефона прямо в Telegram:
    /status, /chains, /ai, /pause, /resume, /help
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
                {"command": "setup_group", "description": "Подключить закрытую группу с ветками (Topics)"},
                {"command": "setref", "description": "Задать реферальный код FOMO (/setref код)"},
                {"command": "setemoji", "description": "Настроить премиум-эмодзи бота (/setemoji)"},
                {"command": "dm", "description": "Дублировать алерты в личку (/dm on|off)"},
                {"command": "addfomo", "description": "Добавить чела с FOMO (/addfomo realred)"},
                {"command": "fomo", "description": "Радар FOMO-кошельков (/fomo on или /fomo off)"},
                {"command": "chains", "description": "Посмотреть или изменить сети (/chains elysium,solana)"},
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
                await asyncio.sleep(5.0)
                continue

            data = resp.json()
            for upd in data.get("result") or []:
                offset = max(offset, int(upd["update_id"]) + 1)
                if upd.get("callback_query"):
                    asyncio.create_task(handle_callback_query(client, cfg, upd["callback_query"]))
                    continue
                msg = upd.get("message") or {}
                chat_id = str((msg.get("chat") or {}).get("id") or "")
                from_user_id = str((msg.get("from") or {}).get("id") or "")
                thread_id_raw = msg.get("message_thread_id")
                thread_id = int(thread_id_raw) if thread_id_raw else None
                text = str(msg.get("text") or "").strip()

                is_owner = (from_user_id == cfg.telegram_chat_id) or (chat_id == cfg.telegram_chat_id)
                is_private_group = bool(_GROUP_UI and _GROUP_UI.group_chat_id and chat_id == _GROUP_UI.group_chat_id)
                is_check_topic = bool(is_private_group and _GROUP_UI and thread_id and thread_id == _GROUP_UI.topics.get("check"))

                # В ветке Чекер (или в личке владельца) достаточно просто кинуть голый контракт 0x... без команды /check!
                if not text.startswith("/"):
                    if is_check_topic or (is_owner and chat_id == cfg.telegram_chat_id):
                        ca_match = re.search(r"\b(0x[0-9a-fA-F]{40})\b", text)
                        if ca_match:
                            target_ca = ca_match.group(1)
                            msg_id = int(msg.get("message_id") or 0) or None
                            asyncio.create_task(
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
                    fomo_sol_cnt = len(_FOMO_DIR.by_solana) if _FOMO_DIR else 0
                    fomo_state = f"ВКЛ {_ui_emoji('whale')}" if cfg.enable_fomo_radar else "ВЫКЛ"
                    grp_state = (
                        f"ПОДКЛЮЧЕНА ({len(_GROUP_UI.topics)} веток) | DM: {'ВКЛ' if _GROUP_UI.send_to_dm else 'ВЫКЛ'}"
                        if (_GROUP_UI and _GROUP_UI.group_chat_id)
                        else "не подключена (добавь бота в группу и напиши /setup_group)"
                    )
                    ref_state = f"<code>?r={html.escape(_GROUP_UI.fomo_ref)}</code>" if (_GROUP_UI and _GROUP_UI.fomo_ref) else "не задан (/setref)"
                    emoji_cnt = len(_GROUP_UI.custom_emojis) if _GROUP_UI else 0
                    reply = (
                        f"{_ui_emoji('fomo')} <b>Статус скринера:</b> {state_str}\n"
                        f"{_ui_emoji('time')} <b>Аптайм:</b> {format_uptime(time.time() - stats.started_at)}\n"
                        f"{_ui_emoji('net')} <b>Сети:</b> <code>{', '.join(sorted(cfg.chains))}</code>\n"
                        f"{_ui_emoji('gem')} <b>FOMO Радар:</b> {fomo_state} ({fomo_cnt} топов: {fomo_evm_cnt} EVM / {fomo_sol_cnt} SOL)\n"
                        f"{_ui_emoji('shield')} <b>Закрытая группа:</b> {grp_state}\n"
                        f"{_ui_emoji('link')} <b>FOMO рефка:</b> {ref_state} | {_ui_emoji('star')} <b>Премиум-эмодзи:</b> {emoji_cnt}\n"
                        f"{_ui_emoji('brain')} <b>AI-сводка:</b> {ai_str}\n"
                        f"{_ui_emoji('news')} <b>Последняя модель:</b> <code>{html.escape(stats.last_model_used)}</code>\n\n"
                        f"{_ui_emoji('check')} <b>Фильтры:</b>\n"
                        f"• Возраст: до {cfg.max_age_minutes:.0f} мин | Мин. FOMO buy: ${cfg.min_fomo_buy_usd:.0f}\n"
                        f"• Liq: от ${cfg.min_liquidity_usd:,.0f}\n"
                        f"• MCap: ${cfg.min_mcap_usd:,.0f} – ${cfg.max_mcap_usd:,.0f}\n"
                        f"• Импульс 1h: &gt; {cfg.min_price_change_h1:.0f}%\n\n"
                        f"{_ui_emoji('money')} <b>Статистика сессии:</b>\n"
                        f"• Циклов опроса: {stats.cycles}\n"
                        f"• Проверено новых пар: {stats.tokens_evaluated}\n"
                        f"• Отправлено алертов: {stats.alerts_sent} (всего в базе: {len(store._sent)})"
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
                            "4. Напиши прямо в той группе команду <code>/setup_group</code> — бот сам создаст 4 ветки и привяжет группу!",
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
                    valid_slots = ("combo", "vip", "feed", "check")
                    if chat_id == cfg.telegram_chat_id or slot not in valid_slots or not thread_id:
                        await send_telegram_message(
                            client,
                            cfg,
                            "🔗 Зайди внутрь нужной ветки твоей группы и напиши одну из команд:\n"
                            "• <code>/bind combo</code> — привязать ветку для FOMO КОМБО\n"
                            "• <code>/bind vip</code> — привязать ветку для VIP Smart Money\n"
                            "• <code>/bind feed</code> — привязать ветку для Общего потока\n"
                            "• <code>/bind check</code> — привязать ветку для /check",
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
                        cur = f"<code>{_GROUP_UI.fomo_ref}</code>" if _GROUP_UI.fomo_ref else "не задан"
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
                            await post_and_pin_digest(client, cfg, digest_data)
                            _TRADER_STATS.mark_digest_sent()
                            await _TRADER_STATS.sync_to_github(client)
                        else:
                            date_str = datetime.now(timezone.utc).strftime("%d.%m.%Y")
                            snap = dict(digest_data)
                            snap["date_str"] = date_str
                            if _FOMO_RADAR is not None:
                                _FOMO_RADAR.last_digest_snapshot = snap
                                _FOMO_RADAR.save_state()
                            png_b = render_digest_card_png(
                                date_str=date_str,
                                digest=snap,
                                fomo_flow_24h=float(snap.get("fomo_flow_24h") or 0.0),
                                active_whales_24h=int(snap.get("active_whales_24h") or 0),
                                shadow_count=len(_ALPHA_HUNTER.shadow_wallets) if _ALPHA_HUNTER else 0,
                                devs_count=len(_ALPHA_HUNTER.winner_devs) if _ALPHA_HUNTER else 0,
                            )
                            cap = format_digest_tab_caption("coins", snap, _ALPHA_HUNTER)
                            mk = build_digest_keyboard("coins")
                            mid = await send_telegram_photo(
                                client,
                                cfg,
                                png_b,
                                cap,
                                reply_markup=mk,
                                chat_id=chat_id,
                                message_thread_id=thread_id,
                            )
                            if mid:
                                _cache_alert_html(chat_id, mid, cap, mk, is_photo=True)
                            else:
                                await send_telegram_message(client, cfg, cap, reply_markup=mk, chat_id=chat_id, message_thread_id=thread_id)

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
                        for i, t in enumerate(top_snipers, 1):
                            vip_m = f" {_ui_emoji('star')}" if t["wr2"] >= 0.30 else ""
                            out_lines.append(
                                f'{i}. <a href="{html.escape(_fomo_profile_url(t["handle"]), quote=True)}"><b>@{html.escape(t["handle"])}</b></a>{vip_m} — '
                                f'<b>WR {t["wr2"]*100:.0f}%</b> ({t["w2"]}/{t["n"]}) • 3x: {t["w3"]} • avg {t["avg_mult"]:.1f}x • чек {format_usd(t["avg_usd"])}'
                            )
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
                            n = int(rec["total_calls"])
                            w2 = int(rec["wins_2x"])
                            w3 = int(rec["wins_3x"])
                            rugs = int(rec.get("rugs") or 0)
                            avg_m = float(rec["sum_peak_mult"]) / n if n else 0.0
                            avg_u = float(rec["sum_buy_usd"]) / n if n else 0.0
                            tier = _TRADER_STATS.get_tier(rec["handle"], VIP_FOMO_TRADERS, MUTED_SOLO_TRADERS)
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
                                f"• Винрейт 2x+: <b>{w2/n*100:.0f}%</b> ({w2}/{n})\n"
                                f"• Дали 3x+: <b>{w3}</b> ({w3/n*100:.0f}%)\n"
                                f"• Средний пик: <b>{avg_m:.1f}x</b> | Средний чек: <b>{format_usd(avg_u)}</b>\n"
                                f"• Рагов (Liq &lt;$500): <b>{rugs}</b>",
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
                            client, arg, cfg.fomo_api_key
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
                            f"{_ui_emoji('check')} Кинь контракт токена (в ветке Чекер можно даже без /check):\n"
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
                        asyncio.create_task(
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
                            f"🌐 Сейчас отслеживаются: <code>{', '.join(sorted(cfg.chains))}</code>\n"
                            f"Чтобы изменить с телефона, отправь:\n<code>/chains elysium,solana,base</code>",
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
                            "📱 <b>Управление ботом (Админ):</b>\n\n"
                            "/status — статус бота, группы, рефки и статистики\n"
                            "/top — топ-10 FOMO-трейдеров по реальному винрейту\n"
                            "/stats &lt;ник&gt; — подробная статистика трейдера\n"
                            "/check &lt;CA&gt; — ончейн <b>launch-check</b> + кто из FOMO внутри\n"
                            "/setup_group — подключить закрытую группу с 4 ветками (Topics)\n"
                            "/setref &lt;код&gt; — привязать свою рефку FOMO ко всем ссылкам\n"
                            "/setemoji — настроить кастомные премиум-эмодзи бота\n"
                            "/dm on|off — дублировать алерты в личку или слать только в группу\n"
                            "/addfomo &lt;ник/URL&gt; — добавить трейдера с FOMO под прицел\n"
                            "/fomo on|off — вкл/выкл живой FOMO-радар\n"
                            "/chains — текущие сети (<code>/chains elysium,solana</code>)\n"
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
            logger.debug("Ошибка в цикле Telegram getUpdates: %s", exc)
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
    global _FOMO_DIR, _FOMO_RADAR, _ALPHA_HUNTER, _TRADER_STATS, _GROUP_UI
    try:
        cfg = Config.from_env()
        cfg.validate()
    except Exception as exc:
        logger.critical("Ошибка конфигурации: %s", exc)
        sys.exit(1)

    store = SeenTokensStore(cfg.seen_tokens_file)
    stats = BotRuntimeStats()
    session_checked_cache: dict[str, float] = {}
    _FOMO_DIR = FomoDirectory(cfg.fomo_kols_file)
    _TRADER_STATS = TraderStatsEngine(cfg.trader_stats_file)
    _GROUP_UI = GroupUIConfig(cfg.group_config_file)
    _ALPHA_HUNTER = AlphaHunter(cfg.alpha_wallets_file)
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
        "Старт скринера DexScreener | Сети: %s | Интервал: %d сек | AI: %s (primary=%s, fallback=%s) | В базе: %d",
        ", ".join(sorted(cfg.chains)),
        cfg.poll_interval_seconds,
        "ВКЛ" if cfg.enable_ai_audit else "ВЫКЛ",
        cfg.openai_model,
        cfg.openai_fallback_model,
        len(store._sent),
    )

    health_server = await start_health_server(cfg.health_port, stats)

    limits = httpx.Limits(max_keepalive_connections=15, max_connections=30)
    async with httpx.AsyncClient(
        limits=limits,
        headers={"Accept": "application/json", "User-Agent": "DexScreenerElysiumBot/2.0"},
    ) as client:
        tg_task = asyncio.create_task(
            telegram_commands_loop(client, cfg, store, stats, stop_event)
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
                    await poll_once(client, cfg, store, session_checked_cache, stats, fomo_radar)
                except Exception as exc:
                    logger.exception("Непредвиденная ошибка в цикле опроса: %s", exc)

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
            await asyncio.gather(tg_task, ws_task, return_exceptions=True)
            if health_server:
                health_server.close()
                await health_server.wait_closed()

    logger.info("Скринер корректно остановлен.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass

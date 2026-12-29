from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import html
import json
import logging
import re
import time
from typing import Any

import httpx

from config import Config
from formatting_ui import _parse_retry_after, _trim_caption_html, _visible_html_len
from web_intel import _redact_secrets, request_json_safe

logger = logging.getLogger("hex-oracle")

_ALERT_HTML_CACHE: dict[tuple[str, int], str] = {}
_ALERT_RENDERED_TEXT_CACHE: dict[tuple[str, int], str] = {}
_ALERT_TAB_CACHE: dict[tuple[str, int], str] = {}
_ALERT_MARKUP_CACHE: dict[tuple[str, int], dict[str, Any]] = {}
_ALERT_IS_PHOTO_CACHE: dict[tuple[str, int], bool] = {}
_ALERT_META_CACHE: dict[tuple[str, int], dict[str, Any]] = {}
_DEAD_MSG_IDS: dict[tuple[str, int], float] = {}
_MSG_LOCKS: dict[tuple[str, int], asyncio.Lock] = {}
_TOKEN_LOCKS: dict[str, asyncio.Lock] = {}
_FOMO_RADAR: Any = None


def mark_dead_message(chat_id: str, message_id: int) -> None:
    """Remembers deleted/missing Telegram messages so edit loops stop hitting HTTP 400."""
    key = (str(chat_id), int(message_id))
    _DEAD_MSG_IDS[key] = time.time()
    _ALERT_RENDERED_TEXT_CACHE.pop(key, None)
    _ALERT_MARKUP_CACHE.pop(key, None)
    if len(_DEAD_MSG_IDS) > 500:
        oldest = sorted(_DEAD_MSG_IDS.items(), key=lambda kv: kv[1])[:100]
        for ok_k, _ in oldest:
            _DEAD_MSG_IDS.pop(ok_k, None)


def is_dead_message(chat_id: str, message_id: int) -> bool:
    return (str(chat_id), int(message_id)) in _DEAD_MSG_IDS

_PRIORITY_ALERT_MARKERS: tuple[str, ...] = (
    "APEX ·",
    "CROWD TOP",
    "REPEAT INSIDER FUNDER",
    "LIQ MAGNET",
    "$250K LOADED",
    "$250.0K LOADED",
)


def bind_fomo_radar(radar: Any) -> None:
    """Binds ElysiumFomoRadar instance without circular imports."""
    global _FOMO_RADAR
    _FOMO_RADAR = radar


def is_quiet_hours_msk(now_utc: datetime | None = None) -> bool:
    """Returns True during 02:00-08:00 MSK (23:00-05:00 UTC)."""
    dt = now_utc or datetime.now(timezone.utc)
    return dt.hour >= 23 or dt.hour < 5


def _is_priority_alert_text(text: str) -> bool:
    plain = html.unescape(re.sub(r"<[^>]+>", "", str(text or "")))
    return any(m in plain for m in _PRIORITY_ALERT_MARKERS)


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


def _get_token_lock(token_key: str) -> asyncio.Lock:
    """Returns a per-token asyncio.Lock to prevent concurrent WS burst duplicates."""
    k = str(token_key or "").lower()
    lock = _TOKEN_LOCKS.get(k)
    if lock is None:
        if len(_TOKEN_LOCKS) > 600:
            for old_k in list(_TOKEN_LOCKS.keys())[:250]:
                old_l = _TOKEN_LOCKS.get(old_k)
                if old_l and not old_l.locked():
                    _TOKEN_LOCKS.pop(old_k, None)
        lock = asyncio.Lock()
        _TOKEN_LOCKS[k] = lock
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
    if isinstance(meta, dict) or isinstance(reply_markup, dict):
        cur_meta = dict(_ALERT_META_CACHE.get(key) or {})
        if isinstance(meta, dict):
            cur_meta.update(meta)
        if isinstance(reply_markup, dict) and not cur_meta.get("dossier_handle"):
            for _row in (reply_markup.get("inline_keyboard") or []):
                for _btn in _row:
                    _cb = str((_btn or {}).get("callback_data") or "")
                    if _cb.lower().startswith("dos:") and _cb[4:].strip():
                        cur_meta["dossier_handle"] = _cb[4:].strip().lower().lstrip("@")
                        break
                if cur_meta.get("dossier_handle"):
                    break
        if cur_meta:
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
    """Определяет текущую открытую вкладку карточки: 'overview' | 'holders'."""
    key = (str(chat_id), int(message_id))
    cached_tab = _ALERT_TAB_CACHE.get(key)
    if cached_tab in ("overview", "holders", "dossier"):
        return cached_tab
    mk = markup if isinstance(markup, dict) else _get_cached_alert_markup(chat_id, message_id)
    if isinstance(mk, dict):
        kb = mk.get("inline_keyboard") or []
        if len(kb) >= 2 and len(kb[1]) >= 2:
            cb1 = str((kb[1][1] or {}).get("callback_data") or "")
            if cb1.startswith("ref:") or cb1.startswith("flw:"):
                return "holders"
            if cb1.startswith("hld:"):
                return "overview"
    h = html_text if html_text is not None else (_get_cached_alert_html(chat_id, message_id) or "")
    if "<b>ХОЛДЕРЫ" in h or "<b>HOLDERS" in h:
        return "holders"
    return "overview"


async def send_telegram_message(
    client: httpx.AsyncClient,
    cfg: Config,
    text: str,
    reply_markup: dict[str, Any] | None = None,
    chat_id: str | None = None,
    reply_to_message_id: int | None = None,
    message_thread_id: int | None = None,
    disable_notification: bool = False,
    priority_sound: bool = False,
) -> int | None:
    """Отправляет HTML-сообщение в Telegram (поддерживает Topics, <tg-emoji> и Quiet Hours 02:00-08:00 MSK)."""
    if not disable_notification and is_quiet_hours_msk() and not (priority_sound or _is_priority_alert_text(text)):
        disable_notification = True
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
        mid = int((resp.get("result") or {}).get("message_id") or 1)
        _record_sent_msg(str(payload["chat_id"]), message_thread_id, mid, "text")
        return mid
    return None


_RECENT_SENT_MSGS: list[dict[str, Any]] = []


def _record_sent_msg(chat_id: str, thread_id: int | None, msg_id: int, kind: str = "text") -> None:
    if int(msg_id or 0) <= 1 or not str(chat_id or "").strip():
        return
    _RECENT_SENT_MSGS.append(
        {
            "ts": int(time.time()),
            "chat_id": str(chat_id),
            "thread_id": int(thread_id) if thread_id else 0,
            "msg_id": int(msg_id),
            "kind": str(kind or "text"),
        }
    )
    if len(_RECENT_SENT_MSGS) > 120:
        del _RECENT_SENT_MSGS[:-100]


def export_recent_sent_msgs() -> list[dict[str, Any]]:
    now_i = int(time.time())
    return [m for m in _RECENT_SENT_MSGS if (now_i - int(m.get("ts") or 0)) <= 48 * 3600][-100:]


async def delete_telegram_message(
    client: httpx.AsyncClient,
    cfg: Config,
    chat_id: str,
    message_id: int,
) -> bool:
    """Тихо удаляет сообщение бота (в пределах 48ч, fail-safe при already-deleted / >48h)."""
    if not chat_id or int(message_id or 0) <= 1:
        return False
    url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/deleteMessage"
    resp = await request_json_safe(
        client,
        "POST",
        url,
        json_body={"chat_id": str(chat_id), "message_id": int(message_id)},
        timeout=8.0,
        max_retries=0,
    )
    return bool(resp and resp.get("ok"))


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


async def send_telegram_photo(
    client: httpx.AsyncClient,
    cfg: Config,
    photo_bytes: bytes,
    caption: str,
    reply_markup: dict[str, Any] | None = None,
    chat_id: str | None = None,
    message_thread_id: int | None = None,
    disable_notification: bool = False,
    priority_sound: bool = False,
) -> int | None:
    """Отправляет PNG-график/инфографику с HTML-подписью и инлайн-кнопками (с ретраями 429/5xx и Quiet Hours)."""
    if not disable_notification and is_quiet_hours_msk() and not (priority_sound or _is_priority_alert_text(caption)):
        disable_notification = True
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
                retry_after = _parse_retry_after(r.headers.get("Retry-After"), 3.0 * attempt, 25.0)
                logger.warning("sendPhoto 429 rate-limit, пауза %.1fс (попытка %d/3)", retry_after, attempt)
                await asyncio.sleep(retry_after)
                continue
            if r.status_code >= 500:
                logger.warning("sendPhoto HTTP %d (попытка %d/3)", r.status_code, attempt)
                await asyncio.sleep(2.0 * attempt)
                continue
            res = r.json() if r.status_code == 200 else None
            if isinstance(res, dict) and res.get("ok"):
                mid = int((res.get("result") or {}).get("message_id") or 1)
                _record_sent_msg(str(data["chat_id"]), message_thread_id, mid, "photo")
                return mid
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


async def send_telegram_document(
    client: httpx.AsyncClient,
    cfg: Config,
    doc_bytes: bytes,
    filename: str,
    caption: str = "",
    chat_id: str | None = None,
    disable_notification: bool = True,
) -> int | None:
    """Отправляет файл из памяти (bytes) в Telegram sendDocument — для приватного CSV строго в DM владельца."""
    url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/sendDocument"
    data: dict[str, Any] = {"chat_id": str(chat_id or cfg.telegram_chat_id), "parse_mode": "HTML"}
    if caption:
        data["caption"] = _trim_caption_html(caption)
    if disable_notification:
        data["disable_notification"] = "true"
    for attempt in range(1, 4):
        try:
            r = await client.post(
                url,
                data=data,
                files={"document": (filename, doc_bytes, "text/csv")},
                timeout=20.0,
            )
            if r.status_code == 429:
                retry_after = _parse_retry_after(r.headers.get("Retry-After"), 3.0 * attempt, 25.0)
                await asyncio.sleep(retry_after)
                continue
            if r.status_code >= 500:
                await asyncio.sleep(2.0 * attempt)
                continue
            res = r.json() if r.status_code == 200 else None
            if isinstance(res, dict) and res.get("ok"):
                return int((res.get("result") or {}).get("message_id") or 1)
            logger.warning("sendDocument HTTP %s: %s", r.status_code, _redact_secrets(r.text[:200]))
            return None
        except httpx.TimeoutException:
            if attempt < 3:
                await asyncio.sleep(1.5 * attempt)
        except Exception as exc:
            logger.warning("sendDocument error: %s", _redact_secrets(exc))
            return None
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
    if is_dead_message(chat_id, message_id):
        return False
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
    if isinstance(resp, dict) and resp.get("not_found"):
        mark_dead_message(chat_id, message_id)
        return False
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
    if is_dead_message(chat_id, message_id):
        return "abort"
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
                retry_after = _parse_retry_after(r.headers.get("Retry-After"), 3.0 * attempt, 20.0)
                logger.warning("editMessageMedia 429, пауза %.1fс", retry_after)
                await asyncio.sleep(retry_after)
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
                if any(k in low_txt for k in ("message to edit not found", "message_id_invalid", "chat not found")):
                    mark_dead_message(chat_id, message_id)
                    logger.debug("editMessageMedia 400 message missing (%s:%s)", chat_id, message_id)
                    return "abort"
                logger.warning("editMessageMedia HTTP 400: %s", _redact_secrets(r.text[:200]))
                if any(k in low_txt for k in ("parse entities", "caption is too long")):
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
    if is_dead_message(chat_id, message_id):
        return False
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
    if is_dead_message(chat_id, message_id):
        return False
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
    if isinstance(resp, dict) and resp.get("not_found"):
        mark_dead_message(chat_id, message_id)
        return False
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
    if is_dead_message(chat_id, message_id):
        return False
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
    if isinstance(resp, dict) and resp.get("not_found"):
        mark_dead_message(chat_id, message_id)
        return False
    ok = bool(resp and resp.get("ok"))
    if ok:
        _cache_alert_html(chat_id, message_id, None, reply_markup)
    return ok

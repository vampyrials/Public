from __future__ import annotations

import asyncio
import base64
import html
import json
import logging
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

logger = logging.getLogger("dexscreener-bot")

_BOT_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")

# Дефолтные fallback-эмодзи (автоматически показываются, если Premium истёк или выбран /setemoji reset)
DEFAULT_EMOJI_FALLBACKS: dict[str, str] = {
    "combo": "🔥",
    "vip": "👑",
    "whale": "💰",
    "gem": "♦️",
    "alert": "🔔",
    "check": "🔍",
    "brain": "⚙️",
    "fomo": "📣",
    "user": "👤",
    "shield": "🛡",
    "ok": "✅",
    "money": "💸",
    "time": "⏰",
    "link": "📎",
    "ca": "🔖",
    "net": "🌐",
    "mute": "🔇",
    "bank": "💳",
    "star": "⭐️",
    "news": "📰",
    "cross": "❌",
}

# Встроенный сет: 100% Telegram Android Icons (t.me/addemoji/TgAndroidIcons, адаптивные монохромные иконки)
DARK_RED_PRESET_EMOJIS: dict[str, dict[str, str]] = {
    "combo": {"id": "5935795874251674052", "fallback": "⚡️"},
    "vip": {"id": "5807868868886009920", "fallback": "👑"},
    "whale": {"id": "5992430854909989581", "fallback": "🪙"},
    "gem": {"id": "6006074913742396956", "fallback": "💎"},
    "alert": {"id": "5881702736843511327", "fallback": "⚠️"},
    "check": {"id": "5874960879434338403", "fallback": "🔎"},
    "brain": {"id": "5931415565955503486", "fallback": "🤖"},
    "fomo": {"id": "5771695636411847302", "fallback": "📢"},
    "user": {"id": "5879770735999717115", "fallback": "👤"},
    "shield": {"id": "5926783847453692661", "fallback": "🛡"},
    "ok": {"id": "5776375003280838798", "fallback": "✅"},
    "money": {"id": "5987880246865565644", "fallback": "💰"},
    "time": {"id": "5960751816084820359", "fallback": "⏲"},
    "link": {"id": "5877465816030515018", "fallback": "🔗"},
    "ca": {"id": "5843862283964390528", "fallback": "🔖"},
    "net": {"id": "5879585266426973039", "fallback": "🌐"},
    "mute": {"id": "5890838600433536921", "fallback": "🔇"},
    "bank": {"id": "5967389567781703494", "fallback": "💼"},
    "star": {"id": "5956561749070057536", "fallback": "⭐️"},
    "news": {"id": "5994378914636500516", "fallback": "📈"},
    "cross": {"id": "5778527486270770928", "fallback": "❌"},
}


def _copy_preset_emojis() -> dict[str, dict[str, str]]:
    return {k: dict(v) for k, v in DARK_RED_PRESET_EMOJIS.items()}


def _redact_bot_token(text: str, bot_token: str = "") -> str:
    out = _BOT_TOKEN_RE.sub("bot<REDACTED>", str(text or ""))
    if bot_token:
        out = out.replace(bot_token, "<REDACTED>")
    return out


class GroupUIConfig:
    """
    Управляет настройками закрытой Telegram-группы с ветками (Topics),
    реферальным кодом FOMO и кастомными премиум-эмодзи (Bot API 9.4+).
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.group_chat_id: str = ""
        self.topics: dict[str, int] = {}  # combo, vip, feed
        self.send_to_dm: bool = True
        self.fomo_ref: str = ""
        self.use_preset_emojis: bool = False
        self.custom_emojis: dict[str, dict[str, str]] = {}
        self.muted_traders: set[str] = set()
        self.last_digest_pin_msg_id: int = 0
        self.live_traders_msg_id: int = 0
        self._sync_lock: asyncio.Lock | None = None
        self._topic_locks: dict[int, asyncio.Lock] = {}
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.group_chat_id = str(raw.get("group_chat_id") or "")
                self.topics = {
                    str(k): int(v) for k, v in (raw.get("topics") or {}).items() if v
                }
                self.send_to_dm = bool(raw.get("send_to_dm", True))
                self.fomo_ref = str(raw.get("fomo_ref") or "").strip()

                raw_use_preset = raw.get("use_preset_emojis")
                has_custom_key = "custom_emojis" in raw
                loaded_emojis = raw.get("custom_emojis")
                if raw_use_preset is False or (
                    has_custom_key and isinstance(loaded_emojis, dict) and len(loaded_emojis) == 0
                ):
                    self.use_preset_emojis = False
                    self.custom_emojis = {}
                elif isinstance(loaded_emojis, dict) and loaded_emojis:
                    self.use_preset_emojis = True
                    merged = _copy_preset_emojis()
                    for slot, entry in loaded_emojis.items():
                        if isinstance(entry, dict):
                            merged[str(slot)] = dict(entry)
                    self.custom_emojis = merged
                else:
                    self.use_preset_emojis = True
                    self.custom_emojis = _copy_preset_emojis()

                self.muted_traders = {
                    str(h).strip().lower().lstrip("@")
                    for h in (raw.get("muted_traders") or [])
                    if str(h).strip()
                }
                self.last_digest_pin_msg_id = int(raw.get("last_digest_pin_msg_id") or 0)
                self.live_traders_msg_id = int(raw.get("live_traders_msg_id") or 0)
        except Exception as exc:
            logger.warning("Не удалось прочитать %s: %s", self.path, exc)

    def save(self) -> None:
        try:
            self.use_preset_emojis = bool(self.custom_emojis)
            tmp = self.path.with_suffix(".tmp")
            payload = {
                "group_chat_id": self.group_chat_id,
                "topics": self.topics,
                "send_to_dm": self.send_to_dm,
                "fomo_ref": self.fomo_ref,
                "use_preset_emojis": self.use_preset_emojis,
                "custom_emojis": self.custom_emojis,
                "muted_traders": sorted(self.muted_traders),
                "last_digest_pin_msg_id": self.last_digest_pin_msg_id,
                "live_traders_msg_id": self.live_traders_msg_id,
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except Exception as exc:
            logger.error("Ошибка сохранения %s: %s", self.path, exc)

    def reset_custom_emojis(self) -> None:
        """Явно сбрасывает кастомные эмодзи на стандартные (переживает рестарт)."""
        self.custom_emojis = {}
        self.use_preset_emojis = False
        self.save()

    def is_trader_muted(self, handle: str) -> bool:
        return handle.strip().lower().lstrip("@") in self.muted_traders

    def toggle_mute_trader(self, handle: str) -> bool:
        h = handle.strip().lower().lstrip("@")
        if not h:
            return False
        if h in self.muted_traders:
            self.muted_traders.discard(h)
            self.save()
            return False
        self.muted_traders.add(h)
        self.save()
        return True

    def _repo_rel_path(self) -> str:
        base_dir = Path(__file__).resolve().parent
        try:
            return self.path.resolve().relative_to(base_dir).as_posix()
        except Exception:
            return self.path.name

    async def sync_to_github(self, client: httpx.AsyncClient) -> bool:
        """Мгновенно сохраняет group_config.json в GitHub с защитой от гонок (Lock + retry на 409)."""
        token = (os.getenv("GH_PAT") or os.getenv("GITHUB_TOKEN") or "").strip()
        repo = os.getenv("GITHUB_REPOSITORY", "vampyrials/Public").strip()
        if not token or not repo or not self.path.exists():
            return False
        if self._sync_lock is None:
            self._sync_lock = asyncio.Lock()

        rel_path = self._repo_rel_path()
        url = f"https://api.github.com/repos/{repo}/contents/{rel_path}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        }
        async with self._sync_lock:
            for attempt in range(2):
                try:
                    sha: str | None = None
                    gr = await client.get(url, headers=headers, timeout=8.0)
                    if gr.status_code == 200:
                        sha = (gr.json() or {}).get("sha")
                    content_b64 = base64.b64encode(self.path.read_bytes()).decode("ascii")
                    body: dict[str, Any] = {
                        "message": f"chore: instant sync {self.path.name} [skip ci]",
                        "content": content_b64,
                        "branch": "main",
                    }
                    if sha:
                        body["sha"] = sha
                    pr = await client.put(url, headers=headers, json=body, timeout=10.0)
                    if pr.status_code in (200, 201):
                        logger.info("☁️ %s мгновенно сохранён в GitHub (%s).", rel_path, repo)
                        return True
                    if pr.status_code == 409 and attempt == 0:
                        logger.debug("GitHub 409 Conflict при sync %s — повторяю с новым sha.", rel_path)
                        continue
                    logger.warning(
                        "Не удалось синхронизировать %s в GitHub: HTTP %s",
                        rel_path,
                        pr.status_code,
                    )
                    return False
                except Exception as exc:
                    logger.warning("Ошибка sync_to_github (%s): %s", rel_path, type(exc).__name__)
                    return False
        return False

    def emoji(self, slot: str) -> str:
        """Возвращает HTML-тег <tg-emoji> с fallback-эмодзи (или просто обычный эмодзи)."""
        entry = self.custom_emojis.get(slot)
        if isinstance(entry, dict) and entry.get("id"):
            eid = html.escape(str(entry["id"]), quote=True)
            fb = html.escape(str(entry.get("fallback") or DEFAULT_EMOJI_FALLBACKS.get(slot, "🔥")))
            return f'<tg-emoji emoji-id="{eid}">{fb}</tg-emoji>'
        return DEFAULT_EMOJI_FALLBACKS.get(slot, "🔥")

    def set_custom_emoji(self, slot: str, emoji_id: str, fallback_char: str) -> None:
        self.use_preset_emojis = True
        self.custom_emojis[slot] = {
            "id": str(emoji_id),
            "fallback": fallback_char or DEFAULT_EMOJI_FALLBACKS.get(slot, "🔥"),
        }
        self.save()

    def fomo_token_url(self, chain_id: str, address: str) -> str:
        url = f"https://fomo.family/tokens/{quote(chain_id.strip(), safe='')}/{quote(address.strip(), safe='')}"
        if self.fomo_ref:
            url += f"?r={quote(self.fomo_ref, safe='')}"
        return url

    def fomo_profile_url(self, handle: str) -> str:
        clean_h = handle.strip().lstrip("@")
        url = f"https://fomo.family/profile/{quote(clean_h, safe='')}"
        if self.fomo_ref:
            url += f"?r={quote(self.fomo_ref, safe='')}"
        return url

    async def setup_forum_topics(
        self,
        client: httpx.AsyncClient,
        bot_token: str,
        group_chat_id: str,
    ) -> tuple[bool, str]:
        """Автоматически создаёт 3 чистые ветки в приватной супергруппе с Topics."""
        base_tg = f"https://api.telegram.org/bot{bot_token}"
        topic_specs = [
            ("multichain", "🌐 EVM MULTICHAIN"),
            ("solana", "🟢 SOLANA"),
            ("hyperliquid", "📈 HYPERLIQUID"),
            ("polymarket", "🎯 POLYMARKET"),
            ("digest", "📊 PULSE & DIGEST"),
        ]

        created: dict[str, int] = {}
        errors: list[str] = []

        for key, title in topic_specs:
            # Если ветка уже создана для этой группы, не дублируем
            if self.group_chat_id == group_chat_id and key in self.topics:
                created[key] = self.topics[key]
                continue
            try:
                resp = await client.post(
                    f"{base_tg}/createForumTopic",
                    json={"chat_id": group_chat_id, "name": title},
                    timeout=10.0,
                )
                data = resp.json()
                if data.get("ok") and data.get("result", {}).get("message_thread_id"):
                    created[key] = int(data["result"]["message_thread_id"])
                else:
                    desc = _redact_bot_token(str(data.get("description", resp.status_code)), bot_token)
                    errors.append(f"{title}: {desc}")
            except Exception as exc:
                safe_err = _redact_bot_token(f"{type(exc).__name__}: {exc}", bot_token)
                errors.append(f"{title}: {safe_err}")

        if not created:
            safe_errs = html.escape("; ".join(errors[:2]))
            return (
                False,
                "⚠️ Could not create topics. Check 2 things:\n"
                "1. <b>Topics</b> are enabled in group settings.\n"
                "2. Bot is an <b>Admin</b> with <b>Manage Topics</b> permission.\n\n"
                f"Telegram error: <code>{safe_errs}</code>",
            )

        self.group_chat_id = group_chat_id
        self.topics = created
        self.save()
        return (
            True,
            "✅ <b>Private group connected!</b> Created 4 topics:\n"
            "• 🌐 <b>EVM MULTICHAIN</b> — BSC, Base, ETH & Elysium + daily report\n"
            "• 🟢 <b>SOLANA</b> — smart money signals, migrations & insiders\n"
            "• 📈 <b>HYPERLIQUID</b> — whales, squeezes, basis & OI surges\n"
            "• 🎯 <b>POLYMARKET</b> — whale bets, fresh wallets & odds spikes",
        )

    async def delete_forum_topic(
        self,
        client: httpx.AsyncClient,
        bot_token: str,
        thread_id: int,
    ) -> bool:
        """Удаляет неактивный топик из супергруппы."""
        if not self.group_chat_id or not bot_token or not thread_id:
            return False
        base_tg = f"https://api.telegram.org/bot{bot_token}"
        try:
            resp = await client.post(
                f"{base_tg}/deleteForumTopic",
                json={"chat_id": self.group_chat_id, "message_thread_id": int(thread_id)},
                timeout=10.0,
            )
            data = resp.json()
            if data.get("ok"):
                logger.info("🗑 Удалён топик thread_id=%d", int(thread_id))
                return True
            desc = _redact_bot_token(str(data.get("description", resp.status_code)), bot_token)
            logger.warning("Не удалось удалить топик %d: %s", int(thread_id), desc)
        except Exception as exc:
            safe_err = _redact_bot_token(f"{type(exc).__name__}: {exc}", bot_token)
            logger.warning("Ошибка удаления топика %d: %s", int(thread_id), safe_err)
        return False

    async def ensure_topic(
        self,
        client: httpx.AsyncClient,
        bot_token: str,
        key: str,
        title: str,
    ) -> int | None:
        """Возвращает существующий thread_id для key или автоматически создаёт топик в группе."""
        if not self.group_chat_id:
            return None
        existing = self.topics.get(key)
        if existing:
            return int(existing)
        if not bot_token:
            return None
        lid = id(asyncio.get_running_loop())
        t_lock = self._topic_locks.get(lid)
        if t_lock is None:
            if len(self._topic_locks) > 4:
                self._topic_locks.clear()
            t_lock = asyncio.Lock()
            self._topic_locks[lid] = t_lock
        base_tg = f"https://api.telegram.org/bot{bot_token}"
        async with t_lock:
            existing = self.topics.get(key)
            if existing:
                return int(existing)
            try:
                resp = await client.post(
                    f"{base_tg}/createForumTopic",
                    json={"chat_id": self.group_chat_id, "name": title},
                    timeout=10.0,
                )
                data = resp.json()
                if data.get("ok") and data.get("result", {}).get("message_thread_id"):
                    thread_id = int(data["result"]["message_thread_id"])
                    self.topics[key] = thread_id
                    self.save()
                    logger.info("💬 Создан топик %s (thread_id=%d)", title, thread_id)
                    return thread_id
                desc = _redact_bot_token(str(data.get("description", resp.status_code)), bot_token)
                logger.warning("Не удалось создать топик %s: %s", title, desc)
            except Exception as exc:
                safe_err = _redact_bot_token(f"{type(exc).__name__}: {exc}", bot_token)
                logger.warning("Ошибка создания топика %s: %s", title, safe_err)
            return None

    async def rename_forum_topic(
        self,
        client: httpx.AsyncClient,
        bot_token: str,
        thread_id: int,
        new_title: str,
    ) -> bool:
        """Переименовывает существующий топик в супергруппе (идемпотентно)."""
        if not self.group_chat_id or not bot_token or not thread_id or not new_title:
            return False
        base_tg = f"https://api.telegram.org/bot{bot_token}"
        try:
            resp = await client.post(
                f"{base_tg}/editForumTopic",
                json={
                    "chat_id": self.group_chat_id,
                    "message_thread_id": int(thread_id),
                    "name": str(new_title),
                },
                timeout=10.0,
            )
            data = resp.json()
            if data.get("ok"):
                logger.info("✏️ Топик %d переименован в %s", int(thread_id), new_title)
                return True
            desc = _redact_bot_token(str(data.get("description", resp.status_code)), bot_token)
            if "TOPIC_NOT_MODIFIED" in desc.upper():
                return True
            logger.warning("Не удалось переименовать топик %d: %s", int(thread_id), desc)
        except Exception as exc:
            safe_err = _redact_bot_token(f"{type(exc).__name__}: {exc}", bot_token)
            logger.warning("Ошибка переименования топика %d: %s", int(thread_id), safe_err)
        return False

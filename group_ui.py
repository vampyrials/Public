from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger("dexscreener-bot")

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

# Встроенный единый тёмно-красный (Dark Red / Crimson) премиум-сет (Red Icons + RedSymbols + Crimson)
DARK_RED_PRESET_EMOJIS: dict[str, dict[str, str]] = {
    "combo": {"id": "5987683322615041517", "fallback": "🔥"},
    "vip": {"id": "5208551967080613879", "fallback": "👑"},
    "whale": {"id": "5208581834283190025", "fallback": "💰"},
    "gem": {"id": "5210834067888572224", "fallback": "♦️"},
    "alert": {"id": "5208547264091426893", "fallback": "🔔"},
    "check": {"id": "5208790831686779632", "fallback": "🔍"},
    "brain": {"id": "5208874312966113483", "fallback": "⚙️"},
    "fomo": {"id": "5208539760783558310", "fallback": "📣"},
    "user": {"id": "5208667351377024963", "fallback": "👤"},
    "shield": {"id": "5208440529859152164", "fallback": "🛡"},
    "ok": {"id": "5208623044494393179", "fallback": "✅"},
    "money": {"id": "5208804416668341457", "fallback": "💸"},
    "time": {"id": "5998868151893232795", "fallback": "⏰"},
    "link": {"id": "5996648710363156240", "fallback": "📎"},
    "ca": {"id": "5999233855473585728", "fallback": "🔖"},
    "net": {"id": "5996782150702075093", "fallback": "🌐"},
    "mute": {"id": "5208681932790992918", "fallback": "🔇"},
    "bank": {"id": "5208577126999035071", "fallback": "💳"},
    "star": {"id": "5208524590959068829", "fallback": "⭐️"},
    "news": {"id": "5208489870443447086", "fallback": "📰"},
    "cross": {"id": "5990051709315977824", "fallback": "❌"},
}


class GroupUIConfig:
    """
    Управляет настройками закрытой Telegram-группы с ветками (Topics),
    реферальным кодом FOMO и кастомными премиум-эмодзи (Bot API 9.4+).
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.group_chat_id: str = ""
        self.topics: dict[str, int] = {}  # combo, vip, feed, check
        self.send_to_dm: bool = True
        self.fomo_ref: str = ""
        self.custom_emojis: dict[str, dict[str, str]] = dict(DARK_RED_PRESET_EMOJIS)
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
                loaded_emojis = raw.get("custom_emojis")
                if isinstance(loaded_emojis, dict) and loaded_emojis:
                    merged = dict(DARK_RED_PRESET_EMOJIS)
                    merged.update(loaded_emojis)
                    self.custom_emojis = merged
        except Exception as exc:
            logger.warning("Не удалось прочитать %s: %s", self.path, exc)

    def save(self) -> None:
        try:
            tmp = self.path.with_suffix(".tmp")
            payload = {
                "group_chat_id": self.group_chat_id,
                "topics": self.topics,
                "send_to_dm": self.send_to_dm,
                "fomo_ref": self.fomo_ref,
                "custom_emojis": self.custom_emojis,
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except Exception as exc:
            logger.error("Ошибка сохранения %s: %s", self.path, exc)

    def emoji(self, slot: str) -> str:
        """Возвращает HTML-тег <tg-emoji> с fallback-эмодзи (или просто обычный эмодзи)."""
        entry = self.custom_emojis.get(slot)
        if entry and entry.get("id"):
            fb = entry.get("fallback") or DEFAULT_EMOJI_FALLBACKS.get(slot, "🔥")
            return f'<tg-emoji emoji-id="{entry["id"]}">{fb}</tg-emoji>'
        return DEFAULT_EMOJI_FALLBACKS.get(slot, "🔥")

    def set_custom_emoji(self, slot: str, emoji_id: str, fallback_char: str) -> None:
        self.custom_emojis[slot] = {
            "id": str(emoji_id),
            "fallback": fallback_char or DEFAULT_EMOJI_FALLBACKS.get(slot, "🔥"),
        }
        self.save()

    def fomo_token_url(self, chain_id: str, address: str) -> str:
        url = f"https://fomo.family/tokens/{chain_id}/{address}"
        if self.fomo_ref:
            url += f"?r={self.fomo_ref}"
        return url

    def fomo_profile_url(self, handle: str) -> str:
        url = f"https://fomo.family/profile/{handle}"
        if self.fomo_ref:
            url += f"?r={self.fomo_ref}"
        return url

    async def setup_forum_topics(
        self,
        client: httpx.AsyncClient,
        bot_token: str,
        group_chat_id: str,
    ) -> tuple[bool, str]:
        """Автоматически создаёт 4 чистые ветки в приватной супергруппе с Topics."""
        base_tg = f"https://api.telegram.org/bot{bot_token}"
        topic_specs = [
            ("combo", "🔥 FOMO КОМБО"),
            ("vip", "⭐️ VIP-Снайперы"),
            ("feed", "📡 Общий поток"),
            ("check", "🕵️‍♂️ Чекер /check"),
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
                    errors.append(f"{title}: {data.get('description', resp.status_code)}")
            except Exception as exc:
                errors.append(f"{title}: {exc}")

        if not created:
            return (
                False,
                "⚠️ Не удалось создать ветки. Проверь 2 вещи:\n"
                "1. В настройках группы включены <b>Темы (Topics)</b>.\n"
                "2. Бот добавлен как <b>Администратор</b> с правом <b>Управление темами (Manage Topics)</b>.\n\n"
                f"Ответ Telegram: <code>{'; '.join(errors[:2])}</code>",
            )

        self.group_chat_id = group_chat_id
        self.topics = created
        self.save()
        return (
            True,
            "✅ <b>Закрытая группа подключена!</b> Созданы 4 ветки:\n"
            "• 🔥 <b>FOMO КОМБО</b> — главные сигналы (2+ кита)\n"
            "• ⭐️ <b>VIP-Снайперы</b> — входы лучших кошельков (WR 30%+)\n"
            "• 📡 <b>Общий поток</b> — одиночные FOMO + DexScreener\n"
            "• 🕵️‍♂️ <b>Чекер /check</b> — сюда участники могут писать <code>/check</code> и <code>/top</code>\n\n"
            "<i>Управление ботом (/pause, /addfomo, /chains, /setref, /setemoji) остаётся доступным только тебе в личке.</i>",
        )

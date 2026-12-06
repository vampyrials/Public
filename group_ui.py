from __future__ import annotations

import base64
import json
import logging
import os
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

# Встроенный авторский анимированный сет: Kinetic Wireframe HUD (t.me/addemoji/kinetic_wireframe_hud_by_testingtest_3212bot)
DARK_RED_PRESET_EMOJIS: dict[str, dict[str, str]] = {
    "combo": {"id": "5235807395749341285", "fallback": "🔥"},
    "vip": {"id": "5235671928185859024", "fallback": "👑"},
    "whale": {"id": "5235841205731894387", "fallback": "⚡"},
    "gem": {"id": "5235513770310149712", "fallback": "💎"},
    "alert": {"id": "5237870225591939215", "fallback": "⚠️"},
    "check": {"id": "5235894467621333398", "fallback": "🔍"},
    "brain": {"id": "5235476515763823934", "fallback": "🤖"},
    "fomo": {"id": "5235777369632975544", "fallback": "📡"},
    "user": {"id": "5235663750568125172", "fallback": "👤"},
    "shield": {"id": "5235637873390169557", "fallback": "🛡"},
    "ok": {"id": "5235919502985701970", "fallback": "✅"},
    "money": {"id": "5235452141824423067", "fallback": "💵"},
    "time": {"id": "5235472637408360896", "fallback": "⏱"},
    "link": {"id": "5235564489578949733", "fallback": "🔗"},
    "ca": {"id": "5235454186228852787", "fallback": "📦"},
    "net": {"id": "5235777369632975544", "fallback": "📡"},
    "mute": {"id": "5237870225591939215", "fallback": "⚠️"},
    "bank": {"id": "5235544028354752080", "fallback": "🏦"},
    "star": {"id": "5235591968779710843", "fallback": "⭐️"},
    "news": {"id": "5235799699167946219", "fallback": "📊"},
    "cross": {"id": "5237870225591939215", "fallback": "⚠️"},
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

    async def sync_to_github(self, client: httpx.AsyncClient) -> bool:
        """Мгновенно сохраняет group_config.json в GitHub-репо, чтобы настройки никогда не терялись при рестартах."""
        token = os.getenv("GH_PAT", "").strip()
        repo = os.getenv("GITHUB_REPOSITORY", "vampyrials/Public").strip()
        if not token or not repo or not self.path.exists():
            return False
        url = f"https://api.github.com/repos/{repo}/contents/{self.path.name}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        }
        try:
            sha: str | None = None
            gr = await client.get(url, headers=headers, timeout=8.0)
            if gr.status_code == 200:
                sha = (gr.json() or {}).get("sha")
            content_b64 = base64.b64encode(self.path.read_bytes()).decode("ascii")
            body: dict[str, Any] = {
                "message": "chore: instant sync group_config.json [skip ci]",
                "content": content_b64,
                "branch": "main",
            }
            if sha:
                body["sha"] = sha
            pr = await client.put(url, headers=headers, json=body, timeout=10.0)
            if pr.status_code in (200, 201):
                logger.info("☁️ group_config.json мгновенно сохранён в GitHub (%s).", repo)
                return True
            logger.warning("Не удалось синхронизировать group_config.json в GitHub: HTTP %s", pr.status_code)
        except Exception as exc:
            logger.debug("Ошибка sync_to_github: %s", exc)
        return False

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
            ("vip", "⭐️ VIP Smart Money"),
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
            "• ⭐️ <b>VIP Smart Money</b> — входы лучших трейдеров (WR 30%+)\n"
            "• 📡 <b>Общий поток</b> — одиночные FOMO + DexScreener\n"
            "• 🕵️‍♂️ <b>Чекер /check</b> — сюда участники могут писать <code>/check</code> и <code>/top</code>\n\n"
            "<i>Управление ботом (/pause, /addfomo, /chains, /setref, /setemoji) остаётся доступным только тебе в личке.</i>",
        )

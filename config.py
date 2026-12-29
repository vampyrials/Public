from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

logger = logging.getLogger("hex-oracle")

# Загружаем переменные из .env, если файл существует
load_dotenv()


def _get_bool(key: str, default: bool = False) -> bool:
    val = os.getenv(key)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _get_float(key: str, default: float) -> float:
    val = os.getenv(key)
    if val is None or not val.strip():
        return default
    try:
        return float(val.strip())
    except (ValueError, TypeError):
        logger.warning("Некорректное число %s=%r — использую значение по умолчанию %s", key, val, default)
        return default


def _get_int(key: str, default: int) -> int:
    val = os.getenv(key)
    if val is None or not val.strip():
        return default
    try:
        return int(val.strip())
    except (ValueError, TypeError):
        logger.warning("Некорректное целое %s=%r — использую значение по умолчанию %s", key, val, default)
        return default


@dataclass
class Config:
    # Telegram
    telegram_bot_token: str
    telegram_chat_id: str

    # DexScreener & Polling
    chains: set[str]
    poll_interval_seconds: int
    seen_tokens_file: Path
    gmgn_url_template: str

    # Filters
    max_age_minutes: float
    min_liquidity_usd: float
    min_mcap_usd: float
    max_mcap_usd: float
    min_price_change_h1: float

    # AI Audit (Primary + Unlimited Fallback)
    enable_ai_audit: bool
    openai_api_key: str
    openai_base_url: str
    openai_model: str
    openai_fallback_model: str

    # Cloud / 24-7 Runtime
    health_port: int
    max_runtime_minutes: float
    enable_launch_check: bool

    # Local Smart-Money Directory & On-Chain Radars (zero FOMO API dependency)
    fomo_kols_file: Path
    trader_stats_file: Path
    group_config_file: Path
    fomo_state_file: Path
    alpha_wallets_file: Path
    enable_fomo_radar: bool
    min_fomo_buy_usd: float

    @property
    def enable_onchain_radar(self) -> bool:
        return bool(self.enable_fomo_radar)

    # Cloudflare Edge + D1 Cloud Bridge (optional 24/7 webhook & web terminal)
    cloud_bridge_url: str = ""
    cloud_bridge_secret: str = ""
    helius_api_key: str = ""
    pump_api_key: str = ""
    fomo_api_key: str = ""
    macro_radar_state_file: Path = Path("macro_radar_state.json")
    enable_macro_radars: bool = True
    enable_elysium_rpc: bool = False
    enable_evm_wss_radar: bool = True

    @classmethod
    def from_env(cls) -> Config:
        raw_chains = os.getenv("CHAINS", "base,bsc,ethereum,xlayer,ink,solana")
        chains = {c.strip().lower() for c in raw_chains.split(",") if c.strip()}
        if not chains:
            chains = {"base", "bsc", "ethereum", "xlayer", "ink", "solana"}

        base_dir = Path(__file__).resolve().parent
        seen_file_raw = os.getenv("SEEN_TOKENS_FILE", "seen_tokens.json").strip()
        seen_path = Path(seen_file_raw)
        if not seen_path.is_absolute():
            seen_path = base_dir / seen_path

        # PORT задаётся облаками (Render / Koyeb) автоматически, либо через HEALTH_PORT
        port_raw = os.getenv("PORT") or os.getenv("HEALTH_PORT") or "0"
        health_port = int(port_raw.strip()) if port_raw.strip().isdigit() else 0

        fomo_file_raw = os.getenv("FOMO_KOLS_FILE", "fomo_kols.json").strip()
        fomo_path = Path(fomo_file_raw)
        if not fomo_path.is_absolute():
            fomo_path = base_dir / fomo_path

        stats_file_raw = os.getenv("TRADER_STATS_FILE", "trader_stats.json").strip()
        stats_path = Path(stats_file_raw)
        if not stats_path.is_absolute():
            stats_path = base_dir / stats_path

        group_file_raw = os.getenv("GROUP_CONFIG_FILE", "group_config.json").strip()
        group_path = Path(group_file_raw)
        if not group_path.is_absolute():
            group_path = base_dir / group_path

        fomo_state_raw = os.getenv("FOMO_STATE_FILE", "fomo_radar_state.json").strip()
        fomo_state_path = Path(fomo_state_raw)
        if not fomo_state_path.is_absolute():
            fomo_state_path = base_dir / fomo_state_path

        alpha_raw = os.getenv("ALPHA_WALLETS_FILE", "alpha_wallets.json").strip()
        alpha_path = Path(alpha_raw)
        if not alpha_path.is_absolute():
            alpha_path = base_dir / alpha_path

        macro_state_raw = os.getenv("MACRO_RADAR_STATE_FILE", "macro_radar_state.json").strip()
        macro_state_path = Path(macro_state_raw)
        if not macro_state_path.is_absolute():
            macro_state_path = base_dir / macro_state_path

        return cls(
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            chains=chains,
            poll_interval_seconds=max(2, _get_int("POLL_INTERVAL_SECONDS", 2)),
            seen_tokens_file=seen_path,
            gmgn_url_template=os.getenv(
                "GMGN_URL_TEMPLATE", "https://gmgn.ai/{chain}/token/{address}"
            ).strip(),
            max_age_minutes=max(0.0, _get_float("MAX_AGE_MINUTES", 120.0)),
            min_liquidity_usd=max(0.0, _get_float("MIN_LIQUIDITY_USD", 10000.0)),
            min_mcap_usd=max(0.0, _get_float("MIN_MCAP_USD", 15000.0)),
            max_mcap_usd=max(0.0, _get_float("MAX_MCAP_USD", 0.0)),
            min_price_change_h1=_get_float("MIN_PRICE_CHANGE_H1", -20.0),
            enable_ai_audit=_get_bool("ENABLE_AI_AUDIT", False),
            openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
            openai_base_url=os.getenv(
                "OPENAI_BASE_URL",
                "https://generativelanguage.googleapis.com/v1beta/openai",
            ).rstrip("/"),
            openai_model=os.getenv("OPENAI_MODEL", "gemini-3-flash-preview").strip(),
            openai_fallback_model=os.getenv(
                "OPENAI_FALLBACK_MODEL", "gemini-3.5-flash-lite"
            ).strip(),
            health_port=health_port,
            max_runtime_minutes=max(0.0, _get_float("MAX_RUNTIME_MINUTES", 0.0)),
            enable_launch_check=_get_bool("ENABLE_LAUNCH_CHECK", True),
            fomo_kols_file=fomo_path,
            trader_stats_file=stats_path,
            group_config_file=group_path,
            fomo_state_file=fomo_state_path,
            alpha_wallets_file=alpha_path,
            enable_fomo_radar=_get_bool(
                "ENABLE_ONCHAIN_RADAR",
                _get_bool("ENABLE_FOMO_RADAR", True),
            ),
            min_fomo_buy_usd=max(0.0, _get_float("MIN_FOMO_BUY_USD", 1000.0)),
            cloud_bridge_url=os.getenv("CLOUD_BRIDGE_URL", "").strip().rstrip("/"),
            cloud_bridge_secret=os.getenv("CLOUD_BRIDGE_SECRET", "").strip(),
            helius_api_key=os.getenv("HELIUS_API_KEY", "").strip(),
            pump_api_key=os.getenv("PUMP_API_KEY", "").strip(),
            fomo_api_key=os.getenv("FOMO_API_KEY", "").strip(),
            macro_radar_state_file=macro_state_path,
            enable_macro_radars=_get_bool("ENABLE_MACRO_RADARS", True),
            enable_elysium_rpc=_get_bool("ENABLE_ELYSIUM_RPC", False),
            enable_evm_wss_radar=_get_bool("ENABLE_EVM_WSS_RADAR", True),
        )

    def validate(self) -> None:
        if not self.telegram_bot_token or not self.telegram_chat_id:
            raise ValueError(
                "Не заданы TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID в .env"
            )
        if self.enable_ai_audit and not self.openai_api_key:
            raise ValueError(
                "Включён ENABLE_AI_AUDIT=true, но не задан OPENAI_API_KEY в .env"
            )

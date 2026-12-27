# HEX // ORACLE

Real-time multi-chain on-chain alpha terminal for **Solana**, **EVM (Base / BSC / Ethereum)**, **Hyperliquid** & **Polymarket**.

- **100% Autonomous On-Chain Radars** (zero FOMO API dependency):
  - **Solana:** Helius WebSocket + PumpPortal migrations + fail-closed RugCheck & bundle/same-slot scanner + strict proven-dev survival tracker (`dev_buy_sol <= 12`).
  - **EVM (Base / BSC / ETH):** PublicNode WebSocket (`eth_subscribe` logs) + GoPlus fail-closed security + stealth transfer / exit tracking.
  - **Hyperliquid:** Top whale leaderboard bias, `±3%` real liquidation bands, normalized multi-venue funding carries (`fundingIntervalHours` aware).
  - **Polymarket:** Fresh insiders, shark exits, whale clusters (noise/voided 50/50 filtered).
- **APEX Midcap Conviction Gate:** strictly midcaps & high conviction (`MC >= $300K`, `Liq >= $50K`, `Liq/MC >= 8%`, `Age >= 30m`).
- **Performance-Earned Classes:** `Proven` / `Active` / `Fade` (no static VIP bypass or `ultra_boot` inflation).
- **X Terminal Dark UI:** 2× supersampled (`LANCZOS`) Rick/BasedBot-style thick candlesticks, Market Pulse (DefiLlama Chain Rotation + live macro), Daily Digest (all 24h top calls), Live Traders board.
- **Cloudflare Edge Accelerator:** instant Telegram callbacks, KV/D1 state sync, private Obsidian Brain (`tools/pull_learning_snapshot.py`).

---

## Local Dev & Verification

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env  # fill secrets locally — NEVER commit .env

python -m py_compile *.py tools/*.py
python -m unittest discover -s tests -v
node --check cloudflare-worker/src/index.js
```

## 24/7 Cloud Runner (GitHub Actions)

Workflow: `.github/workflows/bot.yml` (`HEX // ORACLE 24-7 Scanner`, `concurrency.group: hex-oracle-singleton`).
Required repository secrets: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `OPENAI_API_KEY`, `HELIUS_API_KEY`, `CLOUD_BRIDGE_URL`, `CLOUD_BRIDGE_SECRET` (optional: `PUBLICNODE_TOKEN`, `PUMP_API_KEY`, `GH_PAT`).

## Architecture Note

Repo target: `vampyrials/hex-oracle` (renamed from legacy `dexscreener-elysium-bot` / `vampyrials/Public`).
Private analytics and post-mortem vault live strictly outside git in `~/Documents/HEX-Oracle-Brain`.

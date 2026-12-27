FROM python:3.11-slim

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY config.py main.py fomo_tracker.py alpha_hunter.py trader_stats.py chart_renderer.py group_ui.py elysium_explorer.py solana_explorer.py cloud_bridge.py macro_radars.py callouts_engine.py digest_ui.py evm_wss_radar.py formatting_ui.py market_pulse.py telegram_io.py web_intel.py backstage_radar.py ./
COPY fomo_kols.json trader_stats.json group_config.json fomo_radar_state.json alpha_wallets.json seen_tokens.json macro_radar_state.json ./
COPY launch_check_pkg ./launch_check_pkg

ENV PYTHONUNBUFFERED=1
ENV PORT=8000

EXPOSE 8000

CMD ["python", "main.py"]

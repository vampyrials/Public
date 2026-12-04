FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY config.py main.py fomo_tracker.py trader_stats.py group_ui.py elysium_explorer.py fomo_kols.json trader_stats.json ./
COPY launch_check_pkg ./launch_check_pkg

ENV PYTHONUNBUFFERED=1
ENV PORT=8000

EXPOSE 8000

CMD ["python", "main.py"]

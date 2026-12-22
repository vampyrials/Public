from __future__ import annotations

"""
Local surgical cleanup utility for HEX // ORACLE bot messages (< 48h Telegram limit).
Reads recent sent message IDs from private Cloudflare Edge KV (`dedup_state.recent_msgs`),
prints them, and optionally deletes specific message IDs (or last N in a topic).
Defaults to --dry-run (NEVER deletes unless --apply is explicitly passed).
"""

import argparse
from datetime import datetime, timezone
from pathlib import Path
import sys
import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(env_path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not env_path.exists():
        return out
    for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = raw.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="List or surgically delete recent HEX // ORACLE bot messages.")
    parser.add_argument("--thread", type=int, default=0, help="Filter by message_thread_id (e.g. 1143)")
    parser.add_argument("--last", type=int, default=0, help="Select last N matching messages")
    parser.add_argument("--ids", type=int, nargs="*", default=[], help="Explicit message_id list to delete")
    parser.add_argument("--chat-id", type=str, default="-1006018703691", help="Target Telegram chat_id")
    parser.add_argument("--apply", action="store_true", help="Actually delete selected messages (default is dry-run)")
    args = parser.parse_args()

    env = _load_dotenv(REPO_ROOT / ".env")
    base_url = env.get("CLOUD_BRIDGE_URL", "").rstrip("/")
    secret = env.get("CLOUD_BRIDGE_SECRET", "")
    tg_tok = env.get("TELEGRAM_BOT_TOKEN", "")
    if not base_url or not secret or not tg_tok:
        print("ERROR: Missing CLOUD_BRIDGE_URL / CLOUD_BRIDGE_SECRET / TELEGRAM_BOT_TOKEN in .env", file=sys.stderr)
        return 1

    with httpx.Client(timeout=15.0) as client:
        r = client.get(f"{base_url}/api/state", headers={"Authorization": f"Bearer {secret}"})
        if r.status_code != 200:
            print(f"ERROR: Edge /api/state HTTP {r.status_code}", file=sys.stderr)
            return 1
        msgs = ((r.json() or {}).get("dedup_state") or {}).get("recent_msgs") or []
        if args.thread:
            msgs = [m for m in msgs if int(m.get("thread_id") or 0) == args.thread]

        targets: list[tuple[str, int]] = []
        if args.ids:
            targets = [(args.chat_id, int(mid)) for mid in args.ids]
        elif args.last > 0:
            for m in msgs[-args.last:]:
                targets.append((str(m.get("chat_id") or args.chat_id), int(m["msg_id"])))
        else:
            print(f"Recent bot messages in Edge KV ({len(msgs)}):")
            for m in msgs[-30:]:
                ts_s = datetime.fromtimestamp(int(m.get("ts") or 0), tz=timezone.utc).strftime("%m-%d %H:%M")
                print(f"  {ts_s} UTC | thread={m.get('thread_id')} | msg_id={m.get('msg_id')} | {m.get('kind')}")
            return 0

        if not args.apply:
            print("DRY-RUN (pass --apply to delete):", targets)
            return 0

        deleted = 0
        for cid, mid in targets:
            dr = client.post(
                f"https://api.telegram.org/bot{tg_tok}/deleteMessage",
                json={"chat_id": cid, "message_id": mid},
            )
            ok = dr.status_code == 200 and bool((dr.json() or {}).get("ok"))
            print(f"  delete {cid}:{mid} -> {'OK' if ok else 'SKIP'}")
            if ok:
                deleted += 1
        print(f"Deleted {deleted}/{len(targets)} messages.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

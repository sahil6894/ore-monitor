#!/usr/bin/env python3
"""
Motherlode Hit Tracker - Amount-Based Detection

Simple and reliable: Just checks if ML pool dropped by >= 0.2 ORE
"""

import requests
import base64
import time
from datetime import datetime, timezone
from solders.pubkey import Pubkey

from config import (
    RPC_URL, ORE_PROGRAM_ID as ORE_PROGRAM_ID_STR,
    PERSONAL_BOT_TOKEN, ADMIN_ID,
    PUBLIC_BOT_TOKEN, PUBLIC_CHANNEL, DISCORD_WEBHOOK_URL,
)

ORE_PROGRAM_ID = Pubkey.from_string(ORE_PROGRAM_ID_STR)

# Private admin alerts (aliases for readability; values come from env via config)
BOT_TOKEN = PERSONAL_BOT_TOKEN
CHAT_ID   = str(ADMIN_ID)

CHECK_INTERVAL = 30  # seconds
RETRY_INTERVAL = 5   # seconds between retries on RPC failure

# ── HELPERS ───────────────────────────────────────────────────────────────────

def treasury_pda():
    return Pubkey.find_program_address([b"treasury"], ORE_PROGRAM_ID)[0]

def get_account_data(pubkey):
    try:
        resp = requests.post(RPC_URL, json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getAccountInfo",
            "params": [str(pubkey), {"encoding": "base64", "commitment": "processed"}]
        }, timeout=10).json()
        result = resp.get("result", {}).get("value")
        if not result:
            return None
        data_b64 = result.get("data", [None])[0]
        return base64.b64decode(data_b64) if data_b64 else None
    except Exception as e:
        print(f"RPC error: {e}")
        return None

def get_motherlode_amount():
    try:
        data = get_account_data(treasury_pda())
        if not data or len(data) < 16:
            return None
        # V4 Treasury: motherlode at [8:16] (was [24:32] in V3)
        ml_raw = int.from_bytes(data[8:16], "little")
        return ml_raw / 100_000_000_000
    except Exception as e:
        print(f"Error getting ML amount: {e}")
        return None

def wait_for_ml_amount():
    """Keep retrying until we get a valid ML read. Never return None."""
    attempt = 0
    while True:
        val = get_motherlode_amount()
        if val is not None:
            return val
        attempt += 1
        now = datetime.now(timezone.utc).strftime('%H:%M:%S')
        print(f"[{now}] RPC failed (attempt {attempt}) — retrying in {RETRY_INTERVAL}s...")
        time.sleep(RETRY_INTERVAL)

# ── ALERTS ────────────────────────────────────────────────────────────────────

def send_telegram(message, bot_token=BOT_TOKEN, chat_id=CHAT_ID):
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            json={"chat_id": chat_id, "text": message, "parse_mode": "Markdown"},
            timeout=10
        )
        data = resp.json()
        if not data.get("ok"):
            print(f"  ✗ Telegram failed (chat={chat_id}): {data.get('description', data)}")
        else:
            print(f"  ✓ Telegram sent (chat={chat_id})")
    except Exception as e:
        print(f"  ✗ Telegram exception (chat={chat_id}): {e}")

def send_discord(message, is_back_to_back=False):
    if not DISCORD_WEBHOOK_URL or DISCORD_WEBHOOK_URL == "YOUR_DISCORD_WEBHOOK_URL_HERE":
        return
    try:
        title = "🎰 BACK-TO-BACK MOTHERLODE!" if is_back_to_back else "🎰 MOTHERLODE HIT!"
        embed = {
            "embeds": [{
                "title": title,
                "description": message.replace("*", "**"),
                "color": 16766720 if is_back_to_back else 3447003,
                "timestamp": datetime.now(timezone.utc).isoformat()
            }]
        }
        requests.post(DISCORD_WEBHOOK_URL, json=embed, timeout=10)
    except Exception as e:
        print(f"Discord error: {e}")

def send_alerts(msg, is_back_to_back=False):
    send_telegram(msg, PUBLIC_BOT_TOKEN, PUBLIC_CHANNEL)
    send_discord(msg, is_back_to_back)
    send_telegram(msg, BOT_TOKEN, CHAT_ID)

# ── MAIN ──────────────────────────────────────────────────────────────────────

def main():
    print("=" * 60)
    print("MOTHERLODE HIT TRACKER (Amount-Based)")
    print("Detection: ML amount drops by >= 0.2 ORE")
    print("Alerts: Telegram (private + public) + Discord")
    print("=" * 60)

    # Seed initial value — wait as long as needed
    print("Getting initial ML amount...")
    prev_ml = wait_for_ml_amount()
    print(f"Initial ML: {prev_ml:.4f} ORE\n")

    ml_hits_today = []

    while True:
        try:
            time.sleep(CHECK_INTERVAL)
            now = datetime.now(timezone.utc)

            # Always wait for a valid read — never skip a poll with stale prev_ml
            current_ml = wait_for_ml_amount()

            drop = prev_ml - current_ml
            print(f"[{now.strftime('%H:%M:%S')}] ML: {current_ml:.4f} ORE  (prev: {prev_ml:.4f})", end="")

            if drop >= 0.2:
                print(f" → DROP: {drop:.4f} ORE - ML HIT!")

                is_back_to_back = prev_ml <= 0.21 and current_ml <= 0.21

                # Duplicate check (same drop within 60s)
                is_duplicate = any(
                    (now - h["time"]).total_seconds() < 60 and abs(h["drop"] - drop) < 0.01
                    for h in ml_hits_today[-3:]
                )

                if is_duplicate:
                    print("    (Duplicate detected, skipping alert)")
                else:
                    ml_hits_today.append({"time": now, "drop": drop})

                    title = "🎰 BACK-TO-BACK MOTHERLODE!" if is_back_to_back else "🎰 MOTHERLODE HIT!"
                    msg = (
                        f"{title}\n\n"
                        f"*Distributed:* `{prev_ml:.4f}` ORE\n"
                        f"*Time:* `{now.strftime('%H:%M:%S UTC')}`\n"
                    )

                    send_alerts(msg, is_back_to_back)
                    print(f"    ✓ Alert sent ({len(ml_hits_today)} hits today)")

            elif drop < -0.1:
                print(f" → REFILLED: +{abs(drop):.4f} ORE")
            else:
                print()

            prev_ml = current_ml

        except KeyboardInterrupt:
            print("\n👋 Stopped")
            break
        except Exception as e:
            print(f"\nError: {e}")
            import traceback
            traceback.print_exc()
            time.sleep(CHECK_INTERVAL)

if __name__ == "__main__":
    main()

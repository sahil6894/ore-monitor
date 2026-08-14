#!/usr/bin/env python3
"""
ORE Public Whale Alerts - v4
─────────────────────────────────────────────────────────────────────────────
4 fields read from RPC per wallet (MinerV4 account, dataSize=752):
  addr  (8:40)     Pubkey       → wallet identity
  uORE  (704:712)  rewards_ore  → claim detection ONLY (dual-baseline)
  rORE  (696:704)  ore_refined  → refined ORE, shown in alert (informational)
  lORE  (728:736)  lifetime     → total ever earned, new-miner detection + alert

Claim detection (untouched dual-baseline from original):
  STEP 1 — 10s snapshot delta  (real-time)
  STEP 2 — daily baseline delta (safety net for downtime gaps)
  Both on uORE only. Baseline = high-water mark, upward only.
  Step 1 detection removes addr from baseline → no Step 2 double-count.
  Baseline trimmed to active wallets each scan.

Claim math:
  received      = uORE_drop * 0.9 + rORE   (rORE has no fee)
  redistributed = uORE_drop * 0.1
  Alert tier    = based on uORE_drop only

Registry (wallet_registry.json) — single source of truth, append-only:
  {addr: {"first_seen": "YYYY-MM-DD", "lifetime_at_entry": float}}
  New Miner  = addr NOT in registry when first seen in any RPC scan
  Paper Hand = registry["first_seen"] == today AND claimed today
  Days held  = today - registry["first_seen"]
  No snapshot comparison needed. No false positives from downtime.
  Claim logic is completely independent — registry is parallel lookup only.

daily_snapshot_YYYY-MM-DD.json — {addr: {uore, rore, lore}}
  Written every scan. Used by diamond_tracker_eod.py for its own
  folded/new-diamond detection. Not used by this script for new miners.

CSV columns (orillions_conversions.csv):
  date, time_utc, wallet,
  uore_claimed,     ← uORE drop (the claim amount)
  rore_at_claim,    ← rORE balance at claim time (informational)
  lifetime_ore,     ← lORE at claim time (total ever earned)
  days_holding,     ← days since first_seen in registry
  new_miner,        ← 1 if first seen today (not in registry at scan time)
  paper_hand,       ← 1 if new miner AND claimed today
  total_uore_today  ← running uORE total for the day
─────────────────────────────────────────────────────────────────────────────
"""

import base64
import time
import json
import csv
import os
import gc
import glob
import traceback
from datetime import datetime, timezone
from solders.pubkey import Pubkey
import requests

# ─────────────────────────────────────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────────────────────────────────────

from config import (
    RPC_URL, ORE_PROGRAM_ID as ORE_PROGRAM_ID_STR,
    PUBLIC_BOT_TOKEN, PUBLIC_CHANNEL, DISCORD_WEBHOOK_URL,
    PERSONAL_BOT_TOKEN, ADMIN_ID, WALLETS,
)

BOT_TOKEN       = PUBLIC_BOT_TOKEN
DISCORD_WEBHOOK = DISCORD_WEBHOOK_URL

ORE_PROGRAM_ID  = Pubkey.from_string(ORE_PROGRAM_ID_STR)
ORE_DECIMALS    = 100_000_000_000

# Data directory (override with DATA_DIR env var; defaults to ./data)
DATA_DIR = os.environ.get("DATA_DIR", "./data")
os.makedirs(DATA_DIR, exist_ok=True)

# MinerV4 account byte offsets (dataSize = 752)
OFF_AUTHORITY    = slice(8,   40)   # Pubkey (unchanged in V4)
OFF_MINER_FACTOR = slice(672, 688)  # u128 Numeric (SCALE=2^48) — accumulated yield
OFF_RORE         = slice(696, 704)  # ore_refined       → refined ORE held (rORE)
OFF_UORE         = slice(704, 712)  # ore_unrefined     → unrefined ORE pending (uORE)
OFF_LORE         = slice(728, 736)  # lifetime_rewards  → lifetime ORE earned

# Alert thresholds — on uORE_drop only
WHALE_MIN_TRACK = 0.01    # minimum uORE drop to log as claim
FISH_THRESHOLD  = 20.0
WHALE_THRESHOLD = 100.0
MEGA_THRESHOLD  = 200.0
UORE_RESUME_FLOOR = 0.5    # uORE below this = "not holding"; crossing up = resumed mining

CHECK_INTERVAL  = 30      # seconds between scans (was 10s — 3x RPC reduction)

# Files
REGISTRY_FILE   = os.path.join(DATA_DIR, "wallet_registry.json")   # append-only, all-time wallet list
SNAPSHOT_PREFIX = os.path.join(DATA_DIR, "daily_snapshot_")
SNAPSHOT_GLOB   = os.path.join(DATA_DIR, "daily_snapshot_*.json")
CSV_LOG_FILE    = os.path.join(DATA_DIR, "orillions_conversions.csv")
STATE_FILE      = os.path.join(DATA_DIR, "run_state.json")

# ─────────────────────────────────────────────────────────────────────────────
# RORE CACHE  {addr: rore_float}
# Updated every scan from RPC data orillions already reads.
# At claim time addr's uORE just dropped — cache has the last pre-claim rORE
# written 10s ago when the wallet was still actively tracked.
# More reliable than all_balances.csv: covers all wallets, updates every 10s.
# ─────────────────────────────────────────────────────────────────────────────

SCALE = 2 ** 48   # V4 Numeric fixed-point scale for accumulated yield calc

TREASURY_FACTOR_FILE = os.path.join(DATA_DIR, "treasury_factor.json")
RORE_CACHE_FILE      = os.path.join(DATA_DIR, "rore_cache.json")
ADMIN_CHAT_ID        = ADMIN_ID
MY_WALLETS           = set(WALLETS)
ALL_BALANCES_CSV     = os.path.join(DATA_DIR, "all_balances.csv")


def send_personal_refined_alert(uore_drop: float, addr: str = ""):
    """
    Send private TG message showing estimated refined gain from this specific claim.
    my_gain = (uore_drop * 0.1) * (my_unrefined / total_unrefined)
    """
    try:
        my_unrefined    = 0.0
        total_unrefined = 0.0
        my_refined      = 0.0
        try:
            with open(ALL_BALANCES_CSV, newline="") as f:
                for row in csv.DictReader(f):
                    a    = row.get("wallet", "").strip()
                    uore = float(row.get("uore", 0) or 0)
                    ref  = float(row.get("refined_ore", 0) or 0)
                    total_unrefined += uore
                    if a in MY_WALLETS:
                        my_unrefined += uore
                        my_refined   += ref
        except Exception:
            return

        if total_unrefined == 0 or my_unrefined == 0:
            return

        redistributed = uore_drop * 0.1
        share_ratio   = my_unrefined / total_unrefined
        my_gain       = redistributed * share_ratio
        wallet_str    = f"`{addr[:8]}...{addr[-4:]}`" if addr else "unknown"

        msg = (
            f"💎 *My Refined Update*\n\n"
            f"*Trigger:* {wallet_str} claimed {uore_drop:.2f} uORE\n"
            f"*Redistributed:* {redistributed:.2f} ORE to pool\n"
            f"*My share:* {share_ratio*100:.3f}%\n"
            f"*My gain:* +{my_gain:.6f} rORE\n\n"
            f"*Combined rORE:* {my_refined:.4f} ORE"
        )
        requests.post(
            f"https://api.telegram.org/bot{PERSONAL_BOT_TOKEN}/sendMessage",
            json={"chat_id": ADMIN_CHAT_ID, "text": msg, "parse_mode": "Markdown"},
            timeout=10,
        )
    except Exception as e:
        print(f"[PERSONAL REFINED ALERT ERROR] {e}")




# ─────────────────────────────────────────────────────────────────────────────
# TREASURY FACTOR
# Read from treasury_factor.json written by all_orebalance.py every 60s.
# Zero extra RPC calls — reuses the value already fetched by all_orebalance.
# Falls back to None if file missing/stale (accumulated yield skipped, alerts
# still fire correctly with stored_refined only).
# ─────────────────────────────────────────────────────────────────────────────

def load_treasury_factor() -> int:
    try:
        with open(TREASURY_FACTOR_FILE) as f:
            d = json.load(f)
        # Accept if written within last 120s (all_orebalance runs every 60s)
        if time.time() - d["ts"] < 120:
            return d["factor"]
        print("⚠️  treasury_factor.json stale — accumulated yield skipped this scan")
    except Exception:
        pass
    return None

def load_rore_cache() -> dict:
    if not os.path.exists(RORE_CACHE_FILE):
        return {}
    try:
        with open(RORE_CACHE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def _atomic_write(path: str, data: dict):
    """Write JSON atomically — temp file then os.replace(). Prevents corruption on crash."""
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def save_rore_cache(cache: dict):
    _atomic_write(RORE_CACHE_FILE, cache)


def save_registry(reg: dict):
    _atomic_write(REGISTRY_FILE, reg)


# ─────────────────────────────────────────────────────────────────────────────
# WALLET REGISTRY  {addr: {"first_seen": "YYYY-MM-DD", "lifetime_at_entry": float}}
# Append-only — never shrinks. Single source of truth for new-miner detection.
# ─────────────────────────────────────────────────────────────────────────────

def load_registry() -> dict:
    if not os.path.exists(REGISTRY_FILE):
        return {}
    try:
        with open(REGISTRY_FILE) as f:
            content = f.read().strip()
        if not content:
            print("⚠️  wallet_registry.json is empty — treating as fresh start")
            return {}
        return json.loads(content)
    except Exception as e:
        print(f"⚠️  wallet_registry.json corrupted ({e}) — treating as fresh start")
        return {}




# ─────────────────────────────────────────────────────────────────────────────
# DAILY SNAPSHOT  {addr: {uore, rore, lore}}
# Written every scan. Used by diamond_tracker_eod.py — not for new-miner here.
# ─────────────────────────────────────────────────────────────────────────────

def snapshot_path(date_str: str) -> str:
    return f"{SNAPSHOT_PREFIX}{date_str}.json"


def save_snapshot(date_str: str, data: dict):
    _atomic_write(snapshot_path(date_str), data)


def save_run_state(s: dict):
    _atomic_write(STATE_FILE, s)
# snapshot = {addr: uore}  — 10s window, uORE only
# baseline = {addr: uore}  — daily high-water mark, uORE only
# ─────────────────────────────────────────────────────────────────────────────

def _default_state(today_str: str) -> dict:
    return {
        "day":               today_str,
        "last_scan":         0.0,
        "total_today":       0.0,   # uORE claimed today
        "count_today":       0,
        "max_today":         0.0,
        "new_miners_today":  [],    # addrs first seen today (not in registry at scan time)
        "paper_hands_today": [],    # new miners who also claimed today
        "folded_today":      [],    # for daily snapshot folded tracking
        "snapshot":          {},    # {addr: {"uore": float, "rore": float}} — 10s window
        "baseline":          {},    # {addr: {"uore": float, "rore": float}} — daily high-water mark
    }


def load_run_state(today_str: str) -> dict:
    default = _default_state(today_str)
    if not os.path.exists(STATE_FILE):
        return default
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
        if s.get("day") != today_str:
            return default          # new day → full reset
        for k, v in default.items():
            if k not in s:
                s[k] = v
        return s
    except Exception:
        return default


def backfill_today_totals(state: dict, today_str: str) -> dict:
    """
    On startup, recalculate total_today, count_today, max_today from CSV.
    Prevents counter reset when script restarts mid-day.
    Only runs if run_state.json was missing/stale (i.e. total_today == 0).
    """
    if state["total_today"] > 0:
        return state   # already has data — run_state.json was intact, no backfill needed

    if not os.path.exists(CSV_LOG_FILE):
        return state

    total  = 0.0
    count  = 0
    maxval = 0.0
    try:
        with open(CSV_LOG_FILE, newline="") as f:
            for row in csv.DictReader(f):
                if row.get("date") != today_str:
                    continue
                try:
                    amt = float(row["uore_claimed"])
                    total  += amt
                    count  += 1
                    maxval  = max(maxval, amt)
                except (KeyError, ValueError):
                    continue
    except Exception:
        return state

    if count > 0:
        state["total_today"] = total
        state["count_today"] = count
        state["max_today"]   = maxval
        print(f"📊 Backfilled from CSV: {count} claims, {total:.2f} ORE today")

    return state


# ─────────────────────────────────────────────────────────────────────────────
# CSV
# ─────────────────────────────────────────────────────────────────────────────

def init_csv():
    if not os.path.exists(CSV_LOG_FILE):
        with open(CSV_LOG_FILE, "w", newline="") as f:
            csv.writer(f).writerow([
                "date",
                "time_utc",
                "wallet",
                "uore_claimed",       # uORE drop — the claim/conversion amount
                "rore_at_claim",      # rORE actually claimed (proportional to uORE fraction)
                "lifetime_ore",       # lORE at claim time — total ever earned
                "days_holding",       # today - mining_resumed (or first_seen) from registry
                "new_miner",          # 1 = not in registry when first seen today
                "paper_hand",         # 1 = new miner AND claimed today
                "total_uore_today",   # running uORE claimed total for the day
                "claim_type",         # "full" or "partial"
                "uore_remaining",     # uORE left after claim
                "rore_remaining",     # rORE left after claim
                "claim_pct",          # % of holdings claimed
            ])


def log_csv(scan_time, addr, uore_drop, rore, lore, days,
            is_new, is_paper, total_today,
            uore_left=0.0, rore_left=0.0):
    """
    rore = PRE-CLAIM rORE balance. Actual rORE claimed is proportional to the
    uORE fraction claimed (claim 10% of uORE → 10% of rORE claimed).
    Logs both the proportional amount claimed and the pre-claim balance.
    """
    is_full        = uore_left < UORE_RESUME_FLOOR
    pre_claim_uore = uore_drop + uore_left
    claim_frac     = (uore_drop / pre_claim_uore) if pre_claim_uore > 0 else 1.0
    rore_claimed   = rore * claim_frac

    with open(CSV_LOG_FILE, "a", newline="") as f:
        csv.writer(f).writerow([
            scan_time.strftime("%Y-%m-%d"),
            scan_time.strftime("%H:%M:%S"),
            addr,
            f"{uore_drop:.4f}",
            f"{rore_claimed:.4f}",               # rORE actually claimed (proportional)
            f"{lore:.4f}",
            days,
            1 if is_new   else 0,
            1 if is_paper else 0,
            f"{total_today:.4f}",
            "full" if is_full else "partial",    # claim_type
            f"{uore_left:.4f}",                  # uore_remaining
            f"{rore_left:.4f}",                  # rore_remaining
            f"{claim_frac * 100:.1f}",           # claim_pct
        ])


# ─────────────────────────────────────────────────────────────────────────────
# ALERTS
# ─────────────────────────────────────────────────────────────────────────────

def _tier(uore_drop: float) -> tuple:
    if uore_drop >= MEGA_THRESHOLD:
        return "🐳", "MEGA WHALE ALERT", 15258703   # gold
    elif uore_drop >= WHALE_THRESHOLD:
        return "🐋", "WHALE ALERT",      3447003    # blue
    else:
        return "🐟", "FISH ALERT",       3066993    # green


def send_telegram(text: str):
    try:
        requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": PUBLIC_CHANNEL, "text": text, "parse_mode": "Markdown"},
            timeout=10,
        )
    except Exception as e:
        print(f"[TG ERROR] {e}")


def send_discord_embed(title: str, fields: list, color: int, time_str: str):
    try:
        requests.post(
            DISCORD_WEBHOOK,
            json={"embeds": [{
                "title":     title,
                "color":     color,
                "fields":    fields,
                "footer":    {"text": time_str},
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }]},
            timeout=10,
        )
    except Exception as e:
        print(f"[DISCORD ERROR] {e}")


def send_claim_alert(addr: str, uore_drop: float, rore: float, lore: float,
                     days: int, scan_time: datetime,
                     uore_left: float = 0.0, rore_left: float = 0.0):
    """
    rore here = PRE-CLAIM rORE balance.
    Protocol claims rORE proportionally to the uORE fraction claimed:
      claim 10% of uORE  →  10% of rORE is claimed too.
    So rORE actually claimed = pre_claim_rore × (uore_drop / pre_claim_uore).
    """
    time_str      = scan_time.strftime("%H:%M UTC")
    emoji, title, color = _tier(uore_drop)

    # Partial claims are allowed in V4. FULL if uORE drained to ~0.
    is_full     = uore_left < UORE_RESUME_FLOOR
    claim_type  = "🔴 FULL CLAIM" if is_full else "🟡 PARTIAL CLAIM"

    # Fraction of uORE they took — rORE follows the same ratio
    pre_claim_uore = uore_drop + uore_left
    claim_frac     = (uore_drop / pre_claim_uore) if pre_claim_uore > 0 else 1.0
    claimed_pct    = claim_frac * 100

    # rORE actually claimed is proportional, not the whole balance
    rore_claimed  = rore * claim_frac
    received      = uore_drop * 0.9 + rore_claimed
    redistributed = uore_drop * 0.1

    # ── Telegram ──────────────────────────────────────────────────────────
    tg = (
        f"{emoji} *{title}*\n\n"
        f"*Wallet:* `{addr}`\n"
        f"*Type:* {claim_type} _({claimed_pct:.0f}% of holdings)_\n\n"
        f"*uORE Claimed:* {uore_drop:.2f} ORE\n"
        f"*rORE Claimed:* {rore_claimed:.2f} ORE _({claimed_pct:.0f}% of {rore:.2f})_\n"
        f"*Received:* {received:.2f} ORE _(90% uORE + rORE)_\n"
        f"*Redistributed:* {redistributed:.2f} ORE\n\n"
        f"*Remaining uORE:* {uore_left:.2f} ORE\n"
        f"*Remaining rORE:* {rore_left:.2f} ORE\n\n"
        f"⛏️ *Lifetime:* {lore:.2f} ORE\n"
        f"⏳ *Holding:* {days}d\n\n"
        f"⏰ {time_str}"
    )
    send_telegram(tg)

    # ── Discord ───────────────────────────────────────────────────────────
    fields = [
        {"name": "Wallet",        "value": f"`{addr}`",               "inline": False},
        {"name": "Type",          "value": f"{claim_type} ({claimed_pct:.0f}%)", "inline": False},
        {"name": "uORE Claimed",  "value": f"{uore_drop:.2f} ORE",    "inline": True},
        {"name": "rORE Claimed",  "value": f"{rore_claimed:.2f} ORE", "inline": True},
        {"name": "\u200b",        "value": "\u200b",                   "inline": True},
        {"name": "Received",      "value": f"{received:.2f} ORE",     "inline": True},
        {"name": "Redistributed", "value": f"{redistributed:.2f} ORE","inline": True},
        {"name": "\u200b",        "value": "\u200b",                   "inline": True},
        {"name": "Remaining uORE","value": f"{uore_left:.2f} ORE",    "inline": True},
        {"name": "Remaining rORE","value": f"{rore_left:.2f} ORE",    "inline": True},
        {"name": "\u200b",        "value": "\u200b",                   "inline": True},
        {"name": "⛏️ Lifetime",  "value": f"{lore:.2f} ORE",         "inline": True},
        {"name": "⏳ Holding",    "value": f"{days}d",                "inline": True},
    ]
    send_discord_embed(f"{emoji} {title}", fields, color, time_str)


# ─────────────────────────────────────────────────────────────────────────────
# RPC SCAN
# ─────────────────────────────────────────────────────────────────────────────

def scan_wallets(treasury_factor) -> dict:
    """
    Returns {addr: {"uore": float, "rore": float, "lore": float}}
    rore = stored_refined + accumulated yield (treasury_factor - miner_factor) / 2^112 * uore
    If treasury_factor is None, falls back to stored_refined only.
    """
    payload = {
        "jsonrpc": "2.0", "id": 1,
        "method":  "getProgramAccounts",
        "params":  [
            str(ORE_PROGRAM_ID),
            {"encoding": "base64", "filters": [{"dataSize": 752}]},
        ],
    }
    resp     = requests.post(RPC_URL, json=payload, timeout=120).json()
    accounts = resp.get("result")
    if accounts is None:
        raise Exception(f"RPC bad result: {resp}")

    wallets = {}
    for acc in accounts:
        try:
            data           = base64.b64decode(acc["account"]["data"][0])
            addr           = str(Pubkey(data[OFF_AUTHORITY]))
            uore           = int.from_bytes(data[OFF_UORE], "little") / ORE_DECIMALS
            stored_refined = int.from_bytes(data[OFF_RORE], "little") / ORE_DECIMALS
            lore           = int.from_bytes(data[OFF_LORE], "little") / ORE_DECIMALS

            # Compute accumulated yield if treasury_factor available
            if treasury_factor is not None:
                miner_factor = int.from_bytes(data[OFF_MINER_FACTOR], "little")
                factor_diff  = treasury_factor - miner_factor
                accumulated  = (factor_diff / SCALE) * uore if factor_diff > 0 else 0.0
            else:
                accumulated  = 0.0

            rore = stored_refined + accumulated   # true refined at this moment

            if uore >= WHALE_MIN_TRACK or rore > 0 or lore > 0:
                wallets[addr] = {"uore": uore, "rore": rore, "lore": lore}
        except Exception:
            continue
    return wallets


# ─────────────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def days_holding(first_seen_str: str, today_str: str) -> int:
    try:
        d0 = datetime.strptime(first_seen_str, "%Y-%m-%d")
        d1 = datetime.strptime(today_str,      "%Y-%m-%d")
        return max(0, (d1 - d0).days)
    except Exception:
        return 0


def process_claim(addr, uore_drop, rore_preclaim, current, scan_time, today_str,
                  state, registry, new_miners_today, paper_hands_today, rore_cache):
    """
    Called when uORE drop confirmed by Step 1 or Step 2.
    rORE priority: rore_cache (last seen 10s ago) → snapshot/baseline fallback.
    Cache is written BEFORE claim detection each scan, so it always holds
    the pre-claim value — even after uORE drops below tracking threshold.
    lORE read from current (lifetime only goes up, unaffected by claim).
    """
    # rore_cache was written this scan BEFORE claim detection
    # so it has the last known rORE before the claim happened
    rore = rore_cache.get(addr, rore_preclaim)
    lore = current[addr]["lore"]          # lifetime — unaffected by claim

    # Daily counters — uORE only
    state["total_today"] += uore_drop
    state["count_today"] += 1
    state["max_today"]    = max(state["max_today"], uore_drop)

    # Registry lookup — parallel, no interference with claim detection
    reg_entry = registry.get(addr, {})
    # Holding duration = time since they last STARTED holding (uORE 0 → positive).
    # Partial claims are allowed, so a claim does NOT reset this — only a full
    # claim-out does (which clears mining_resumed, see below).
    # Priority: mining_resumed > first_seen.
    # NOTE: last_claim_date is deliberately NOT used here. Using it would reset
    # the clock on a partial claim, but a partial claimer never stopped holding.
    fs         = (reg_entry.get("mining_resumed")
                  or reg_entry.get("first_seen", today_str))
    days       = days_holding(fs, today_str)
    is_new     = addr in new_miners_today
    is_paper   = is_new
    if is_paper:
        paper_hands_today.add(addr)

    log_csv(scan_time, addr, uore_drop, rore, lore,
            days, is_new, is_paper, state["total_today"],
            uore_left=current[addr]["uore"], rore_left=current[addr]["rore"])

    if uore_drop >= FISH_THRESHOLD:
        # Post-claim balances — what they left on the table
        uore_left = current[addr]["uore"]
        rore_left = current[addr]["rore"]
        send_claim_alert(addr, uore_drop, rore, lore, days, scan_time,
                         uore_left=uore_left, rore_left=rore_left)
        send_personal_refined_alert(uore_drop, addr)

    # Record the claim. Partial claims are now allowed by the protocol, so a
    # claim does NOT necessarily end the holding period.
    #   - FULL claim-out  (uORE → ~0): holding period ends. Clear mining_resumed
    #     so the next uORE 0→positive transition re-anchors the clock.
    #   - PARTIAL claim   (uORE still > floor): they never stopped holding, so
    #     mining_resumed is preserved and duration keeps accruing.
    # last_claim_date is always updated (used for fold detection, not duration).
    if addr in registry:
        registry[addr]["last_claim_date"] = today_str
        post_claim_uore = current[addr]["uore"]
        if post_claim_uore < UORE_RESUME_FLOOR:
            # Full claim-out — holding period over, reset the anchor
            registry[addr].pop("mining_resumed", None)
        # else: partial claim — keep mining_resumed, duration continues


# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────

def main():
    print("🚀 ORE Whale Alerts v4  |  Registry-based new miners  |  Dual-baseline claims")
    print("📢 Alerts: Telegram + Discord")

    init_csv()

    # ── Load persistent data ──────────────────────────────────────────────────
    registry   = load_registry()
    rore_cache = load_rore_cache()

    # Flag: was registry populated before this run?
    # If empty/missing (first run or corruption), don't flag everyone as new miner.
    # Only wallets added when registry already had data are genuinely new.
    registry_was_populated = len(registry) > 0

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    state     = load_run_state(today_str)
    state     = backfill_today_totals(state, today_str)

    new_miners_today  = set(state["new_miners_today"])
    paper_hands_today = set(state["paper_hands_today"])
    folded_today      = set(state["folded_today"])

    # Today's full snapshot — seed from disk if resuming mid-day
    today_snapshot: dict = {}
    if os.path.exists(snapshot_path(today_str)):
        try:
            with open(snapshot_path(today_str)) as f:
                today_snapshot = json.load(f)
        except Exception:
            pass

    scan_count    = 0
    registry_dirty = False   # only save registry when it actually changes

    print(f"📋 Registry: {len(registry):,} wallets  |  "
          f"New today so far: {len(new_miners_today)}")

    while True:
        try:
            now = time.time()
            if now - state["last_scan"] < CHECK_INTERVAL:
                time.sleep(2)
                continue

            scan_time = datetime.now(timezone.utc)
            today_str = scan_time.strftime("%Y-%m-%d")

            # ── Day rollover ──────────────────────────────────────────────────
            if state["day"] != today_str:
                save_snapshot(state["day"], today_snapshot)
                today_snapshot    = {}
                state             = load_run_state(today_str)
                new_miners_today  = set()
                paper_hands_today = set()
                folded_today      = set()
                print(f"🗓️  New day: {today_str}")

            # ── RPC scan ──────────────────────────────────────────────────────
            treasury_factor = load_treasury_factor()  # from all_orebalance.py cache
            current = scan_wallets(treasury_factor)
            if not current:
                print("⚠️  Empty scan, retrying…")
                time.sleep(CHECK_INTERVAL)
                continue

            current_addrs = set(current.keys())

            # ── Update rORE cache BEFORE claim detection ──────────────────────
            # Only overwrite with non-zero values — preserves last known rORE
            # if wallet temporarily shows 0 between claim and next scan.
            # Trim only zero-rORE inactive wallets to keep cache bounded.
            for addr, v in current.items():
                if v["rore"] > 0:
                    rore_cache[addr] = v["rore"]
                elif addr not in rore_cache:
                    rore_cache[addr] = 0.0   # first seen, genuinely 0
            # Remove wallets no longer in RPC that have 0 rORE (no value to preserve)
            # Keep non-zero rORE entries even if wallet left RPC (post-claim safety net)
            stale = [a for a, r in rore_cache.items()
                     if a not in current_addrs and r == 0.0]
            for addr in stale:
                del rore_cache[addr]

            # ═════════════════════════════════════════════════════════════════
            # REGISTRY UPDATE — new miner detection via lORE
            # Completely independent of claim logic.
            # Any addr not in registry = new miner, append with today + lORE.
            # Guard: only flag as new miner if registry was already populated
            # at startup — prevents mass false-new-miner flood on first run
            # or after registry corruption/deletion.
            # ═════════════════════════════════════════════════════════════════
            for addr in current_addrs:
                if addr not in registry:
                    registry[addr] = {
                        "first_seen":        today_str,
                        "lifetime_at_entry": current[addr]["lore"],
                        "mining_resumed":    today_str,   # holding-start anchor
                    }
                    if registry_was_populated:
                        new_miners_today.add(addr)
                    registry_dirty = True
                else:
                    # Track mining-resume: if uORE was ~0 last scan (post-claim gap)
                    # and is now positive again, they've restarted accumulating.
                    # Anchor holding duration here, not at last_claim_date.
                    cur_uore  = current[addr]["uore"]
                    prev_uore = main.prev_scan_uore.get(addr, None) if hasattr(main, "prev_scan_uore") else None
                    if (prev_uore is not None and prev_uore < UORE_RESUME_FLOOR
                            and cur_uore >= UORE_RESUME_FLOOR):
                        registry[addr]["mining_resumed"] = today_str
                        registry_dirty = True

            # After first scan registry is populated — flag new wallets from scan 2+
            if not registry_was_populated and registry_dirty:
                registry_was_populated = True

            # ── Folded tracking (for daily snapshot / diamond EOD) ────────────
            # Only compare against wallets seen in TODAY's scans (today_snapshot
            # updated this session). Seeded file from yesterday would cause false
            # folded counts on restart.
            # prev_scan_addrs tracks what was active in the immediately prior scan.
            if hasattr(main, 'prev_scan_addrs'):
                for addr in main.prev_scan_addrs:
                    if addr not in current_addrs and addr not in folded_today:
                        folded_today.add(addr)
            main.prev_scan_addrs = current_addrs
            # Snapshot uORE per wallet for next scan's mining-resume detection
            main.prev_scan_uore = {a: current[a]["uore"] for a in current_addrs}

            conversions_found = set()

            # ═════════════════════════════════════════════════════════════════
            # STEP 1 — 10s SNAPSHOT delta  (uORE only, real-time claims)
            # snap stores {uore, rore} — rore read here = pre-claim value
            # ═════════════════════════════════════════════════════════════════
            snap = state["snapshot"]   # {addr: {"uore": float, "rore": float}}

            if snap:
                for addr, old in snap.items():
                    new = current.get(addr)
                    if new is None:
                        continue
                    uore_drop = old["uore"] - new["uore"]
                    if uore_drop >= WHALE_MIN_TRACK:
                        process_claim(
                            addr, uore_drop, old["rore"], current, scan_time, today_str,
                            state, registry, new_miners_today, paper_hands_today, rore_cache
                        )
                        conversions_found.add(addr)
                        state["baseline"].pop(addr, None)

            # ═════════════════════════════════════════════════════════════════
            # STEP 2 — DAILY BASELINE delta  (uORE only, safety net)
            # baseline stores {uore, rore} — rore read here = pre-claim value
            # ═════════════════════════════════════════════════════════════════
            baseline = state["baseline"]   # {addr: {"uore": float, "rore": float}}

            if baseline:
                for addr, base in list(baseline.items()):
                    if addr in conversions_found:
                        continue
                    new = current.get(addr)
                    if new is None:
                        continue
                    uore_drop = base["uore"] - new["uore"]
                    if uore_drop >= WHALE_MIN_TRACK:
                        process_claim(
                            addr, uore_drop, base["rore"], current, scan_time, today_str,
                            state, registry, new_miners_today, paper_hands_today, rore_cache
                        )
                        conversions_found.add(addr)
                        del baseline[addr]

            # ═════════════════════════════════════════════════════════════════
            # STEP 3 — Update BASELINE  (uORE high-water mark upward only, rORE mirrored)
            # ═════════════════════════════════════════════════════════════════
            for addr, vals in current.items():
                base = baseline.get(addr)
                if base is None:
                    baseline[addr] = {"uore": vals["uore"], "rore": vals["rore"]}
                elif vals["uore"] > base["uore"]:
                    # New uORE peak — update both uore and rore together
                    baseline[addr] = {"uore": vals["uore"], "rore": vals["rore"]}

            # Trim to active wallets only
            state["baseline"] = {k: v for k, v in baseline.items()
                                  if k in current_addrs}

            # ═════════════════════════════════════════════════════════════════
            # STEP 4 — Update 10s SNAPSHOT  (uORE + rORE)
            # ═════════════════════════════════════════════════════════════════
            state["snapshot"]  = {
                addr: {"uore": v["uore"], "rore": v["rore"]}
                for addr, v in current.items()
            }
            state["last_scan"] = now

            # ── Update today's full snapshot (uore + rore + lore) ─────────────
            for addr, v in current.items():
                today_snapshot[addr] = {
                    "uore": v["uore"],
                    "rore": v["rore"],
                    "lore": v["lore"],
                }
            save_snapshot(today_str, today_snapshot)
            save_rore_cache(rore_cache)

            # ── Persist state ─────────────────────────────────────────────────
            state["day"]               = today_str
            state["new_miners_today"]  = list(new_miners_today)
            state["paper_hands_today"] = list(paper_hands_today)
            state["folded_today"]      = list(folded_today)
            save_run_state(state)

            if registry_dirty:
                save_registry(registry)
                registry_dirty = False

            scan_count += 1
            if scan_count % 100 == 0:
                gc.collect()

            print(
                f"[{scan_time.strftime('%H:%M:%S')}] "
                f"✓ {len(current):4} wallets | "
                f"+{len(new_miners_today):3} new | "
                f"-{len(folded_today):3} folded | "
                f"🧻 {len(paper_hands_today):3} paper | "
                f"{len(conversions_found):2} claims | "
                f"Total: {state['total_today']:.2f} ORE"
            )

        except KeyboardInterrupt:
            print("\n👋 Saving and stopping…")
            state["new_miners_today"]  = list(new_miners_today)
            state["paper_hands_today"] = list(paper_hands_today)
            state["folded_today"]      = list(folded_today)
            save_run_state(state)
            save_rore_cache(rore_cache)
            if registry_dirty:
                save_registry(registry)
            if today_snapshot:
                save_snapshot(today_str, today_snapshot)
            break
        except Exception as e:
            print(f"❌ Error: {e}")
            traceback.print_exc()
            time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()

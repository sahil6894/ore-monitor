#!/usr/bin/env python3
"""
Diamond Hands Tracker - End of Day Report

Master file stores ONLY wallet + date_added (the membership list).
All live values (holdings, unrefined, held_pct etc.) are recomputed
fresh from RPC every single run — no stale data ever.

Diamond lifecycle:
  ADD:    new today + unrefined >= 10 + held_pct >= 100% + never in orillions
  REMOVE: wallet appears anywhere in orillions.csv (ever claimed)
  KEEP:   everything else — dormant, low balance, missing from RPC — stays in

holdings  = true_total = unrefined + stored_refined + accumulated (shown in alerts)
held_pct  = true_total / lifetime * 100         (used for diamond qualification only)
true_total = unrefined + stored_refined + accumulated
accumulated = (treasury_factor - miner_factor) / 2^48 * unrefined
"""

import csv
import json
import os
from datetime import datetime, timezone
import requests
import base64
from solders.pubkey import Pubkey

# ── CONFIG ────────────────────────────────────────────────────────────────────
from config import (
    RPC_URL, ORE_PROGRAM_ID as ORE_PROGRAM_ID_STR,
    PUBLIC_BOT_TOKEN, PUBLIC_CHANNEL, DISCORD_WEBHOOK_URL,
)

ORE_PROGRAM_ID = Pubkey.from_string(ORE_PROGRAM_ID_STR)
ORE_DECIMALS   = 100_000_000_000
SCALE          = 2 ** 48   # V4 Numeric fixed-point scale (was 2^112)

# Data directory (override with DATA_DIR env var; defaults to ./data)
DATA_DIR        = os.environ.get("DATA_DIR", "./data")
OUTPUT_DIR      = os.path.join(DATA_DIR, "diamond_tracker")
BLACKLIST_FILE  = f"{OUTPUT_DIR}/blacklist.json"
MASTER_FILE     = f"{OUTPUT_DIR}/diamond_hands_master.csv"
CONVERSIONS_CSV   = os.path.join(DATA_DIR, "orillions_conversions.csv")
ORECLAIM_HISTORY  = os.path.join(DATA_DIR, "oreclaim_history.csv")
ACTIVITY_LOG    = f"{OUTPUT_DIR}/diamond_activity_log.csv"
MINER_SNAPSHOT  = f"{OUTPUT_DIR}/all_miners_latest.json"   # full miner set for day-over-day diff

# Diamond qualification
DIAMOND_MIN_UORE   = 10.0   # at least 10 uORE held
DIAMOND_MIN_HOLD   = 99.99  # held ~100% of lifetime earned (never claimed)
DIAMOND_MIN_DAYS   = 30     # held for at least 1 month (since first_seen)

# Telegram/Discord broadcast targets (from env)
BOT_TOKEN  = PUBLIC_BOT_TOKEN
CHANNEL_ID = PUBLIC_CHANNEL

os.makedirs(OUTPUT_DIR, exist_ok=True)


# ── LOGGING ───────────────────────────────────────────────────────────────────
def log(msg):
    print(f"[{datetime.now(timezone.utc).strftime('%H:%M:%S')}] {msg}", flush=True)


# ── NOTIFICATIONS ─────────────────────────────────────────────────────────────
def send_telegram(msg):
    try:
        requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": CHANNEL_ID, "text": msg, "parse_mode": "Markdown"},
            timeout=10,
        )
        log("Telegram sent!")
    except Exception as e:
        log(f"Telegram error: {e}")


def send_discord(stats):
    try:
        fields = [
            {
                "name": "💎 Diamond Hands",
                "value": (
                    f"**Wallets:** {stats['current_count']:,} "
                    f"({stats['wallet_emoji']} {stats['delta_count']:+d})\n"
                    f"**Holdings:** {stats['current_ore']:,.2f} ORE "
                    f"({stats['ore_emoji']} {stats['delta_ore']:+.2f})\n"
                    f"**Share:** {stats['diamond_share_pct']:.2f}% of treasury"
                ),
                "inline": False,
            },
            {
                "name": "📊 Today's Activity",
                "value": (
                    f"**Folded:** {stats['folded_count']} diamonds\n"
                    f"**New Miners:** {stats['new_miners_count']}\n"
                    f"**Paper Hands:** {stats['paper_hands_count']}"
                ),
                "inline": True,
            },
            {
                "name": "💰 Total Claims",
                "value": (
                    f"**Claims:** {stats['total_claims_count']:,}\n"
                    f"**Amount:** {stats['total_converted']:,.2f} ORE\n"
                    f"**Full:** {stats['full_count']:,} ({stats['full_ore']:,.1f} ORE)\n"
                    f"**Partial:** {stats['partial_count']:,} ({stats['partial_ore']:,.1f} ORE)\n"
                    f"**Redistributed:** {stats['redistributed']:.2f} ORE"
                ),
                "inline": True,
            },
            {
                "name": "🏦 Treasury Totals",
                "value": (
                    f"**Unrefined:** {stats['total_unrefined']:,.2f} "
                    f"({stats['unrefined_emoji']} {stats['delta_unrefined']:+.2f})\n"
                    f"**Refined:** {stats['total_refined']:,.2f} "
                    f"({stats['refined_emoji']} {stats['delta_refined']:+.2f})\n"
                    f"**Total:** {stats['total_treasury']:,.2f} ORE"
                ),
                "inline": False,
            },
            {
                "name": "📈 Today's EOD APY",
                "value": f"**{stats['eod_apy']:.2f}%**",
                "inline": True,
            },
        ]

        top_5_text = ""
        for i, claim in enumerate(stats["top_10"][:5], 1):
            top_5_text += f"{i}. `{claim['wallet'][:8]}...` - {claim['amount']:.2f} ORE\n"
        if top_5_text:
            fields.append({"name": "🏆 Top 5 Claims Today", "value": top_5_text, "inline": False})

        embed = {
            "embeds": [{
                "title": "💎 DIAMOND HANDS - END OF DAY REPORT",
                "description": f"📅 {stats['date']}",
                "color": 3066993,
                "fields": fields,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "footer": {"text": "Diamond: ≥10 unrefined, held 100% (never converted). Exit: claim only."},
            }]
        }
        requests.post(DISCORD_WEBHOOK_URL, json=embed, timeout=10)
        log("Discord sent!")
    except Exception as e:
        log(f"Discord error: {e}")


# ── BLACKLIST ─────────────────────────────────────────────────────────────────
def load_blacklist():
    if os.path.exists(BLACKLIST_FILE):
        with open(BLACKLIST_FILE) as f:
            return set(json.load(f))
    return set()


def save_blacklist(blacklist):
    with open(BLACKLIST_FILE, "w") as f:
        json.dump(list(blacklist), f, indent=2)


# ── MASTER DIAMOND FILE ───────────────────────────────────────────────────────
# Master stores ONLY wallet + date_added — the membership list.
# Live values are always sourced from the RPC scan, never from master.
def load_master_wallets() -> dict:
    """Returns dict: wallet -> date_added. If master missing, starts fresh."""
    if not os.path.exists(MASTER_FILE):
        log("Master not found — starting with empty list")
        return {}
    members = {}
    with open(MASTER_FILE) as f:
        reader = csv.DictReader(f)
        for row in reader:
            members[row["wallet"]] = row.get("date_added", "")
    log(f"Loaded {len(members):,} diamond wallets from master")
    return members


def save_master_wallets(members: dict, current_diamonds: dict):
    """Save wallet + date_added + all live RPC fields."""
    with open(MASTER_FILE, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["wallet", "holdings", "unrefined", "stored_refined",
                         "true_total", "true_refined", "accumulated",
                         "lifetime", "held_pct", "date_added"])
        for wallet, date_added in members.items():
            d = current_diamonds.get(wallet, {})
            writer.writerow([
                wallet,
                f"{d.get('holdings',        0):.8f}",
                f"{d.get('unrefined',       0):.8f}",
                f"{d.get('stored_refined',  0):.8f}",
                f"{d.get('true_total',      0):.8f}",
                f"{d.get('true_refined',    0):.8f}",
                f"{d.get('accumulated',     0):.8f}",
                f"{d.get('lifetime',        0):.8f}",
                f"{d.get('held_pct',        0):.4f}",
                date_added,
            ])
    log(f"Saved master: {len(members):,} diamond wallets")


def load_prev_miner_set() -> set:
    """Load yesterday's full miner pubkey set for new-miner diff."""
    if not os.path.exists(MINER_SNAPSHOT):
        return set()
    try:
        with open(MINER_SNAPSHOT) as f:
            d = json.load(f)
        return set(d.get("wallets", []))
    except Exception:
        return set()


def save_miner_set(wallets, date_str):
    """Persist today's full miner pubkey set (atomic)."""
    tmp = MINER_SNAPSHOT + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"date": date_str, "wallets": sorted(wallets)}, f)
    os.replace(tmp, MINER_SNAPSHOT)


def load_wallet_registry() -> dict:
    """
    Load wallet_registry.json written by orillions.py.
    {addr: {"first_seen": "YYYY-MM-DD", "lifetime_at_entry": float}}
    Used as single source of truth for new-miner detection.
    """
    registry_file = os.path.join(DATA_DIR, "wallet_registry.json")
    if not os.path.exists(registry_file):
        log("wallet_registry.json not found — all wallets will appear new (first run)")
        return {}
    try:
        with open(registry_file) as f:
            reg = json.load(f)
        log(f"Loaded registry: {len(reg):,} wallets")
        return reg
    except Exception as e:
        log(f"Registry load error: {e}")
        return {}


# ── ORILLIONS ─────────────────────────────────────────────────────────────────
def get_all_orillions_wallets() -> set:
    if not os.path.exists(CONVERSIONS_CSV):
        return set()
    wallets = set()
    with open(CONVERSIONS_CSV) as f:
        reader = csv.DictReader(f)
        for row in reader:
            wallets.add(row["wallet"])
    log(f"All-time orillions wallets: {len(wallets):,}")
    return wallets


def get_todays_orillions_wallets(today: str) -> set:
    if not os.path.exists(CONVERSIONS_CSV):
        return set()
    wallets = set()
    with open(CONVERSIONS_CSV) as f:
        reader = csv.DictReader(f)
        for row in reader:
            if row.get("date") == today:
                wallets.add(row["wallet"])
    log(f"Orillions wallets today ({today}): {len(wallets):,}")
    return wallets


def get_todays_conversions(today: str):
    if not os.path.exists(CONVERSIONS_CSV):
        return set(), 0, 0.0, [], {}, {}
    wallets_converted = set()
    all_claims        = []
    wallet_claims     = {}
    # Full vs partial tallies
    claim_stats = {
        "full_count": 0,  "full_ore": 0.0,
        "partial_count": 0, "partial_ore": 0.0,
    }
    with open(CONVERSIONS_CSV) as f:
        reader = csv.DictReader(f)
        for row in reader:
            if row.get("date") != today:
                continue
            try:
                wallet = row["wallet"]
                amount = float(row.get("uore_claimed", 0))
                if amount > 0.01:
                    wallets_converted.add(wallet)
                    all_claims.append({"wallet": wallet, "amount": amount})
                    wallet_claims[wallet] = wallet_claims.get(wallet, 0) + amount
                    # Full/partial tally (claim_type column may be absent on old rows)
                    ctype = (row.get("claim_type") or "").strip().lower()
                    if ctype == "partial":
                        claim_stats["partial_count"] += 1
                        claim_stats["partial_ore"]   += amount
                    else:
                        # default/unknown treated as full (old rows had no partials)
                        claim_stats["full_count"] += 1
                        claim_stats["full_ore"]   += amount
            except Exception:
                continue
    return (wallets_converted, len(all_claims),
            sum(c["amount"] for c in all_claims), all_claims, wallet_claims, claim_stats)


# ── TREASURY ──────────────────────────────────────────────────────────────────
def get_treasury_info():
    """Single RPC call — returns (treasury_factor, total_unrefined, total_refined)."""
    try:
        treasury = Pubkey.find_program_address([b"treasury"], ORE_PROGRAM_ID)[0]
        payload  = {
            "jsonrpc": "2.0", "id": 1,
            "method": "getAccountInfo",
            "params": [str(treasury), {"encoding": "base64", "commitment": "processed"}],
        }
        resp   = requests.post(RPC_URL, json=payload, timeout=10).json()
        result = resp.get("result", {}).get("value")
        if not result:
            return None, None, None
        data            = base64.b64decode(result["data"][0])
        factor          = int.from_bytes(data[16:32], "little")             # V4 miner_rewards_factor
        total_refined   = int.from_bytes(data[32:40], "little") / ORE_DECIMALS
        total_unrefined = int.from_bytes(data[40:48], "little") / ORE_DECIMALS
        return factor, total_unrefined, total_refined
    except Exception as e:
        log(f"Treasury error: {e}")
        return None, None, None


# ── RPC SCAN ──────────────────────────────────────────────────────────────────
def scan_all_miners(treasury_factor: int) -> dict:
    """
    Full RPC scan. Computes true values for every wallet:
      accumulated  = (treasury_factor - miner_factor) / 2^48 * unrefined
      true_refined = stored_refined + accumulated
      true_total   = unrefined + true_refined
      lifetime     = field_528
      held_pct     = true_total / lifetime * 100
    """
    log("Scanning RPC for all miner accounts...")
    payload = {
        "jsonrpc": "2.0", "id": 1,
        "method": "getProgramAccounts",
        "params": [
            str(ORE_PROGRAM_ID),
            {"encoding": "base64", "filters": [{"dataSize": 752}]},
        ],
    }
    resp = requests.post(RPC_URL, json=payload, timeout=60).json()
    if "result" not in resp:
        log(f"RPC Error: {resp.get('error')}")
        return {}

    miners = {}
    for acc in resp.get("result", []):
        try:
            data           = base64.b64decode(acc["account"]["data"][0])
            wallet         = str(Pubkey(data[8:40]))
            miner_factor   = int.from_bytes(data[672:688], "little")          # V4 rewards_factor
            stored_refined = int.from_bytes(data[696:704], "little") / ORE_DECIMALS  # refined_ore
            unrefined      = int.from_bytes(data[704:712], "little") / ORE_DECIMALS  # rewards_ore (uORE)
            lifetime       = int.from_bytes(data[728:736], "little") / ORE_DECIMALS  # lifetime_rewards_ore
            accumulated    = ((treasury_factor - miner_factor) / SCALE) * unrefined
            true_refined   = stored_refined + accumulated
            true_total     = unrefined + true_refined
            holdings       = true_total                        # includes accumulated yield
            held_pct       = (true_total / lifetime * 100) if lifetime > 0 else 0.0
            miners[wallet] = {
                "true_total":   true_total,
                "holdings":     holdings,
                "unrefined":    unrefined,
                "true_refined": true_refined,
                "stored_refined": stored_refined,
                "accumulated":  accumulated,
                "lifetime":     lifetime,
                "held_pct":     held_pct,
            }
        except Exception:
            continue

    log(f"RPC scan complete: {len(miners):,} miner accounts")
    return miners


# ── MAIN ──────────────────────────────────────────────────────────────────────
def main(run_date: str = None, no_tg: bool = False):
    log("=" * 70)
    log("DIAMOND HANDS END OF DAY REPORT")
    now        = datetime.now(timezone.utc)
    today_date = run_date if run_date else now.strftime("%Y-%m-%d")
    log(f"Date: {today_date}{' (backfill)' if run_date else ''}")
    log("=" * 70)

    # ── Load inputs ───────────────────────────────────────────────────────────
    blacklist      = load_blacklist()
    master_wallets = load_master_wallets()

    wallets_converted, total_claims_count, total_converted, all_claims, wallet_claims, claim_stats = \
        get_todays_conversions(today_date)

    todays_orillions   = get_todays_orillions_wallets(today_date)
    all_time_orillions = get_all_orillions_wallets()

    treasury_factor, total_unrefined, total_refined = get_treasury_info()
    if not treasury_factor:
        log("ERROR: Could not fetch treasury factor — aborting.")
        return

    # Full RPC scan with live true_total computation
    current_miners          = scan_all_miners(treasury_factor)
    registry                = load_wallet_registry()

    # ── New Miners = today's miner set − yesterday's miner set ────────────────
    # Pure account-count diff, no uORE/holdings criteria. Every 752-byte miner
    # account that exists today but did not in yesterday's snapshot.
    today_miner_set = set(current_miners.keys())
    prev_miner_set  = load_prev_miner_set()
    if prev_miner_set:
        new_miner_wallets = today_miner_set - prev_miner_set
    else:
        new_miner_wallets = set()   # first run — no baseline, report 0 new
        log("No previous miner snapshot — new miners = 0 this run (baseline set)")
    new_miners = {w: current_miners[w] for w in new_miner_wallets}
    log(f"New miners (today − yesterday): {len(new_miners):,}")

    def days_held(wallet: str) -> int:
        """
        Days the wallet has held its current position.
        Anchored to mining_resumed (last time uORE went 0 → positive), falling
        back to first_seen. Partial claims are allowed and do NOT reset this —
        only a full claim-out clears mining_resumed (orillions handles that).
        last_claim_date is deliberately not used: a partial claimer never
        stopped holding, so their duration should keep accruing.
        """
        reg = registry.get(wallet, {})
        anchor = reg.get("mining_resumed") or reg.get("first_seen")
        if not anchor:
            return 0
        try:
            d0 = datetime.strptime(anchor, "%Y-%m-%d").date()
            d1 = datetime.strptime(today_date, "%Y-%m-%d").date()
            return (d1 - d0).days
        except Exception:
            return 0

    # ── Step 1: Folded Diamonds ──────────────────────────────────────────────
    # A wallet that WAS a diamond (in master) and claimed/exited TODAY.
    folded      = {}   # wallet → claimed amount today (for report)
    folded_data = {}   # wallet → live RPC data at fold time

    for wallet in list(master_wallets.keys()):
        live          = current_miners.get(wallet, {})
        live_holdings = live.get("true_total", 0.0)
        claimed_today = wallet in todays_orillions
        exited_today  = (wallet in current_miners) and (live_holdings < 1.0)

        if claimed_today or exited_today:
            master_wallets.pop(wallet)
            blacklist.add(wallet)
            folded[wallet]      = wallet_claims.get(wallet, 0)
            folded_data[wallet] = live
            log(f"  Folded Diamond: {wallet[:8]}... "
                f"({wallet_claims.get(wallet, 0):.2f} ORE, held {days_held(wallet)}d)")
        elif wallet in all_time_orillions:
            master_wallets.pop(wallet)
            blacklist.add(wallet)
            log(f"  Removed (prior claim): {wallet[:8]}...")

    # ── Step 2: Paper Hands + qualify new Diamonds (silently into master) ─────
    # Paper Hands = new miner today who ALSO claimed today.
    # Diamonds qualify quietly into master (no "new diamond" callout) when they
    # meet: >=10 uORE, ~100% held (never claimed), held >=30 days.
    paper_hands = {}

    for wallet, data in current_miners.items():
        if wallet in master_wallets:
            continue

        is_new_today = wallet in new_miner_wallets

        if is_new_today and wallet in todays_orillions:
            paper_hands[wallet] = wallet_claims.get(wallet, 0)
            log(f"  Paper Hands: {wallet[:8]}... ({wallet_claims.get(wallet, 0):.2f} ORE)")
            continue

        if wallet in all_time_orillions:
            continue  # ever claimed — held_pct would already exclude, but be explicit

        if (data["unrefined"] >= DIAMOND_MIN_UORE
                and data["held_pct"] >= DIAMOND_MIN_HOLD
                and days_held(wallet) >= DIAMOND_MIN_DAYS):
            master_wallets[wallet] = registry.get(wallet, {}).get("first_seen", today_date)
            log(f"  Diamond qualified: {wallet[:8]}... "
                f"({data['unrefined']:.2f} uORE, {data['held_pct']:.1f}% held, "
                f"{days_held(wallet)}d)")

    # ── Step 3: Build current diamonds with LIVE RPC values ──────────────────
    current_diamonds = {}
    for wallet, date_added in list(master_wallets.items()):
        live = current_miners.get(wallet)
        if live and live.get("true_total", 0.0) >= 1.0:
            current_diamonds[wallet] = {**live, "date_added": date_added}
        else:
            master_wallets.pop(wallet, None)
            blacklist.add(wallet)
            ht = live.get("true_total", 0.0) if live else 0.0
            log(f"  Exited (holdings→0): {wallet[:8]}... (true_total={ht:.4f})")

    # Save today's full miner set for tomorrow's new-miner diff
    save_miner_set(today_miner_set, today_date)

    # ── Step 4: Save master and blacklist ────────────────────────────────────
    save_master_wallets(master_wallets, current_diamonds)
    save_blacklist(blacklist)

    # ── Step 5: Save daily EOD file with live values ──────────────────────────
    today_file = f"{OUTPUT_DIR}/diamond_hands_eod_{now.strftime('%Y%m%d')}.csv"
    with open(today_file, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["wallet", "holdings", "unrefined", "stored_refined",
                         "true_total", "true_refined", "accumulated",
                         "lifetime", "held_pct", "date_added", "category"])
        for wallet, d in current_diamonds.items():
            writer.writerow([
                wallet,
                f"{d['holdings']:.8f}",
                f"{d['unrefined']:.8f}",
                f"{d.get('stored_refined', 0):.8f}",
                f"{d['true_total']:.8f}",
                f"{d['true_refined']:.8f}",
                f"{d['accumulated']:.8f}",
                f"{d['lifetime']:.8f}",
                f"{d['held_pct']:.4f}",
                d.get("date_added", ""),
                "Diamond",
            ])
    log(f"Saved EOD snapshot: {os.path.basename(today_file)}")

    # ── Step 6: Activity log ──────────────────────────────────────────────────
    file_exists = os.path.exists(ACTIVITY_LOG)
    with open(ACTIVITY_LOG, "a", newline="") as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow(["date", "activity_type", "wallet",
                             "unrefined", "stored_refined", "holdings",
                             "true_total", "held_pct"])
        for wallet, data in folded_data.items():
            writer.writerow([
                today_date, "folded", wallet,
                f"{data.get('unrefined',       0):.8f}",
                f"{data.get('stored_refined',  0):.8f}",
                f"{data.get('holdings',        0):.8f}",
                f"{folded[wallet]:.8f}", "",
            ])
        for wallet, data in new_miners.items():
            writer.writerow([
                today_date, "new_miner", wallet,
                f"{data['unrefined']:.8f}",
                f"{data.get('stored_refined', 0):.8f}",
                f"{data['holdings']:.8f}",
                f"{data['true_total']:.8f}",
                f"{data['held_pct']:.4f}",
            ])
        for wallet, claimed_amount in paper_hands.items():
            writer.writerow([
                today_date, "paper", wallet,
                "0.00000000", "0.00000000",
                f"{claimed_amount:.8f}", "0.0000",
            ])

    log(f"Activity: {len(folded)} folded, "
        f"{len(new_miners)} new miners, {len(paper_hands)} paper hands")

    # ── Stats ─────────────────────────────────────────────────────────────────
    current_count = len(current_diamonds)
    current_ore   = sum(d["holdings"] for d in current_diamonds.values())
    # Net change = diamonds that newly qualified minus those that folded.
    # Newly qualified = current master entries dated today.
    qualified_today = sum(1 for w, da in current_diamonds.items()
                          if current_diamonds[w].get("date_added") == today_date)
    delta_count   = qualified_today - len(folded)
    delta_ore     = 0.0

    # Load yesterday's ore total from history for delta
    history_file = f"{OUTPUT_DIR}/diamond_ore_history.csv"
    yesterday_ore = 0.0
    if os.path.exists(history_file):
        with open(history_file) as f:
            lines = f.readlines()
            if len(lines) > 1:
                try:
                    yesterday_ore = float(lines[-1].strip().split(",")[1])
                except (ValueError, IndexError):
                    pass
    delta_ore = current_ore - yesterday_ore

    write_header = not os.path.exists(history_file)
    with open(history_file, "a") as f:
        if write_header:
            f.write("date,diamond_ore,diamond_count\n")
        f.write(f"{today_date},{current_ore:.8f},{current_count}\n")

    total_treasury    = 0
    diamond_share_pct = 0
    if total_unrefined and total_refined:
        total_treasury    = total_unrefined + total_refined
        diamond_share_pct = current_ore / total_treasury * 100 if total_treasury else 0

    top_10  = sorted(all_claims, key=lambda x: x["amount"], reverse=True)[:10]

    # EOD APY from treasury_factor delta — protocol yield rate.
    # Compares factor now vs ~24h ago from treasury_factor_history.csv.
    #   yield_rate_24h = (factor_now - factor_24h) / 2^48
    #   apy = yield_rate_24h * 365 * 100
    # This is the exact protocol yield, same for all wallets, no estimation.
    eod_apy = 0
    FACTOR_HISTORY = os.path.join(DATA_DIR, "treasury_factor_history.csv")
    try:
        if os.path.exists(FACTOR_HISTORY):
            from datetime import datetime as _dt, timezone as _tz, timedelta as _td
            rows = []
            with open(FACTOR_HISTORY) as f:
                for row in csv.DictReader(f):
                    ts  = row.get("timestamp", "")
                    fac = row.get("treasury_factor", "")
                    if ts and fac:
                        rows.append((ts, int(fac)))
            rows.sort(key=lambda x: x[0])
            if len(rows) >= 2:
                ts_now, factor_now = rows[-1]
                # find row closest to 24h before the latest
                dt_now   = _dt.strptime(ts_now, "%Y-%m-%d %H:%M:%S")
                cutoff   = (dt_now - _td(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
                older    = [r for r in rows if r[0] <= cutoff]
                ts_old, factor_old = older[-1] if older else rows[0]
                # hours actually spanned (handles <24h history)
                dt_old   = _dt.strptime(ts_old, "%Y-%m-%d %H:%M:%S")
                hours    = max((dt_now - dt_old).total_seconds() / 3600, 0.001)
                if factor_now > factor_old:
                    yield_rate = (factor_now - factor_old) / SCALE
                    eod_apy    = (yield_rate / (hours / 24)) * 365 * 100
                    log(f"EOD APY (treasury factor): {eod_apy:.2f}% over {hours:.1f}h")
    except Exception as e:
        log(f"WARNING: factor APY failed ({e}), trying fallback")
    if eod_apy == 0 and total_unrefined and total_unrefined > 0:
        eod_apy = (total_converted * 0.1 / total_unrefined) * 365 * 100
        log(f"EOD APY (fallback live calc): {eod_apy:.2f}%")

    # Treasury history
    treasury_history_file = f"{OUTPUT_DIR}/treasury_history.csv"
    yesterday_unrefined = yesterday_refined = 0.0
    if os.path.exists(treasury_history_file):
        with open(treasury_history_file) as f:
            lines = f.readlines()
            if len(lines) > 1:
                parts = lines[-1].strip().split(",")
                if len(parts) >= 3:
                    try:
                        yesterday_unrefined = float(parts[1])
                        yesterday_refined   = float(parts[2])
                    except ValueError:
                        pass

    write_header = not os.path.exists(treasury_history_file)
    with open(treasury_history_file, "a") as f:
        if write_header:
            f.write("date,total_unrefined,total_refined\n")
        f.write(f"{today_date},{total_unrefined or 0},{total_refined or 0}\n")

    delta_unrefined = (total_unrefined or 0) - yesterday_unrefined
    delta_refined   = (total_refined   or 0) - yesterday_refined
    delta_count_display = delta_count

    log(f"Diamond count: {current_count:,} ({delta_count_display:+d} net today)")
    log(f"Diamond ORE:   {yesterday_ore:,.2f} → {current_ore:,.2f} ({delta_ore:+.2f})")

    # ── Notifications ─────────────────────────────────────────────────────────
    wallet_emoji    = "🟢" if delta_count_display >= 0 else "🔴"
    ore_emoji       = "🟢" if delta_ore           >= 0 else "🔴"
    unrefined_emoji = "🟢" if delta_unrefined     >= 0 else "🔴"
    refined_emoji   = "🟢" if delta_refined       >= 0 else "🔴"

    top_10_text = ""
    for i, claim in enumerate(top_10, 1):
        top_10_text += f"{i}. `{claim['wallet'][:8]}...` - {claim['amount']:.2f} ORE\n"

    msg = f"""💎 *DIAMOND HANDS - END OF DAY REPORT*
📅 {today_date}
━━━━━━━━━━━━━━━━━━━━

*Diamond Hands:* (≥10 uORE, held 100%, ≥30 days; exit: claim)
💎 Wallets: {current_count:,} ({wallet_emoji} {delta_count_display:+d})
📊 Holdings: {current_ore:,.2f} ORE ({ore_emoji} {delta_ore:+.2f})
📈 Share: {diamond_share_pct:.2f}% of treasury

*Today's Activity:*
😢 Folded: {len(folded)} diamonds (claimed/exited today)
✨ New Miners: {len(new_miners)} (new accounts vs yesterday)
📄 Paper Hands: {len(paper_hands)} (new today + claimed same day)

*Total Claims Today:*
⛏️ Claims: {total_claims_count:,}
💰 Amount: {total_converted:,.2f} ORE
🔴 Full: {claim_stats['full_count']:,} claims ({claim_stats['full_ore']:,.2f} ORE)
🟡 Partial: {claim_stats['partial_count']:,} claims ({claim_stats['partial_ore']:,.2f} ORE)
🔄 Redistributed: {total_converted * 0.1:.2f} ORE (10%)

*Treasury Totals:*
🏦 Unrefined: {total_unrefined:,.2f} ({unrefined_emoji} {delta_unrefined:+.2f})
💎 Refined: {total_refined:,.2f} ({refined_emoji} {delta_refined:+.2f})
📊 Total: {total_treasury:,.2f} ORE

*Today's EOD APY:*
📈 {eod_apy:.2f}%

*Top 10 Claims Today:*
{top_10_text}"""

    if not no_tg:
        send_telegram(msg)
        send_discord({
        "date": today_date,
        "current_count": current_count,              "delta_count": delta_count_display,
        "wallet_emoji": wallet_emoji,                "current_ore": current_ore,
        "delta_ore": delta_ore,                      "ore_emoji": ore_emoji,
        "diamond_share_pct": diamond_share_pct,
        "folded_count": len(folded),
        "new_miners_count": len(new_miners),
        "paper_hands_count": len(paper_hands),
        "total_claims_count": total_claims_count,
        "total_converted": total_converted,
        "full_count": claim_stats["full_count"],     "full_ore": claim_stats["full_ore"],
        "partial_count": claim_stats["partial_count"], "partial_ore": claim_stats["partial_ore"],
        "redistributed": total_converted * 0.1,
        "total_unrefined": total_unrefined or 0,     "delta_unrefined": delta_unrefined,
        "unrefined_emoji": unrefined_emoji,
        "total_refined": total_refined or 0,         "delta_refined": delta_refined,
        "refined_emoji": refined_emoji,              "total_treasury": total_treasury,
        "eod_apy": eod_apy,                          "top_10": top_10,
    })

    log("=" * 70)


if __name__ == "__main__":
    import time, sys, argparse

    parser = argparse.ArgumentParser(description="Diamond Hands EOD Report")
    parser.add_argument("--date", type=str, default=None,
                        help="Run for specific date YYYY-MM-DD (default: today UTC)")
    parser.add_argument("--no-tg", action="store_true",
                        help="Skip Telegram notification only (Discord still sends)")
    args = parser.parse_args()

    # Ensure env vars are set even when launched from cron (bare environment)
    os.environ.setdefault("TG_BOT_TOKEN",    BOT_TOKEN)
    os.environ.setdefault("TG_CHAT_ID",      CHANNEL_ID)
    os.environ.setdefault("DISCORD_WEBHOOK", DISCORD_WEBHOOK_URL)

    MAX_RETRIES = 3 if not args.date else 1   # no retries for manual backfill
    RETRY_DELAY = 120

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            log(f"Attempt {attempt}/{MAX_RETRIES}")
            main(run_date=args.date, no_tg=args.no_tg)
            sys.exit(0)
        except Exception as e:
            log(f"ERROR on attempt {attempt}: {e}")
            import traceback; traceback.print_exc()
            if attempt < MAX_RETRIES:
                log(f"Retrying in {RETRY_DELAY}s...")
                time.sleep(RETRY_DELAY)

    # All retries exhausted — send failure alert
    log("ALL ATTEMPTS FAILED")
    try:
        requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": CHANNEL_ID,
                  "text": f"❌ Diamond EOD FAILED on {datetime.now(timezone.utc).strftime('%Y-%m-%d')} "
                          f"after {MAX_RETRIES} attempts. Check eod.log"},
            timeout=10,
        )
    except Exception:
        pass
    sys.exit(1)

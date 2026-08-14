"""
ORE V3 Telegram Bot with Wallet Management
Interactive bot for checking ORE balances and managing wallets

Commands:
/balance - Check all wallet balances (full portfolio summary)
/wallet1 - Check wallet 1 only
/wallet2 - Check wallet 2 only  
/wallet3 - Check wallet 3 only
/addwallet <address> <name> - Add a new wallet
/removewallet <name_or_address> - Remove a wallet
/listwallet - List all wallets
/price - Check ORE price
/help - Show available commands
/start - Welcome message

Installation:
pip install python-telegram-bot requests solders
"""

import requests
import httpx
import base64
import json
import csv
import re
import time
from solders.pubkey import Pubkey
from typing import Dict, List, Tuple
from telegram import Update, BotCommand, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, 
    CommandHandler, 
    ContextTypes, 
    ConversationHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters
)
from datetime import datetime
import os
import asyncio
from zoneinfo import ZoneInfo
import pytz
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

# Timezone
EST = ZoneInfo("America/New_York")

# Conversation states
WAITING_ADDRESS, WAITING_NAME = range(2)
WAITING_REMOVE_CONFIRMATION = 2
WAITING_ALERT_ACTION, WAITING_ALERT_INTERVAL = range(3, 5)
WAITING_CUSTOM_OREGAIN = 6

# -------------------------
# CONFIG
# -------------------------
from config import (
    RPC_URL, ORE_PROGRAM_ID as ORE_PROGRAM_ID_STR,
    PERSONAL_BOT_TOKEN, ADMIN_ID, WALLETS,
)

TELEGRAM_TOKEN = PERSONAL_BOT_TOKEN

# Data directory (override with DATA_DIR env var; defaults to ./data)
DATA_DIR = os.environ.get("DATA_DIR", "./data")
os.makedirs(DATA_DIR, exist_ok=True)

WALLETS_DIR           = os.path.join(DATA_DIR, "user_wallets")   # per-user wallets
ALERTS_DIR            = os.path.join(DATA_DIR, "user_alerts")    # alert settings
ORE_BALANCE_STATE_DIR = os.path.join(DATA_DIR, "user_ore_balance")
ORILLIONS_STATE_FILE  = os.path.join(DATA_DIR, "public_whale_state.json")
WHALE_STATE_FILE      = os.path.join(DATA_DIR, "whale_conversion_state.json")
ACCESS_CONTROL_DIR    = os.path.join(DATA_DIR, "user_access")    # access permissions

# ORE Program
ORE_PROGRAM_ID = Pubkey.from_string(ORE_PROGRAM_ID_STR)
ORE_DECIMALS = 100_000_000_000
SCALE = 2**48  # V4 Numeric fixed-point scale (was 2^112 in V3)

# -------------------------
# USER-SPECIFIC WALLET STORAGE
# -------------------------
# Track last balance check round per user
LAST_BALANCE_CHECK = {}  # Format: {user_id: round_number}

def get_user_wallet_file(user_id: int) -> str:
    """Get wallet file path for specific user"""
    os.makedirs(WALLETS_DIR, exist_ok=True)
    return f"{WALLETS_DIR}/user_{user_id}.json"

def load_user_wallets(user_id: int) -> Dict:
    """Load wallets for specific user"""
    try:
        wallet_file = get_user_wallet_file(user_id)
        if os.path.exists(wallet_file):
            with open(wallet_file, 'r') as f:
                return json.load(f)
        else:
            return {}
    except Exception as e:
        print(f"Error loading wallets for user {user_id}: {e}")
        return {}

def save_user_wallets(user_id: int, wallets_dict: Dict):
    """Save wallets for specific user"""
    try:
        wallet_file = get_user_wallet_file(user_id)
        with open(wallet_file, 'w') as f:
            json.dump(wallets_dict, f, indent=2)
    except Exception as e:
        print(f"Error saving wallets for user {user_id}: {e}")

# -------------------------
# ALERT SETTINGS STORAGE
# -------------------------
def get_user_alert_file(user_id: int) -> str:
    """Get alert settings file path for specific user"""
    os.makedirs(ALERTS_DIR, exist_ok=True)
    return f"{ALERTS_DIR}/user_{user_id}_alert.json"

def load_user_alert(user_id: int) -> Dict:
    """Load alert settings for specific user"""
    try:
        alert_file = get_user_alert_file(user_id)
        if os.path.exists(alert_file):
            with open(alert_file, 'r') as f:
                return json.load(f)
        else:
            return {"enabled": False, "interval_minutes": 60}
    except Exception as e:
        print(f"Error loading alert for user {user_id}: {e}")
        return {"enabled": False, "interval_minutes": 60}

def save_user_alert(user_id: int, alert_settings: Dict):
    """Save alert settings for specific user"""
    try:
        alert_file = get_user_alert_file(user_id)
        with open(alert_file, 'w') as f:
            json.dump(alert_settings, f, indent=2)
    except Exception as e:
        print(f"Error saving alert for user {user_id}: {e}")

# -------------------------
# SOLANA RPC FUNCTIONS
# -------------------------
def get_account_data(pubkey):
    """Fetch account data from Solana RPC."""
    try:
        r = requests.post(
            RPC_URL,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "getAccountInfo",
                "params": [str(pubkey), {"encoding": "base64"}],
            },
            timeout=15,
        ).json()
        v = r.get("result", {}).get("value")
        if not v:
            return None
        return base64.b64decode(v["data"][0])
    except Exception as e:
        print(f"Error fetching account data: {e}")
        return None

def miner_pda(wallet):
    """Derive Miner PDA."""
    pk = Pubkey.from_string(wallet)
    return Pubkey.find_program_address([b"miner", bytes(pk)], ORE_PROGRAM_ID)[0]

def stake_pda(wallet):
    """Derive Stake PDA."""
    pk = Pubkey.from_string(wallet)
    return Pubkey.find_program_address([b"stake", bytes(pk)], ORE_PROGRAM_ID)[0]

def treasury_pda():
    """Derive Treasury PDA."""
    return Pubkey.find_program_address([b"treasury"], ORE_PROGRAM_ID)[0]

class Miner:
    """MinerV4 account parser (dataSize=752)."""
    def __init__(self, d):
        if d and len(d) >= 752:
            self.miner_factor = int.from_bytes(d[672:688], "little")  # rewards_factor (u128, 2^48)
            self.refined   = int.from_bytes(d[696:704], "little")     # ore_refined (stored rORE)
            self.unrefined = int.from_bytes(d[704:712], "little")     # rewards_ore (uORE)
            # Lifetime stats
            self.lifetime_ore_earned   = int.from_bytes(d[728:736], "little") / 100_000_000_000
            self.lifetime_sol_deployed = int.from_bytes(d[736:744], "little") / 1_000_000_000
            self.lifetime_sol_won      = int.from_bytes(d[744:752], "little") / 1_000_000_000
            # Mining status - check deployed array
            self.is_mining = self._check_mining_status(d)
        else:
            self.miner_factor = 0
            self.unrefined = 0
            self.refined = 0
            self.lifetime_sol_won = 0
            self.lifetime_ore_earned = 0
            self.lifetime_sol_deployed = 0
            self.is_mining = False
    
    def _check_mining_status(self, d):
        """
        Mining = any SOL deployed in the current round.
        V4 MinerV4 layout: sol/deployed[25] array at bytes [64:264] (25 × u64).
        If any square has SOL deployed, the wallet is active this round.
        """
        try:
            deployed_total = 0
            for i in range(25):
                off = 64 + i * 8
                deployed_total += int.from_bytes(d[off:off+8], 'little')
            return deployed_total > 0
        except Exception as e:
            print(f"  ❌ Mining status check error: {e}")
            return False

class Stake:
    """Stake account parser."""
    def __init__(self, d):
        if d and len(d) >= 48:
            self.balance = int.from_bytes(d[40:48], "little")
        else:
            self.balance = 0

API_BASE_URL      = "http://localhost:8081"
ALL_BALANCES_URL  = f"{API_BASE_URL}/api/all_balances"
ALL_BALANCES_CSV  = os.path.join(DATA_DIR, "all_balances.csv")
LIVE_GAP_SECONDS  = 300   # 5 min — matches ore-mining.html LIVE_GAP_MS

# ── IN-MEMORY CACHE — preloaded at startup, refreshed every 60s in background ──
# /balance does 6 dict lookups into this — response in milliseconds
import threading
_api_cache: Dict     = {}
_api_cache_lock      = threading.Lock()
_cache_ready         = threading.Event()   # set when first load completes
API_CACHE_REFRESH    = 60                  # seconds between background refreshes


USER_WALLETS_DIR = os.path.join(DATA_DIR, "user_wallets")


def _get_registered_wallets() -> set:
    """Collect all unique wallet addresses registered by any bot user."""
    wallets = set()
    try:
        for fname in os.listdir(USER_WALLETS_DIR):
            # Only user wallet files — skip last_balance, balance_state etc
            if not fname.startswith("user_") or "_last_" in fname or "_balance_" in fname:
                continue
            path = os.path.join(USER_WALLETS_DIR, fname)
            try:
                with open(path) as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    wallets.update(data.keys())
            except Exception:
                continue
    except Exception as e:
        print(f"  ⚠️ Could not read user wallets dir: {e}")
    return wallets


def _build_cache() -> Dict:
    """Read only registered bot wallets from all_balances.csv. Much faster than 21k rows."""
    registered = _get_registered_wallets()
    if not registered:
        print("  ⚠️ No registered wallets found")
        return {}
    result = {}
    try:
        with open(ALL_BALANCES_CSV, newline="") as f:
            for row in csv.DictReader(f):
                w = row.get("wallet", "").strip()
                if w and w in registered:
                    result[w] = row
                    if len(result) == len(registered):
                        break  # found all, stop scanning
    except Exception as e:
        print(f"  ⚠️ Cache build failed: {e}")
    print(f"  📂 Cache: {len(result)}/{len(registered)} registered wallets found")
    return result


def _cache_refresher():
    """Background thread — rebuilds cache every 60s."""
    global _api_cache
    while True:
        fresh = _build_cache()
        if fresh:
            with _api_cache_lock:
                _api_cache = fresh
            if not _cache_ready.is_set():
                print(f"  ✅ Cache ready: {len(fresh)} wallets")
                _cache_ready.set()
        elif not _cache_ready.is_set():
            # No wallets registered yet — still mark ready so bot doesn't hang
            _cache_ready.set()
        time.sleep(API_CACHE_REFRESH)


# Start background refresher immediately
_t = threading.Thread(target=_cache_refresher, daemon=True)
_t.start()


def _load_api_cache() -> Dict:
    """
    Return in-memory cache. Waits up to 10s on first call if cache not ready.
    After that always instant — background thread keeps it fresh.
    """
    if not _cache_ready.is_set():
        _cache_ready.wait(timeout=10)
    with _api_cache_lock:
        return dict(_api_cache)


def _parse_api_row(wallet: str, row: Dict) -> Dict:
    """Parse a row from all_balances.csv API response into wallet dict."""
    try:
        unrefined = float(row.get("uore", row.get("unrefined_ore", 0)))
        refined   = float(row.get("refined_ore", 0))
        total     = float(row.get("true_total_ore", unrefined + refined))
        lore      = float(row.get("lifetime_ore_earned", 0))
        ldep      = float(row.get("lifetime_sol_deployed", 0))
        lwon      = float(row.get("lifetime_sol_won", 0))

        # Mining status from last_updated timestamp
        is_mining = False
        ts_str = row.get("last_updated", "")
        if ts_str:
            try:
                from datetime import timezone as tz
                dt  = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz.utc)
                age = (datetime.now(tz.utc) - dt).total_seconds()
                is_mining = age <= LIVE_GAP_SECONDS
            except Exception:
                pass

        return {
            "wallet": wallet, "unrefined": unrefined,
            "refined": refined, "total": total,
            "lifetime_sol_won": lwon,
            "lifetime_ore_earned": lore,
            "lifetime_sol_deployed": ldep,
            "is_mining": is_mining, "error": None, "status": "active",
            "source": "api",
        }
    except Exception as e:
        return _error_result(wallet, str(e))


def _get_wallet_balances_rpc(wallet: str) -> Dict:
    """Direct RPC fallback — used when wallet not in API (uORE < 1 or just claimed)."""
    try:
        miner_data = get_account_data(miner_pda(wallet))
        if not miner_data:
            return {**_error_result(wallet), "status": "inactive"}

        miner = Miner(miner_data)

        treasury_data = get_account_data(treasury_pda())
        if treasury_data and len(treasury_data) >= 32:
            treasury_factor    = int.from_bytes(treasury_data[16:32], "little")  # V4 rewards_factor
            unrefined          = miner.unrefined / ORE_DECIMALS
            stored_refined     = miner.refined   / ORE_DECIMALS
            factor_diff        = treasury_factor - miner.miner_factor
            accumulated        = (factor_diff / SCALE) * unrefined if factor_diff > 0 else 0.0
            refined            = stored_refined + accumulated
            total              = unrefined + refined
        else:
            unrefined = miner.unrefined / ORE_DECIMALS
            refined   = miner.refined   / ORE_DECIMALS
            total     = unrefined + refined

        is_mining = check_recent_mining_activity(wallet, unrefined)

        return {
            "wallet": wallet, "unrefined": unrefined,
            "refined": refined, "total": total,
            "lifetime_sol_won":      miner.lifetime_sol_won,
            "lifetime_ore_earned":   miner.lifetime_ore_earned,
            "lifetime_sol_deployed": miner.lifetime_sol_deployed,
            "is_mining": is_mining, "error": None, "status": "active",
            "source": "rpc",
        }
    except Exception as e:
        return _error_result(wallet, str(e))


def _error_result(wallet: str, error: str = None) -> Dict:
    return {
        "wallet": wallet, "unrefined": 0, "refined": 0, "total": 0,
        "lifetime_sol_won": 0, "lifetime_ore_earned": 0,
        "lifetime_sol_deployed": 0, "is_mining": False,
        "error": error, "status": "error", "source": "none",
    }


def get_wallet_balances(wallet: str) -> Dict:
    """
    API-first balance fetch with RPC fallback.
    1. Try Flask API (all_balances.csv) — fast, no RPC, 60s fresh
    2. If wallet missing (uORE < 1 threshold or just claimed) → direct RPC
    """
    cache = _load_api_cache()
    if wallet in cache:
        result = _parse_api_row(wallet, cache[wallet])
        print(f"  ✅ {wallet[:4]}...{wallet[-4:]}: API hit "
              f"(uORE={result['unrefined']:.4f}, mining={result['is_mining']})")
        return result

    # Not in API — wallet below 1 uORE threshold or just claimed
    print(f"  🔄 {wallet[:4]}...{wallet[-4:]}: not in API, falling back to RPC")
    result = _get_wallet_balances_rpc(wallet)
    result["source"] = "rpc"
    return result

def check_recent_mining_activity(wallet: str, current_unrefined: float) -> bool:
    """
    Mirrors ore-mining.html session logic:
    A wallet is LIVE (mining) if its last row in all_balances_history.csv
    was written within the last 5 minutes (LIVE_GAP_MS = 300s).

    all_balances.csv is a snapshot (1 row per wallet, overwritten every 60s)
    so we use all_balances_history.csv which retains timestamped rows.
    Falls back to all_balances.csv last_updated if history is unavailable.
    """
    LIVE_GAP_SECONDS = 300   # 5 minutes — matches ore-mining.html LIVE_GAP_MS

    # ── Try history file first ────────────────────────────────────────────────
    history_file = os.path.join(DATA_DIR, "all_balances_history.csv")
    try:
        if os.path.exists(history_file):
            import csv as csv_module
            last_ts = None
            with open(history_file, 'r') as f:
                for r in csv_module.DictReader(f):
                    if r.get('wallet', '').strip() == wallet:
                        ts_str = r.get('timestamp') or r.get('last_updated', '')
                        if ts_str:
                            last_ts = ts_str
            if last_ts:
                try:
                    from datetime import timezone
                    dt = datetime.strptime(last_ts, "%Y-%m-%d %H:%M:%S")
                    dt = dt.replace(tzinfo=timezone.utc)
                    age = (datetime.now(timezone.utc) - dt).total_seconds()
                    is_mining = age <= LIVE_GAP_SECONDS
                    print(f"  📋 {wallet[:4]}...{wallet[-4:]}: last_seen {age:.0f}s ago | mining={is_mining}")
                    return is_mining
                except Exception:
                    pass
    except Exception as e:
        print(f"  ⚠️ History check error: {e}")

    # ── Fallback: all_balances.csv last_updated ───────────────────────────────
    snapshot_file = os.path.join(DATA_DIR, "all_balances.csv")
    try:
        if os.path.exists(snapshot_file):
            import csv as csv_module
            with open(snapshot_file, 'r') as f:
                for r in csv_module.DictReader(f):
                    if r.get('wallet', '').strip() == wallet:
                        ts_str = r.get('last_updated', '')
                        if ts_str:
                            from datetime import timezone
                            dt = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
                            dt = dt.replace(tzinfo=timezone.utc)
                            age = (datetime.now(timezone.utc) - dt).total_seconds()
                            is_mining = age <= LIVE_GAP_SECONDS
                            print(f"  📋 {wallet[:4]}...{wallet[-4:]}: snapshot {age:.0f}s ago | mining={is_mining}")
                            return is_mining
    except Exception as e:
        print(f"  ⚠️ Snapshot check error: {e}")

    return False

def calculate_deltas(user_id: int, wallet_data: List[Dict]) -> List[Dict]:
    """Calculate deltas from last /balance call using round number"""
    global LAST_BALANCE_CHECK
    csv_file = os.path.join(DATA_DIR, "ore_portfolio_history.csv")
    
    wallet_data_with_deltas = []
    
    # Get last balance check round for this user
    last_check_round = LAST_BALANCE_CHECK.get(user_id)
    
    for wallet in wallet_data:
        wallet_address = wallet["wallet"]
        
        # Try to get entry from last /balance call
        try:
            if os.path.exists(csv_file) and last_check_round is not None:
                with open(csv_file, 'r') as f:
                    import csv as csv_module
                    reader = csv_module.DictReader(f)
                    
                    # Find entry matching wallet and round from last check
                    last_entry = None
                    for row in reader:
                        if (row.get('wallet_address') == wallet_address and 
                            row.get('round_number') == str(last_check_round)):
                            last_entry = row
                            break
                    
                    if last_entry:
                        prev_unrefined = float(last_entry.get('unrefined_ore', 0))
                        prev_refined = float(last_entry.get('refined_ore', 0))
                        prev_total = prev_unrefined + prev_refined
                        
                        deltas = {
                            "unrefined_delta": wallet["unrefined"] - prev_unrefined,
                            "refined_delta": wallet["refined"] - prev_refined,
                            "total_delta": wallet["total"] - prev_total
                        }
                    else:
                        # No entry found for last check round
                        deltas = {
                            "unrefined_delta": 0,
                            "refined_delta": 0,
                            "total_delta": 0
                        }
            else:
                # First time calling /balance for this user
                deltas = {
                    "unrefined_delta": 0,
                    "refined_delta": 0,
                    "total_delta": 0
                }
        except Exception as e:
            print(f"Error reading CSV for deltas: {e}")
            deltas = {
                "unrefined_delta": 0,
                "refined_delta": 0,
                "total_delta": 0
            }
        
        # Merge wallet data with deltas
        wallet_with_delta = {**wallet, **deltas}
        wallet_data_with_deltas.append(wallet_with_delta)
    
    return wallet_data_with_deltas

def update_last_balance_check(user_id: int):
    """Update last balance check round for user"""
    global LAST_BALANCE_CHECK
    csv_file = os.path.join(DATA_DIR, "ore_portfolio_history.csv")
    
    try:
        if os.path.exists(csv_file):
            with open(csv_file, 'r') as f:
                import csv as csv_module
                reader = csv_module.DictReader(f)
                rows = list(reader)
                if rows:
                    # Get most recent round number
                    latest_round = rows[-1].get('round_number')
                    if latest_round:
                        LAST_BALANCE_CHECK[user_id] = int(latest_round)
    except Exception as e:
        print(f"Error updating last balance check: {e}")

def get_ore_price() -> Tuple[float, float, float, float, str]:
    """Fetch ORE and SOL prices from CoinGecko."""
    try:
        url = "https://api.coingecko.com/api/v3/simple/price"
        params = {
            "ids": "ore,solana",
            "vs_currencies": "usd",
            "include_24hr_change": "true"
        }
        
        response = requests.get(url, params=params, timeout=10)
        data = response.json()
        
        ore_price = data.get("ore", {}).get("usd", 0)
        ore_change = data.get("ore", {}).get("usd_24h_change", 0)
        sol_price = data.get("solana", {}).get("usd", 0)
        sol_change = data.get("solana", {}).get("usd_24h_change", 0)
        
        return ore_price, ore_change, sol_price, sol_change, None
    
    except Exception as e:
        return 0, 0, 0, 0, f"Error: {str(e)}"

# -------------------------
# -------------------------
# CSV BALANCE READER (matches ore-mining.html logic)
# -------------------------
def read_all_balances_csv(wallet_addresses: list) -> dict:
    """
    Read all_balances.csv and return latest row per wallet.
    Returns: { address: { uore, refined, total, sol_deployed, sol_won,
                           net_sol, lifetime_ore, last_updated } }
    net_sol is taken directly from net_sol_loss column (same as dashboard).
    """
    csv_file = os.path.join(DATA_DIR, "all_balances.csv")
    result = {}
    addr_set = set(wallet_addresses)
    try:
        if not os.path.exists(csv_file):
            return result
        import csv as csv_module
        with open(csv_file, newline="") as f:
            for row in csv_module.DictReader(f):
                addr = row.get("wallet", "").strip()
                if addr not in addr_set:
                    continue
                result[addr] = {
                    "uore":         float(row.get("uore", 0) or 0),
                    "refined":      float(row.get("refined_ore", 0) or 0),
                    "total":        float(row.get("true_total_ore", 0) or 0),
                    "sol_deployed": float(row.get("lifetime_sol_deployed", 0) or 0),
                    "sol_won":      float(row.get("lifetime_sol_won", 0) or 0),
                    "net_sol":      float(row.get("net_sol_loss", 0) or 0),
                    "lifetime_ore": float(row.get("lifetime_ore_earned", 0) or 0),
                    "last_updated": row.get("last_updated", "").strip(),
                }
    except Exception as e:
        print(f"Error reading all_balances.csv: {e}")
    return result

def calc_cost_per_ore(net_sol: float, lifetime_ore: float, total: float) -> float:
    """
    Dashboard logic: denominator = max(lifetime_ore, total)
    Handles both claimers (lifetime_ore > total) and holders (total >= lifetime_ore)
    """
    denom = max(lifetime_ore, total)
    return net_sol / denom if denom > 0 else 0

def calc_pnl(total: float, lifetime_ore: float, net_sol: float,
             ore_price: float, sol_price: float):
    """
    Dashboard P&L logic:
    ore_base = max(total, lifetime_ore)  — covers claimers + holders
    pnl_sol  = ore_base * (ore_price / sol_price) - net_sol
    pnl_usd  = pnl_sol * sol_price
    """
    if not ore_price or not sol_price:
        return 0.0, 0.0
    ore_base = max(total, lifetime_ore)
    pnl_sol  = ore_base * (ore_price / sol_price) - net_sol
    pnl_usd  = pnl_sol * sol_price
    return pnl_sol, pnl_usd

# REPORT GENERATORS (Matching ore_hit.py)
# -------------------------
def generate_portfolio_summary(user_id: int, wallet_data: List[Dict], ore_price: float, ore_change: float, sol_price: float, sol_change: float) -> str:
    """Generate full portfolio summary using ore-mining.html logic from all_balances.csv"""
    WALLET_NAMES = load_user_wallets(user_id)
    wallet_addresses = list(WALLET_NAMES.keys())

    # Use API cache as single source of truth — same data as dashboard
    # Falls back to direct CSV read if API unavailable
    api_data = _load_api_cache()

    # Build csv_balances from API cache, fall back to direct CSV read
    csv_balances = {}
    for addr in wallet_addresses:
        if addr in api_data:
            row = api_data[addr]
            csv_balances[addr] = {
                "uore":         float(row.get("uore", 0) or 0),
                "refined":      float(row.get("refined_ore", 0) or 0),
                "total":        float(row.get("true_total_ore", 0) or 0),
                "sol_deployed": float(row.get("lifetime_sol_deployed", 0) or 0),
                "sol_won":      float(row.get("lifetime_sol_won", 0) or 0),
                "net_sol":      float(row.get("net_sol_loss", 0) or 0),
                "lifetime_ore": float(row.get("lifetime_ore_earned", 0) or 0),
                "last_updated": row.get("last_updated", "").strip(),
            }
    # Fill missing wallets from direct CSV (below 1 uORE threshold)
    missing = [a for a in wallet_addresses if a not in csv_balances]
    if missing:
        csv_balances.update(read_all_balances_csv(missing))

    # Price change indicators
    ore_indicator = "🟢" if ore_change >= 0 else "🔴"
    sol_indicator = "🟢" if sol_change >= 0 else "🔴"

    report = f"""📊 <b>ORE PORTFOLIO SUMMARY</b>
📅 {datetime.now(EST).strftime('%Y-%m-%d %H:%M:%S EST')}
━━━━━━━━━━━━━━━━━━━━━━━

💰 <b>MARKET PRICES</b>
ORE: ${ore_price:.6f} {ore_indicator} {ore_change:+.2f}%
SOL: ${sol_price:.2f} {sol_indicator} {sol_change:+.2f}%

━━━━━━━━━━━━━━━━━━━━━━━
<b>WALLET BALANCES</b>

"""

    # Portfolio accumulators
    tot_uore = tot_refined = tot_total = 0.0
    tot_deployed = tot_won = tot_net = tot_lifetime_ore = 0.0
    last_updated = ""

    for w in wallet_data:
        addr        = w["wallet"]
        wallet_name = WALLET_NAMES.get(addr, "Unknown")
        wallet_short = addr[:4] + "..." + addr[-4:]

        b = csv_balances.get(addr)

        # Mining status from last_updated timestamp (same as ore-mining.html LIVE_GAP_MS)
        is_mining = False
        if b and b.get("last_updated"):
            try:
                from datetime import timezone as tz
                dt  = datetime.strptime(b["last_updated"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz.utc)
                age = (datetime.now(tz.utc) - dt).total_seconds()
                is_mining = age <= LIVE_GAP_SECONDS
            except Exception:
                pass
        elif w.get("is_mining"):
            is_mining = True   # RPC fallback provided mining status

        mining_emoji = "⛏️" if is_mining else "💤"

        if w["error"]:
            report += f"""⚫ <b>{wallet_name}</b> ({wallet_short})
   ❌ Error fetching data

"""
            continue

        if not b:
            report += f"""{mining_emoji} <b>{wallet_name}</b> ({wallet_short})
   ℹ️ No data in CSV yet

"""
            continue

        # Per-wallet metrics using dashboard logic
        cost_sol = calc_cost_per_ore(b["net_sol"], b["lifetime_ore"], b["total"])
        pnl_sol, pnl_usd = calc_pnl(b["total"], b["lifetime_ore"], b["net_sol"], ore_price, sol_price)
        pnl_icon = "🟢" if pnl_sol >= 0 else "🔴"
        net_sign = "-" if b["net_sol"] > 0 else "+"
        net_display = f"{net_sign}{abs(b['net_sol']):.4f}"

        report += f"""{mining_emoji} <b>{wallet_name}</b> ({wallet_short})
   Unrefined: <b>{b['uore']:.4f}</b> ORE
   Refined:   {b['refined']:.4f} ORE
   Total:     <b>{b['total']:.4f}</b> ORE

   SOL Deployed: {b['sol_deployed']:.4f}
   SOL Won:      {b['sol_won']:.4f}
   Net SOL:      {net_display}
   Cost/ORE:     {cost_sol:.4f} SOL
   P&L: {pnl_icon} {'+' if pnl_sol >= 0 else ''}{pnl_sol:.4f} SOL (${pnl_usd:+,.2f})

"""

        # Accumulate totals
        tot_uore         += b["uore"]
        tot_refined      += b["refined"]
        tot_total        += b["total"]
        tot_deployed     += b["sol_deployed"]
        tot_won          += b["sol_won"]
        tot_net          += b["net_sol"]
        tot_lifetime_ore += b["lifetime_ore"]
        if not last_updated:
            last_updated = b["last_updated"]

    # Portfolio totals
    tot_cost_sol = calc_cost_per_ore(tot_net, tot_lifetime_ore, tot_total)
    tot_pnl_sol, tot_pnl_usd = calc_pnl(tot_total, tot_lifetime_ore, tot_net, ore_price, sol_price)
    tot_pnl_icon  = "🟢" if tot_pnl_sol >= 0 else "🔴"
    tot_net_sign  = "-" if tot_net > 0 else "+"
    tot_net_disp  = f"{tot_net_sign}{abs(tot_net):.4f}"
    portfolio_usd = tot_total * ore_price if ore_price else 0

    report += f"""━━━━━━━━━━━━━━━━━━━━━━━
<b>TOTAL PORTFOLIO</b>
Unrefined: {tot_uore:.4f} ORE
Refined:   {tot_refined:.4f} ORE
<b>Total:     {tot_total:.4f} ORE</b>
<b>Value:     ${portfolio_usd:,.2f} USD</b>

SOL Deployed: {tot_deployed:.4f}
SOL Won:      {tot_won:.4f}
Net SOL:      {tot_net_disp}
Cost/ORE:     {tot_cost_sol:.4f} SOL
P&L: {tot_pnl_icon} {'+' if tot_pnl_sol >= 0 else ''}{tot_pnl_sol:.4f} SOL (${tot_pnl_usd:+,.2f})
━━━━━━━━━━━━━━━━━━━━━━━
🕐 {last_updated}
⛏️=Mining  💤=Inactive"""

    return report

def generate_single_wallet_report(user_id: int, wallet: str) -> str:
    """Generate report for a single wallet."""
    WALLET_NAMES = load_user_wallets(user_id)
    data = get_wallet_balances(wallet)
    wallet_name = WALLET_NAMES.get(wallet, "Unknown")
    wallet_short = wallet[:4] + "..." + wallet[-4:]
    
    # Mining status emoji
    mining_emoji = "⛏️" if data.get("is_mining", False) else "💤"
    
    report = f"{mining_emoji} <b>{wallet_name}</b>\n"
    report += f"📋 {wallet_short}\n"
    report += f"━━━━━━━━━━━━━━━━━━━━━━━\n\n"
    
    if data["error"]:
        report += f"❌ Error: {data['error']}\n"
        return report
    
    if data["status"] == "inactive":
        report += f"ℹ️ No mining activity (inactive wallet)\n"
        report += f"\n💡 This wallet hasn't participated in ORE V3 mining yet."
        return report
    
    report += f"Unrefined: <b>{data['unrefined']:>10.4f}</b> ORE\n"
    report += f"Refined:   {data['refined']:>10.4f} ORE\n"
    report += f"━━━━━━━━━━━━━━━━━━━━━━━\n"
    report += f"<b>Total:     {data['total']:>10.4f} ORE</b>\n"
    
    # Add price info
    ore_price, ore_change, sol_price, sol_change, error = get_ore_price()
    if ore_price and not error:
        value_usd = data['total'] * ore_price
        change_emoji = "📈" if ore_change > 0 else "📉" if ore_change < 0 else "➡️"
        change_sign = "+" if ore_change > 0 else ""
        
        report += f"\n💰 ORE Price: ${ore_price:.6f}\n"
        report += f"{change_emoji} 24h: {change_sign}{ore_change:.2f}%\n"
        report += f"💵 Value: ${value_usd:,.2f} USD\n"
    
    return report

# -------------------------
# TELEGRAM BOT COMMANDS
# -------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send a message when the command /start is issued."""
    user = update.effective_user
    user_id = user.id
    username = user.username or user.first_name
    print(f"📥 /start from {username} (ID: {user_id})")
    
    
    # Check if this is admin
    if user_id == ADMIN_ID:
        wallets = load_user_wallets(user_id)
        wallet_count = len(wallets)
        
        welcome_msg = (
            f"⛏️ <b>Welcome back, Admin!</b>\n\n"
            f"📊 You have <b>{wallet_count}</b> wallet(s) configured.\n\n"
            "<b>Available Commands:</b>\n"
            "/balance - Full portfolio summary\n"
                                    "/addwallet - Add a wallet\n"
            "/grantaccess - Grant access to user\n"
            "/revokeaccess - Revoke user access\n"
            "/help - Show all commands\n"
        )
        await update.message.reply_text(welcome_msg, parse_mode='HTML')
        return
    
    # Not admin - check if they have access
    access_data = load_user_access(ADMIN_ID)
    has_access = user_id in access_data.get("granted_users", [])
    
    if has_access:
        # User already has access
        await update.message.reply_text(
            f"👋 Welcome back, {username}!\n\n"
            f"You have access to this bot.\n\n"
            f"Use /addwallet to add your wallets, then /balance to check them."
        )
    else:
        # New user - send approval request to admin
        await update.message.reply_text(
            f"👋 Welcome, {username}!\n\n"
            f"Access request sent to the bot owner.\n"
            f"You'll be notified when approved."
        )
        
        # Send approval request to admin with buttons
        keyboard = [
            [
                InlineKeyboardButton("✅ Approve", callback_data=f"grant_{user_id}"),
                InlineKeyboardButton("❌ Deny", callback_data=f"deny_{user_id}")
            ]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        try:
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text=(
                    "🔔 New Access Request\n\n"
                    f"User: {username}\n"
                    f"ID: {user_id}\n\n"
                    "Approve access to use the bot?\n"
                    "(They can only track their own wallets — your wallets stay private.)"
                ),
                reply_markup=reply_markup,
                parse_mode=None
            )
        except Exception as e:
            print(f"Failed to send approval request: {e}")

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send a message when the command /help is issued."""
    help_msg = (
        "⛏️ <b>ORE V3 Bot Commands</b>\n\n"
        "<b>/balance</b>\n"
        "   View full portfolio summary\n\n"
                "   Daily ORE balance tracking\n"
        "   • Web-scraped accurate data\n"
        "   • Shows deltas & daily accrued\n\n"
                "   Whale conversion stats\n"
        "   • Total claimed today\n"
        "   • Treasury growth & APY\n"
        "   • Your refined increase\n\n"
        "<b>/diamonds</b>\n"
        "   💎 Diamond hands report\n"
        "   • Who's holding (< 1% variance)\n"
        "   • Who converted (blacklist)\n"
        "   • Total ORE in diamond hands\n\n"
        "<b>/addwallet</b>\n"
        "   Add a new wallet\n\n"
        "<b>/removewallet</b>\n"
        "   Remove a wallet\n\n"
        "<b>/listwallet</b>\n"
        "   List all wallets\n\n"
        "<b>/balancealert</b>\n"
        "   Setup auto balance alerts\n\n"
        "<b>/grantaccess &lt;user_id&gt;</b>\n"
        "   Grant another user access\n\n"
        "<b>/revokeaccess &lt;user_id&gt;</b>\n"
        "   Revoke user access\n\n"
        "💡 Your wallets are private\n"
        "💡 Real-time blockchain data"
    )
    await update.message.reply_text(help_msg, parse_mode='HTML')

async def refreshmenu_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Force refresh bot menu (admin only)"""
    if update.effective_user.id != ADMIN_ID:  # Admin only
        return
    
    try:
        await set_bot_commands(context.application)
        await update.message.reply_text(
            "✅ Bot menu refreshed!\n\n"
            "Close and reopen your Telegram app to see updated menu."
        )
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}")

# -------------------------
# ─────────────────────────────────────────────────────────────────────────────
# PERSONAL REFINED GAIN ALERT
# Called from orillions.py when a public fish/whale/mega alert fires.
# Sends a private message to admin (ADMIN_ID) showing combined refined
# balance and gain since last check across all 6 personal wallets.
# Uses all_balances.csv (API) — no extra RPC calls.
# ─────────────────────────────────────────────────────────────────────────────

ADMIN_CHAT_ID     = ADMIN_ID
REFINED_STATE_FILE = os.path.join(DATA_DIR, "personal_refined_state.json")
MY_WALLETS = list(WALLETS)   # owner's wallets, sourced from env (config.WALLETS)


def get_my_combined_refined() -> float:
    """Read combined true_refined for all 6 personal wallets from all_balances.csv."""
    api_data = _load_api_cache()
    total = 0.0
    for addr in MY_WALLETS:
        if addr in api_data:
            total += float(api_data[addr].get("refined_ore", 0) or 0)
        else:
            # Fallback — read directly from CSV
            data = read_all_balances_csv([addr])
            total += data.get(addr, {}).get("refined", 0)
    return total


def load_refined_state() -> dict:
    try:
        if os.path.exists(REFINED_STATE_FILE):
            with open(REFINED_STATE_FILE) as f:
                return json.load(f)
    except Exception:
        pass
    return {}


def save_refined_state(state: dict):
    with open(REFINED_STATE_FILE, "w") as f:
        json.dump(state, f)


def send_personal_refined_alert(bot_token: str):
    """
    Read current combined refined, compare to last check, send private TG message.
    Called synchronously from orillions.py after a public alert fires.
    """
    try:
        current_ref  = get_my_combined_refined()
        state        = load_refined_state()
        last_ref     = state.get("last_refined", current_ref)
        day_start    = state.get("day_start_refined", current_ref)
        today_str    = datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%d")

        # Reset day start at UTC midnight
        if state.get("day") != today_str:
            day_start = current_ref
            state["day"] = today_str
            state["day_start_refined"] = day_start

        since_last  = current_ref - last_ref
        since_start = current_ref - day_start

        # Update state
        state["last_refined"] = current_ref
        save_refined_state(state)

        msg = (
            f"💎 *My Refined Update*\n\n"
            f"*Combined rORE:* {current_ref:.4f} ORE\n"
            f"*Since last alert:* {since_last:+.4f} ORE\n"
            f"*Today's gain:* {since_start:+.4f} ORE"
        )

        requests.post(
            f"https://api.telegram.org/bot{bot_token}/sendMessage",
            json={"chat_id": ADMIN_CHAT_ID, "text": msg, "parse_mode": "Markdown"},
            timeout=10,
        )
    except Exception as e:
        print(f"[PERSONAL REFINED ALERT ERROR] {e}")


ALL_BALANCES_HISTORY_CSV = os.path.join(DATA_DIR, "all_balances_history.csv")


async def myrefined_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show refined ORE gain per day for last 7 days across user's wallets."""
    user_id  = update.effective_user.id
    wallets  = load_user_wallets(user_id)

    if not wallets:
        await update.message.reply_text(
            "📋 No wallets registered yet. Use /addwallet to add one.",
            parse_mode='HTML'
        )
        return

    wallet_set = set(wallets.keys())
    await update.message.reply_text("⏳ Calculating refined earnings...")

    try:
        from datetime import timezone as _tz, timedelta as _td
        import subprocess
        now    = datetime.now(_tz.utc)
        cutoff = (now - _td(days=7)).strftime("%Y-%m-%d")

        # {wallet: {date: [(timestamp, refined)]}}
        daily: dict = {}

        for wallet in wallet_set:
            result = subprocess.run(
                ['grep', '-F', wallet, ALL_BALANCES_HISTORY_CSV],
                capture_output=True, text=True
            )
            for line in result.stdout.splitlines():
                parts = line.split(',')
                if len(parts) < 9:
                    continue
                ts = parts[0].strip()
                if ts[:10] < cutoff:
                    continue
                try:
                    ref  = float(parts[8])
                    date = ts[:10]
                    if wallet not in daily:
                        daily[wallet] = {}
                    if date not in daily[wallet]:
                        daily[wallet][date] = []
                    daily[wallet][date].append((ts, ref))
                except (ValueError, IndexError):
                    continue

        if not daily:
            await update.message.reply_text(
                "📭 No refined history found for your wallets yet.\n"
                "Data will appear after a day of tracking.",
                parse_mode='HTML'
            )
            return

        # Collect all dates across all wallets, sorted
        all_dates = sorted(set(
            date for w_data in daily.values() for date in w_data
        ))

        # The oldest date is usually partial/truncated (history rolls off mid-day),
        # which drags down the average. Drop it if we have a full 7+ window so
        # only complete days count. Keep "today" (partial-but-current) labeled.
        today_str = now.strftime("%Y-%m-%d")
        if len(all_dates) > 7:
            all_dates = all_dates[1:]   # drop truncated oldest

        lines = ["<b>📊 My Refined Earnings (Last 7 Days)</b>\n"]
        lines.append("<code>Date         Gained</code>")
        lines.append("<code>─────────────────────</code>")

        total     = 0.0
        counted_dates = []   # dates that contributed to total (for denominator)

        for date in all_dates:
            day_total = 0.0
            for w_data in daily.values():
                if date in w_data and len(w_data[date]) >= 2:
                    sorted_vals = sorted(w_data[date], key=lambda x: x[0])
                    first = sorted_vals[0][1]
                    last  = sorted_vals[-1][1]
                    delta = last - first
                    if delta > 0:
                        day_total += delta
            suffix = "  ← today" if date == today_str else ""
            lines.append(f"<code>{date}  {day_total:.4f} rORE{suffix}</code>")
            total += day_total
            counted_dates.append(date)

        lines.append("<code>─────────────────────</code>")
        lines.append(f"<code>Total (7d):  {total:.4f} rORE</code>")

        # Denominator = number of days actually elapsed in the counted window.
        # Each completed (past) day counts as 1.0 full day. Today counts only as
        # the fraction elapsed so far (e.g. 0.52 if it's ~12:30 UTC). So 6 full
        # past days + a partial today → e.g. 6.52 days, not a rounded 7.
        completed_days = sum(1 for d in counted_dates if d != today_str)
        today_fraction = 0.0
        if today_str in counted_dates:
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            today_fraction = (now - midnight).total_seconds() / 86400
        denom_days = completed_days + today_fraction

        if denom_days > 0:
            lines.append(
                f"<code>Avg/day:     {total/denom_days:.4f} rORE "
                f"({completed_days}d + {today_fraction:.2f}d today)</code>"
            )

        # Current combined refined balance across all user wallets (from API cache)
        cache = _load_api_cache()
        total_rore = sum(
            float(cache[w].get("refined_ore", 0) or 0)
            for w in wallet_set if w in cache
        )
        lines.append(f"<code>Total rORE:  {total_rore:.4f} ORE</code>")

        # APY from treasury_factor_history — V4 scale (2^48).
        # Computed over 7d, 30d, and year-to-date windows.
        SCALE = 2 ** 48
        FACTOR_HISTORY = os.path.join(DATA_DIR, "treasury_factor_history.csv")
        any_apy = False
        try:
            factor_rows = []
            with open(FACTOR_HISTORY) as f:
                for row in csv.DictReader(f):
                    ts  = row.get("timestamp", "")
                    fac = row.get("treasury_factor", "")
                    if ts and fac:
                        factor_rows.append((ts, int(fac)))
            factor_rows.sort(key=lambda x: x[0])
            # Only V4-scale factors (post-migration ~1e14, not V3 ~1e33)
            factor_rows = [r for r in factor_rows if r[1] < 10**20]

            def apy_for_window(cutoff_str, label):
                """APY over rows >= cutoff. Falls back to all data if sparse."""
                window = [r for r in factor_rows if r[0] >= cutoff_str]
                if len(window) < 2:
                    window = factor_rows
                if len(window) < 2:
                    return None
                ts0, f0 = window[0]
                ts1, f1 = window[-1]
                dt0 = datetime.strptime(ts0, "%Y-%m-%d %H:%M:%S").replace(tzinfo=_tz.utc)
                dt1 = datetime.strptime(ts1, "%Y-%m-%d %H:%M:%S").replace(tzinfo=_tz.utc)
                days_span = (dt1 - dt0).total_seconds() / 86400
                if days_span <= 0 or f1 <= f0:
                    return None
                yield_rate = (f1 - f0) / SCALE
                apy = (yield_rate / days_span) * 365 * 100
                return apy, days_span

            cut_7d  = (now - _td(days=7)).strftime("%Y-%m-%d %H:%M:%S")
            cut_30d = (now - _td(days=30)).strftime("%Y-%m-%d %H:%M:%S")
            cut_ytd = datetime(now.year, 1, 1, tzinfo=_tz.utc).strftime("%Y-%m-%d %H:%M:%S")

            lines.append("\n<code>── Est. APY ──</code>")
            for cut, lbl in [(cut_7d, "7d"), (cut_30d, "30d"), (cut_ytd, "YTD")]:
                res = apy_for_window(cut, lbl)
                if res:
                    apy, span = res
                    lines.append(f"<code>{lbl:>4}:  {apy:7.2f}%  ({span:.1f}d data)</code>")
                    any_apy = True
        except Exception:
            any_apy = False
        # Fallback to refined-delta method if factor APY unavailable
        if not any_apy:
            user_unrefined = sum(
                float(cache[w].get("uore", 0) or 0)
                for w in wallet_set if w in cache
            )
            if user_unrefined > 0 and elapsed_days > 0:
                fallback_apy = (total / elapsed_days / user_unrefined) * 365 * 100
                lines.append(f"\n<code>Est. APY:    {fallback_apy:.2f}% (est)</code>")

        await update.message.reply_text("\n".join(lines), parse_mode='HTML')

    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}")


async def diamonds_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show diamond hands statistics"""
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("❌ This command is only available to the bot owner.")
        return
    
    try:
        import csv
        import os
        from datetime import datetime
        
        # Paths
        diamond_dir = os.path.join(DATA_DIR, "diamond_tracker")
        blacklist_file = f"{diamond_dir}/diamond_hands_blacklist.json"
        
        # Find latest daily file
        daily_files = sorted([f for f in os.listdir(diamond_dir) if f.startswith("diamond_hands_") and f.endswith(".csv") and "baseline" not in f])
        
        if not daily_files:
            await update.message.reply_text("❌ No diamond hands data found. Run baseline first.")
            return
        
        latest_file = f"{diamond_dir}/{daily_files[-1]}"
        file_date = daily_files[-1].replace("diamond_hands_", "").replace(".csv", "")
        
        # Load blacklist
        blacklisted_count = 0
        if os.path.exists(blacklist_file):
            with open(blacklist_file, 'r') as f:
                blacklist = json.load(f)
                blacklisted_count = len(blacklist)
        
        # Parse CSV
        diamonds = []
        inactive_diamonds = []
        
        with open(latest_file, 'r') as f:
            reader = csv.DictReader(f)
            for row in reader:
                if row['category'] == 'Diamond':
                    diamonds.append({
                        'current': float(row['current_total']),
                        'lifetime': float(row['lifetime'])
                    })
                elif row['category'] == 'Inactive_Diamond':
                    inactive_diamonds.append({
                        'current': float(row['current_total']),
                        'lifetime': float(row['lifetime'])
                    })
        
        # Calculate totals
        diamond_count = len(diamonds)
        diamond_current = sum(d['current'] for d in diamonds)
        diamond_lifetime = sum(d['lifetime'] for d in diamonds)
        
        inactive_count = len(inactive_diamonds)
        inactive_current = sum(d['current'] for d in inactive_diamonds)
        inactive_lifetime = sum(d['lifetime'] for d in inactive_diamonds)
        
        # Format message
        msg = f"""💎 *DIAMOND HANDS REPORT*
📅 {file_date[:4]}-{file_date[4:6]}-{file_date[6:8]}

*Diamond Hands (< 1% variance):*
👥 Wallets: {diamond_count:,}
💰 Current: {diamond_current:,.2f} ORE
🏆 Lifetime: {diamond_lifetime:,.2f} ORE

*Inactive Diamonds (1-8% variance):*
👥 Wallets: {inactive_count:,}
💰 Current: {inactive_current:,.2f} ORE
🏆 Lifetime: {inactive_lifetime:,.2f} ORE

*Converted (Blacklisted):*
🚫 Total: {blacklisted_count:,} wallets

_Diamond hands never sell!_ 💎🙌
"""
        
        await update.message.reply_text(msg, parse_mode='Markdown')
        
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {str(e)}")

async def balance_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Check all wallet balances with full portfolio summary."""
    user = update.effective_user
    user_id = user.id
    print(f"📥 /balance from {user.username or user.first_name} (ID: {user_id})")
    
    # Get wallets — always use the requesting user's own wallets
    wallets_dict = load_user_wallets(user_id)

    if not wallets_dict:
        await update.message.reply_text(
            "📋 You don't have any wallets yet!\n\n"
            "Use /addwallet to add your first wallet.",
            parse_mode='HTML'
        )
        return

    await update.message.reply_text("⏳ Fetching balances from all your wallets...\nPlease wait...")
    
    try:
        # Pre-load API cache once for all wallets — avoids 6 separate HTTP calls
        _load_api_cache()

        # Fetch all wallet data
        wallet_data = []
        for wallet_address in wallets_dict.keys():
            data = get_wallet_balances(wallet_address)
            wallet_data.append(data)
        
        # Calculate deltas
        wallet_data_with_deltas = calculate_deltas(user_id, wallet_data)
        
        # Fetch prices
        ore_price, ore_change, sol_price, sol_change, error = get_ore_price()
        
        if error:
            await update.message.reply_text(f"⚠️ Price fetch error: {error}\nShowing balances only...")
            ore_price, ore_change, sol_price, sol_change = 0, 0, 0, 0
        
        # Generate full portfolio summary with deltas
        report = generate_portfolio_summary(user_id, wallet_data_with_deltas, ore_price, ore_change, sol_price, sol_change)
        
        await update.message.reply_text(report, parse_mode='HTML')
        
        # Update last balance check round for next delta calculation
        update_last_balance_check(user_id)
        
        print(f"✅ Sent portfolio summary to {user.username or user.first_name}")
    
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {str(e)}")
        print(f"❌ Error in balance command: {e}")
        import traceback
        traceback.print_exc()

# -------------------------
# ADD WALLET - CONVERSATION HANDLER
# -------------------------
async def addwallet_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start add wallet conversation."""
    user = update.effective_user
    user_id = user.id
    print(f"📥 /addwallet from {user.username or user.first_name} (ID: {user_id})")
    
    await update.message.reply_text(
        "📝 <b>Add New Wallet</b>\n\n"
        "Please send me your Solana wallet address.\n\n"
        "💡 Example:\n"
        "<code>YourSolanaWalletAddressHere1111111111111111</code>\n\n"
        "Send /cancel to abort.",
        parse_mode='HTML'
    )
    
    return WAITING_ADDRESS

async def addwallet_receive_address(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receive wallet address."""
    address = update.message.text.strip()
    
    # Validate address length (Solana addresses are 32-44 chars)
    if len(address) < 32 or len(address) > 44:
        await update.message.reply_text(
            "❌ Invalid Solana wallet address.\n"
            "Please check and send the correct address.\n\n"
            "Send /cancel to abort."
        )
        return WAITING_ADDRESS
    
    # Check if already exists for this user
    user_id = update.effective_user.id
    wallets = load_user_wallets(user_id)
    
    if address in wallets:
        await update.message.reply_text(
            f"⚠️ This wallet already exists as: <b>{wallets[address]}</b>\n\n"
            "Send a different address or /cancel to abort.",
            parse_mode='HTML'
        )
        return WAITING_ADDRESS
    
    # Store address temporarily
    context.user_data['pending_address'] = address
    
    await update.message.reply_text(
        "✅ <b>Address received!</b>\n\n"
        "Now, what name do you want to give this wallet?\n\n"
        "💡 Examples:\n"
        "• Mining Wallet\n"
        "• Main Wallet\n"
        "• Wallet 1\n\n"
        "Send /cancel to abort.",
        parse_mode='HTML'
    )
    
    return WAITING_NAME

async def addwallet_receive_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receive wallet name and save."""
    name = update.message.text.strip()
    address = context.user_data.get('pending_address')
    user_id = update.effective_user.id
    
    if not address:
        await update.message.reply_text("❌ Error: Address not found. Please start over with /addwallet")
        return ConversationHandler.END
    
    # Save wallet
    wallets = load_user_wallets(user_id)
    wallets[address] = name
    save_user_wallets(user_id, wallets)
    
    # Clear temporary data
    context.user_data.pop('pending_address', None)
    
    await update.message.reply_text(
        f"✅ <b>Wallet Added Successfully!</b>\n\n"
        f"Name: <b>{name}</b>\n"
        f"Address: <code>{address[:8]}...{address[-8:]}</code>\n\n"
        f"Use /balance to see your portfolio!",
        parse_mode='HTML'
    )
    print(f"✅ User {user_id} added wallet: {name}")
    
    return ConversationHandler.END

# -------------------------
# REMOVE WALLET - CONVERSATION HANDLER
# -------------------------
async def removewallet_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start remove wallet conversation."""
    user = update.effective_user
    user_id = user.id
    print(f"📥 /removewallet from {user.username or user.first_name} (ID: {user_id})")
    
    # Get user's wallets
    wallets = load_user_wallets(user_id)
    
    if not wallets:
        await update.message.reply_text(
            "📋 You don't have any wallets to remove.\n\n"
            "Use /addwallet to add one first!"
        )
        return ConversationHandler.END
    
    # Show list of wallets
    msg = "🗑️ <b>Remove Wallet</b>\n\n"
    msg += "Which wallet do you want to remove?\n\n"
    
    for i, (address, name) in enumerate(wallets.items(), 1):
        short_addr = address[:4] + "..." + address[-4:]
        msg += f"{i}. <b>{name}</b> ({short_addr})\n"
    
    msg += "\nReply with the <b>wallet number</b> or <b>name</b>.\n"
    msg += "Send /cancel to abort."
    
    await update.message.reply_text(msg, parse_mode='HTML')
    
    return WAITING_REMOVE_CONFIRMATION

async def removewallet_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Confirm and remove wallet."""
    identifier = update.message.text.strip()
    user_id = update.effective_user.id
    
    # Load wallets
    wallets = load_user_wallets(user_id)
    
    if not wallets:
        await update.message.reply_text("❌ No wallets found.")
        return ConversationHandler.END
    
    # Find wallet
    wallet_to_remove = None
    wallet_name = None
    
    # Check if it's a number (index)
    if identifier.isdigit():
        idx = int(identifier) - 1
        wallet_list = list(wallets.items())
        if 0 <= idx < len(wallet_list):
            wallet_to_remove, wallet_name = wallet_list[idx]
    else:
        # Check if it's a name
        for addr, name in wallets.items():
            if name.lower() == identifier.lower():
                wallet_to_remove = addr
                wallet_name = name
                break
    
    if not wallet_to_remove:
        await update.message.reply_text(
            f"❌ Wallet '{identifier}' not found.\n\n"
            "Please try again or send /cancel to abort."
        )
        return WAITING_REMOVE_CONFIRMATION
    
    # Remove wallet
    del wallets[wallet_to_remove]
    save_user_wallets(user_id, wallets)
    
    await update.message.reply_text(
        f"✅ <b>Wallet Removed!</b>\n\n"
        f"Name: <b>{wallet_name}</b>\n"
        f"Address: <code>{wallet_to_remove[:8]}...{wallet_to_remove[-8:]}</code>\n\n"
        f"Use /balance to see updated portfolio!",
        parse_mode='HTML'
    )
    print(f"✅ User {user_id} removed wallet: {wallet_name}")
    
    return ConversationHandler.END

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cancel the conversation."""
    await update.message.reply_text(
        "❌ Operation cancelled.\n\n"
        "Use /help to see available commands."
    )
    return ConversationHandler.END

async def listwallet_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """List all wallets."""
    user_id = update.effective_user.id
    wallets = load_user_wallets(user_id)
    
    if not wallets:
        await update.message.reply_text(
            "📋 You don't have any wallets yet.\n\n"
            "Use /addwallet to add your first wallet!"
        )
        return
    
    report = "📋 <b>Your Wallets</b>\n"
    report += "="*40 + "\n\n"
    
    for i, (address, name) in enumerate(wallets.items(), 1):
        short_addr = address[:4] + "..." + address[-4:]
        report += f"{i}. <b>{name}</b>\n"
        report += f"   <code>{short_addr}</code>\n\n"
    
    report += f"Total: <b>{len(wallets)}</b> wallet(s)\n"
    report += "="*40
    
    await update.message.reply_text(report, parse_mode='HTML')

# -------------------------
# BALANCE ALERT - SCHEDULED JOB
# -------------------------
async def send_scheduled_balance(context: ContextTypes.DEFAULT_TYPE):
    """Send scheduled balance update to user"""
    user_id = context.job.user_id
    
    try:
        # Get user's wallets
        wallets_dict = load_user_wallets(user_id)
        
        if not wallets_dict:
            return  # No wallets, skip
        
        # Fetch all wallet data
        wallet_data = []
        for wallet_address in wallets_dict.keys():
            data = get_wallet_balances(wallet_address)
            wallet_data.append(data)
        
        # Calculate deltas
        wallet_data_with_deltas = calculate_deltas(user_id, wallet_data)
        
        # Fetch prices
        ore_price, ore_change, sol_price, sol_change, error = get_ore_price()
        
        if error:
            ore_price, ore_change, sol_price, sol_change = 0, 0, 0, 0
        
        # Generate portfolio summary with deltas
        report = generate_portfolio_summary(user_id, wallet_data_with_deltas, ore_price, ore_change, sol_price, sol_change)
        
        # Add alert indicator
        alert_settings = load_user_alert(user_id)
        header = f"🔔 <b>Scheduled Balance Alert</b> (Every {alert_settings['interval_minutes']} min)\n\n"
        
        # Send to user
        await context.bot.send_message(
            chat_id=user_id,
            text=header + report,
            parse_mode='HTML'
        )
        
        print(f"✅ Sent scheduled balance to user {user_id}")
        
    except Exception as e:
        print(f"❌ Error sending scheduled balance to user {user_id}: {e}")


# -------------------------
# BALANCE ALERT - CONVERSATION HANDLER
# -------------------------
async def balancealert_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start balance alert setup conversation."""
    user = update.effective_user
    user_id = user.id
    print(f"📥 /balancealert from {user.username or user.first_name} (ID: {user_id})")

    if user_id != ADMIN_ID:
        await update.message.reply_text("❌ This command is only available to the bot owner.")
        return ConversationHandler.END
    
    # Load current alert settings
    alert_settings = load_user_alert(user_id)
    
    # Show current status
    if alert_settings['enabled']:
        status_msg = (
            f"🔔 <b>Balance Alert Status</b>\n\n"
            f"Status: ✅ <b>ENABLED</b>\n"
            f"Interval: Every <b>{alert_settings['interval_minutes']}</b> minutes\n\n"
            f"What would you like to do?"
        )
    else:
        status_msg = (
            f"🔔 <b>Balance Alert Status</b>\n\n"
            f"Status: ⏸️ <b>DISABLED</b>\n\n"
            f"What would you like to do?"
        )
    
    # Create inline keyboard with buttons
    keyboard = [
        [InlineKeyboardButton("✅ Enable Alerts", callback_data="alert_enable")],
        [InlineKeyboardButton("⏸️ Disable Alerts", callback_data="alert_disable")],
        [InlineKeyboardButton("🔄 Update Interval", callback_data="alert_update")],
        [InlineKeyboardButton("❌ Cancel", callback_data="alert_cancel")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await update.message.reply_text(status_msg, reply_markup=reply_markup, parse_mode='HTML')
    
    return WAITING_ALERT_ACTION

async def balancealert_action(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle alert action button click"""
    query = update.callback_query
    await query.answer()  # Acknowledge the button click
    
    user_id = query.from_user.id
    action_data = query.data  # alert_enable, alert_disable, or alert_update
    
    print(f"[ALERT] User {user_id} clicked button: '{action_data}'")
    
    if action_data == "alert_cancel":
        await query.edit_message_text(
            "❌ Operation cancelled.\n\n"
            "Use /balancealert anytime to set up alerts."
        )
        return ConversationHandler.END
    
    if action_data == "alert_disable":
        # Disable immediately
        alert_settings = load_user_alert(user_id)
        alert_settings['enabled'] = False
        save_user_alert(user_id, alert_settings)
        
        # Remove scheduled job if exists
        if context.job_queue:
            current_jobs = context.job_queue.get_jobs_by_name(f"balance_alert_{user_id}")
            for job in current_jobs:
                job.schedule_removal()
            print(f"[ALERT] Removed scheduled jobs for user {user_id}")
        
        await query.edit_message_text(
            "✅ <b>Balance Alerts Disabled</b>\n\n"
            "You will no longer receive automatic balance updates.\n\n"
            "Use /balancealert anytime to re-enable.",
            parse_mode='HTML'
        )
        return ConversationHandler.END
    
    else:  # alert_enable or alert_update
        # Store action in context
        action = "enable" if action_data == "alert_enable" else "update"
        context.user_data['alert_action'] = action
        print(f"[ALERT] Stored action in context: {action}")
        
        # Create inline keyboard for common intervals
        keyboard = [
            [InlineKeyboardButton("⏱️ 5 minutes", callback_data="interval_5")],
            [InlineKeyboardButton("⏱️ 15 minutes", callback_data="interval_15")],
            [InlineKeyboardButton("⏱️ 30 minutes", callback_data="interval_30")],
            [InlineKeyboardButton("⏱️ 1 hour (60 min)", callback_data="interval_60")],
            [InlineKeyboardButton("⏱️ 2 hours (120 min)", callback_data="interval_120")],
            [InlineKeyboardButton("⏱️ 6 hours (360 min)", callback_data="interval_360")],
            [InlineKeyboardButton("✏️ Custom interval", callback_data="interval_custom")],
            [InlineKeyboardButton("❌ Cancel", callback_data="interval_cancel")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await query.edit_message_text(
            "⏱️ <b>Set Alert Interval</b>\n\n"
            "How often do you want to receive balance updates?\n\n"
            "Choose a preset or enter a custom interval:",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
        print(f"[ALERT] Waiting for interval selection from user {user_id}")
        return WAITING_ALERT_INTERVAL

async def balancealert_interval(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle alert interval selection (button or text)"""
    user_id = update.effective_user.id if update.effective_user else update.callback_query.from_user.id
    action = context.user_data.get('alert_action')
    
    # Check if it's a button click or text message
    if update.callback_query:
        query = update.callback_query
        await query.answer()
        
        callback_data = query.data
        print(f"[ALERT] User {user_id} clicked: '{callback_data}'")
        
        if callback_data == "interval_cancel":
            await query.edit_message_text(
                "❌ Operation cancelled.\n\n"
                "Use /balancealert anytime to set up alerts."
            )
            return ConversationHandler.END
        
        elif callback_data == "interval_custom":
            # Ask for custom interval via text
            await query.edit_message_text(
                "⏱️ <b>Custom Interval</b>\n\n"
                "Please type the number of minutes:\n"
                "• Minimum: 5 minutes\n"
                "• Maximum: 1440 minutes (24 hours)\n\n"
                "Example: <code>45</code>",
                parse_mode='HTML'
            )
            return WAITING_ALERT_INTERVAL
        
        else:
            # Extract interval from button (e.g., "interval_30" -> 30)
            interval = int(callback_data.split('_')[1])
            print(f"[ALERT] User {user_id} selected preset: {interval} minutes")
            
            # Process the interval
            await process_interval(user_id, interval, action, query, context, is_button=True)
            return ConversationHandler.END
    
    else:
        # Text input for custom interval
        try:
            interval = int(update.message.text.strip())
            print(f"[ALERT] User {user_id} entered custom interval: {interval}")
            
            if interval < 5 or interval > 1440:
                await update.message.reply_text(
                    "❌ Invalid interval.\n\n"
                    "Please enter a number between 5 and 1440 minutes."
                )
                return WAITING_ALERT_INTERVAL
            
            # Process the interval
            await process_interval(user_id, interval, action, update, context, is_button=False)
            return ConversationHandler.END
            
        except ValueError:
            await update.message.reply_text(
                "❌ Please enter a valid number (5-1440)."
            )
            return WAITING_ALERT_INTERVAL

async def process_interval(user_id: int, interval: int, action: str, update_or_query, context: ContextTypes.DEFAULT_TYPE, is_button: bool):
    """Process and save the interval setting"""
    
    # Check if job_queue is available
    if not context.job_queue:
        error_msg = (
            "❌ <b>Job Queue Not Available</b>\n\n"
            "The bot needs to be restarted with job queue support.\n\n"
            "Please contact the bot administrator."
        )
        if is_button:
            await update_or_query.edit_message_text(error_msg, parse_mode='HTML')
        else:
            await update_or_query.message.reply_text(error_msg, parse_mode='HTML')
        return
    
    print(f"[ALERT] Setting interval to {interval} minutes for user {user_id}")
    
    # Save alert settings
    alert_settings = {
        "enabled": True,
        "interval_minutes": interval
    }
    save_user_alert(user_id, alert_settings)
    
    # Remove existing job if any
    current_jobs = context.job_queue.get_jobs_by_name(f"balance_alert_{user_id}")
    for job in current_jobs:
        job.schedule_removal()
    print(f"[ALERT] Removed {len(current_jobs)} existing jobs")
    
    # Schedule new job
    context.job_queue.run_repeating(
        send_scheduled_balance,
        interval=interval * 60,  # Convert to seconds
        first=10,  # First run after 10 seconds
        name=f"balance_alert_{user_id}",
        user_id=user_id
    )
    print(f"[ALERT] Scheduled new job for user {user_id}")
    
    action_word = "enabled" if action == "enable" else "updated"
    
    success_msg = (
        f"✅ <b>Balance Alerts {action_word.title()}!</b>\n\n"
        f"Interval: Every <b>{interval}</b> minutes\n"
        f"First alert: In ~10 seconds\n\n"
        f"You'll receive automatic balance updates at this interval.\n\n"
        f"Use /balancealert to change or disable alerts."
    )
    
    if is_button:
        await update_or_query.edit_message_text(success_msg, parse_mode='HTML')
    else:
        await update_or_query.message.reply_text(success_msg, parse_mode='HTML')
    
    print(f"✅ User {user_id} {action_word} balance alert: {interval} min")
    
    # Clear context
    context.user_data.pop('alert_action', None)


# -------------------------
# MAIN
# -------------------------
async def set_bot_commands(application):
    """Set bot commands in Telegram menu.
    Regular users: basic wallet management only.
    Admin: everything.
    """
    from telegram import BotCommandScopeDefault, BotCommandScopeChat


    # Regular users only see these
    user_commands = [
        BotCommand("start",        "Welcome message"),
        BotCommand("balance",      "Full portfolio summary"),
        BotCommand("addwallet",    "Add a new wallet"),
        BotCommand("removewallet", "Remove a wallet"),
        BotCommand("listwallet",   "List all wallets"),
        BotCommand("help",         "Show all commands"),
    ]

    # Admin sees all of the above plus these
    admin_commands = user_commands + [
        BotCommand("myrefined",   "📊 Refined earnings last 7 days"),
        BotCommand("diamonds",     "💎 Diamond hands report"),
        BotCommand("balancealert", "Setup auto alerts"),
        BotCommand("grantaccess",  "Grant access to user"),
        BotCommand("revokeaccess", "Revoke user access"),
        BotCommand("refreshmenu",  "Refresh bot menu"),
    ]

    # Default for all users
    await application.bot.set_my_commands(user_commands, scope=BotCommandScopeDefault())

    # Override for admin
    try:
        await application.bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(chat_id=ADMIN_ID))
        print(f"  ✓ Admin commands set for {ADMIN_ID}")
    except Exception as e:
        print(f"  ⚠️ Could not set admin-specific commands: {e}")


# -------------------------
# ACCESS CONTROL SYSTEM
# -------------------------

def get_access_file(user_id: int) -> str:
    """Get access control file path for user"""
    os.makedirs(ACCESS_CONTROL_DIR, exist_ok=True)
    return f"{ACCESS_CONTROL_DIR}/user_{user_id}_access.json"

def load_user_access(user_id: int) -> dict:
    """Load access permissions for user"""
    file = get_access_file(user_id)
    if os.path.exists(file):
        with open(file, 'r') as f:
            return json.load(f)
    return {"granted_users": []}  # List of user IDs with access

def save_user_access(user_id: int, access_data: dict):
    """Save access permissions for user"""
    file = get_access_file(user_id)
    with open(file, 'w') as f:
        json.dump(access_data, f, indent=2)

def has_access(owner_id: int, requester_id: int) -> bool:
    """Check if requester is allowed to use the bot (admin-approved)."""
    if owner_id == requester_id:
        return True  # Owner always has access
    
    access_data = load_user_access(owner_id)
    return requester_id in access_data.get("granted_users", [])

# NOTE: There is deliberately no wallet-sharing mechanism. Every user only ever
# sees their OWN wallets (balance_command loads load_user_wallets(requester_id)).
# Admin approval only gates whether a user may use the bot at all.

async def grantaccess_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Grant access (admin only) or request access (other users)"""
    user_id = update.effective_user.id
    
    # If not admin, they can't grant access
    if user_id != ADMIN_ID:
        await update.message.reply_text(
            "ℹ️ This command is for the bot owner only.\n\n"
            "To request access, use /start and the owner will be notified."
        )
        return
    
    # Admin granting access
    if not context.args or len(context.args) < 1:
        await update.message.reply_text(
            "❌ Usage: /grantaccess <user_id>\n\n"
            "Example: /grantaccess 123456789\n\n"
            "Or wait for users to send /start and approve from the notification."
        )
        return
    
    try:
        target_user_id = int(context.args[0])
        
        if target_user_id == ADMIN_ID:
            await update.message.reply_text("❌ You already have access (you're the admin)!")
            return
        
        # Load current access
        access_data = load_user_access(ADMIN_ID)
        
        if target_user_id in access_data.get("granted_users", []):
            await update.message.reply_text(f"✓ User {target_user_id} already has access!")
            return
        
        # Grant access
        if "granted_users" not in access_data:
            access_data["granted_users"] = []
        
        access_data["granted_users"].append(target_user_id)
        save_user_access(ADMIN_ID, access_data)
        
        await update.message.reply_text(
            f"✅ Access granted to user {target_user_id}!\n\n"
            f"They can now use the bot to track their own wallets."
        )
        
        # Notify the user
        try:
            await context.bot.send_message(
                chat_id=target_user_id,
                text="✅ Your access request has been approved!\n\nUse /addwallet to add your wallets, then /balance to check them."
            )
        except:
            pass
        
    except ValueError:
        await update.message.reply_text("❌ Invalid user ID. Must be a number.")

async def revokeaccess_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Revoke user access with interactive buttons (admin only)"""
    user_id = update.effective_user.id
    
    # Only admin can revoke
    if user_id != ADMIN_ID:
        await update.message.reply_text("ℹ️ This command is for the bot owner only.")
        return
    
    # Show current granted users with buttons
    access_data = load_user_access(ADMIN_ID)
    granted = access_data.get("granted_users", [])
    
    if not granted:
        await update.message.reply_text("ℹ️ No users have access.")
        return
    
    # Create buttons for each user
    keyboard = []
    for uid in granted:
        keyboard.append([
            InlineKeyboardButton(f"🗑️ Revoke User {uid}", callback_data=f"revoke_{uid}")
        ])
    
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await update.message.reply_text(
        "👥 *Users with Access*\n\nClick to revoke:",
        reply_markup=reply_markup,
        parse_mode='Markdown'
    )

# -------------------------
# ORE SUMMARY & WHALE CLAIM COMMANDS
# -------------------------

def create_headless_driver():
    """Create headless Chrome driver for web scraping"""
    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--window-size=1920,1080")
    return webdriver.Chrome(options=options)

def fetch_wallet_ore_from_web(driver, wallet: str, retry=0, max_retries=3) -> tuple:
    """Fetch unclaimed + refined from ore-stats.com with retry"""
    url = f"https://www.ore-stats.com/miners/{wallet}"
    
    try:
        driver.get(url)
        WebDriverWait(driver, 15).until(
            EC.presence_of_element_located((By.XPATH, "//div[contains(text(),'ORE Holdings')]"))
        )
        driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
        time.sleep(2)
        
        blocks = driver.find_elements(By.XPATH, "//div[contains(text(),'ORE Holdings')]/ancestor::div")
        for b in blocks:
            text = b.text
            if "unclaimed" in text.lower() and "refined" in text.lower():
                unclaimed = float(re.search(r"([\d.]+)\s+ORE\s+unclaimed", text, re.I).group(1))
                refined = float(re.search(r"([\d.]+)\s+ORE\s+refined", text, re.I).group(1))
                return unclaimed, refined
        
        raise Exception("ORE Holdings not found")
    except Exception as e:
        if retry < max_retries:
            time.sleep(3)
            return fetch_wallet_ore_from_web(driver, wallet, retry + 1, max_retries)
        raise Exception(f"Failed after {max_retries + 1} attempts: {e}")

def get_ore_balance_state_file(user_id: int) -> str:
    os.makedirs(ORE_BALANCE_STATE_DIR, exist_ok=True)
    return f"{ORE_BALANCE_STATE_DIR}/user_{user_id}_ore_balance.json"

def load_ore_balance_state(user_id: int) -> dict:
    file = get_ore_balance_state_file(user_id)
    if os.path.exists(file):
        with open(file, 'r') as f:
            return json.load(f)
    return {}

def save_ore_balance_state(user_id: int, state: dict):
    file = get_ore_balance_state_file(user_id)
    with open(file, 'w') as f:
        json.dump(state, f, indent=2)

def load_whale_state() -> dict:
    """Load global whale conversion state"""
    if os.path.exists(WHALE_STATE_FILE):
        with open(WHALE_STATE_FILE, 'r') as f:
            return json.load(f)
    return {
        "total_conversions_today": 0.0,
        "conversion_count_today": 0,
        "day_start": datetime.now(EST).strftime('%Y-%m-%d'),
        "total_refined_snapshot": 0.0
    }

def save_whale_state(state: dict):
    """Save global whale conversion state"""
    with open(WHALE_STATE_FILE, 'w') as f:
        json.dump(state, f, indent=2)

def get_treasury_total_refined() -> float:
    """Get total_refined from TreasuryV4 for APY calculation."""
    try:
        data = get_account_data(treasury_pda())
        if not data or len(data) < 40:
            return 0.0
        total_refined_raw = int.from_bytes(data[32:40], "little")  # V4 total_refined
        return total_refined_raw / ORE_DECIMALS
    except:
        return 0.0

def get_total_unrefined() -> float:
    """
    Calculate total unrefined ORE by scanning all miner accounts
    This sums up all unrefined ORE across all miners (>= 0.01 ORE)
    """
    try:
        import httpx
        
        # Use getProgramAccounts to get all miner accounts
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getProgramAccounts",
            "params": [
                str(ORE_PROGRAM_ID),
                {
                    "encoding": "base64",
                    "filters": [{"dataSize": 752}],  # MinerV4 account size
                    "commitment": "processed"
                }
            ]
        }
        
        resp = httpx.post(RPC_URL, json=payload, timeout=120).json()
        accounts = resp.get("result")
        
        if not accounts:
            return 0.0
        
        total_unrefined = 0.0
        
        for acc in accounts:
            try:
                import base64
                data = base64.b64decode(acc["account"]["data"][0])
                if len(data) >= 752:
                    # V4 unrefined (rewards_ore) at offset 704:712 (u64)
                    unrefined_raw = int.from_bytes(data[704:712], "little")
                    unrefined = unrefined_raw / ORE_DECIMALS
                    
                    # Only count if >= 0.01 ORE
                    if unrefined >= 0.01:
                        total_unrefined += unrefined
            except:
                continue
        
        return total_unrefined
        
    except Exception as e:
        print(f"Error calculating total_unrefined: {e}")
        return 0.0

# ═══════════════════════════════════════════════════════════
# CALLBACK HANDLERS FOR ACCESS CONTROL BUTTONS
# ═══════════════════════════════════════════════════════════

async def access_approval_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle grant/deny button clicks"""
    query = update.callback_query
    await query.answer()
    
    
    # Only admin can approve/deny
    if query.from_user.id != ADMIN_ID:
        await query.edit_message_text("❌ Only the bot owner can do this.")
        return
    
    data = query.data
    action, target_user_id = data.split('_')
    target_user_id = int(target_user_id)
    
    if action == "grant":
        # Grant access
        access_data = load_user_access(ADMIN_ID)
        if "granted_users" not in access_data:
            access_data["granted_users"] = []
        
        if target_user_id not in access_data["granted_users"]:
            access_data["granted_users"].append(target_user_id)
            save_user_access(ADMIN_ID, access_data)
        
        await query.edit_message_text(
            f"✅ Access granted to user {target_user_id}"
        )
        
        # Notify the user
        try:
            await context.bot.send_message(
                chat_id=target_user_id,
                text="✅ Your access request has been approved!\n\nUse /addwallet to add your wallets, then /balance to check them."
            )
        except:
            pass
    
    elif action == "deny":
        await query.edit_message_text(
            f"❌ Access denied to user {target_user_id}"
        )
        
        # Notify the user
        try:
            await context.bot.send_message(
                chat_id=target_user_id,
                text="❌ Your access request was denied."
            )
        except:
            pass

async def revoke_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle revoke button clicks"""
    query = update.callback_query
    await query.answer()
    
    
    # Only admin can revoke
    if query.from_user.id != ADMIN_ID:
        await query.edit_message_text("❌ Only the bot owner can do this.")
        return
    
    data = query.data
    _, target_user_id = data.split('_')
    target_user_id = int(target_user_id)
    
    # Revoke access
    access_data = load_user_access(ADMIN_ID)
    if target_user_id in access_data.get("granted_users", []):
        access_data["granted_users"].remove(target_user_id)
        save_user_access(ADMIN_ID, access_data)
    
    await query.edit_message_text(
        f"✅ Access revoked for user {target_user_id}"
    )
    
    # Notify the user
    try:
        await context.bot.send_message(
            chat_id=target_user_id,
            text="⚠️ Your access has been revoked."
        )
    except:
        pass


def main():
    """Start the bot."""
    print("🤖 Starting ORE V3 Multi-User Telegram Bot...")
    print(f"📊 Wallets directory: {WALLETS_DIR}")
    print("-" * 50)
    
    # Create the Application
    application = Application.builder().token(TELEGRAM_TOKEN).build()
    
    # Add wallet conversation handler
    addwallet_handler = ConversationHandler(
        entry_points=[CommandHandler("addwallet", addwallet_start)],
        states={
            WAITING_ADDRESS: [MessageHandler(filters.TEXT & ~filters.COMMAND, addwallet_receive_address)],
            WAITING_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, addwallet_receive_name)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    
    # Remove wallet conversation handler
    removewallet_handler = ConversationHandler(
        entry_points=[CommandHandler("removewallet", removewallet_start)],
        states={
            WAITING_REMOVE_CONFIRMATION: [MessageHandler(filters.TEXT & ~filters.COMMAND, removewallet_confirm)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    
    # Balance alert conversation handler
    balancealert_handler = ConversationHandler(
        entry_points=[CommandHandler("balancealert", balancealert_start)],
        states={
            WAITING_ALERT_ACTION: [CallbackQueryHandler(balancealert_action)],
            WAITING_ALERT_INTERVAL: [
                CallbackQueryHandler(balancealert_interval),
                MessageHandler(filters.TEXT & ~filters.COMMAND, balancealert_interval)  # For custom text input
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
        per_message=False,
        name="balancealert_conversation",
    )
    
    # Register command handlers
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("refreshmenu", refreshmenu_command))
    application.add_handler(CommandHandler("balance", balance_command))
    
    # OreGained conversation handler
    application.add_handler(addwallet_handler)
    application.add_handler(removewallet_handler)
    application.add_handler(balancealert_handler)
    application.add_handler(CommandHandler("listwallet", listwallet_command))
    application.add_handler(CommandHandler("myrefined", myrefined_command))
    application.add_handler(CommandHandler("diamonds", diamonds_command))
    application.add_handler(CommandHandler("grantaccess", grantaccess_command))
    application.add_handler(CommandHandler("revokeaccess", revokeaccess_command))
    
    # Callback handlers for access control buttons
    application.add_handler(CallbackQueryHandler(access_approval_callback, pattern="^(grant|deny)_"))
    application.add_handler(CallbackQueryHandler(revoke_callback, pattern="^revoke_"))
    
    # Restore existing alert jobs on startup
    def restore_alert_jobs(application):
        """Restore alert jobs for users who have them enabled"""
        if not os.path.exists(ALERTS_DIR):
            return
        
        for filename in os.listdir(ALERTS_DIR):
            if filename.startswith("user_") and filename.endswith("_alert.json"):
                try:
                    user_id = int(filename.split("_")[1])
                    alert_settings = load_user_alert(user_id)
                    
                    if alert_settings.get('enabled'):
                        interval = alert_settings.get('interval_minutes', 60)
                        application.job_queue.run_repeating(
                            send_scheduled_balance,
                            interval=interval * 60,
                            first=10,
                            name=f"balance_alert_{user_id}",
                            user_id=user_id
                        )
                        print(f"  ✓ Restored alert for user {user_id} ({interval} min)")
                except Exception as e:
                    print(f"  ✗ Error restoring alert: {e}")
    
    # Set bot commands in Telegram menu
    print("\n⚙️  Setting up bot commands...")
    application.post_init = set_bot_commands
    
    print("✅ Bot is running!")
    print("\n📱 Features:")
    print("  • Multi-user support (each user has their own wallets)")
    print("  • Interactive wallet management")
    print("  • Real-time portfolio tracking")
    print("  • Automatic balance alerts")
    print("  • Daily ORE balance tracking")
    print("  • Whale conversion stats & APY")
    print("\n🔔 Restoring scheduled alerts...")
    restore_alert_jobs(application)
    print("\nAvailable commands:")
    print("  /start        - Welcome message")
    print("  /balance      - Full portfolio summary")
    print("  /addwallet    - Add wallet")
    print("  /removewallet - Remove wallet")
    print("  /listwallet   - List wallets")
    print("  /balancealert - Setup auto alerts")
    print("  /grantaccess  - Grant access to user")
    print("  /revokeaccess - Revoke user access")
    print("  /help         - Show help")
    print("\n🔄 Press Ctrl+C to stop the bot")
    print("-" * 50 + "\n")
    
    # Run the bot
    print("🔍 Listening for messages...\n")
    application.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)

if __name__ == '__main__':
    main()

"""
Central configuration — all secrets and environment-specific values are loaded
from environment variables (see .env.example). Nothing sensitive is hardcoded.

Load order:
  1. Real environment variables (production / systemd)
  2. A local .env file if python-dotenv is installed (development)
"""
import os

# Optional: load a .env file in development. Safe no-op if not installed.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _req(name: str) -> str:
    """Return a required env var or raise a clear error if missing."""
    val = os.environ.get(name)
    if not val:
        raise RuntimeError(
            f"Missing required environment variable: {name}. "
            f"See .env.example and set it in your environment or .env file."
        )
    return val


def _opt(name: str, default: str = "") -> str:
    """Return an optional env var with a default."""
    return os.environ.get(name, default)


# ── Solana / RPC ──────────────────────────────────────────────────────────────
# Full RPC endpoint including any provider API key, e.g.
#   https://mainnet.helius-rpc.com/?api-key=YOUR_KEY
RPC_URL = _req("RPC_URL")

# Public program ID — not a secret, safe default.
ORE_PROGRAM_ID = _opt("ORE_PROGRAM_ID", "oreV3EG1i9BEgiAJ8b177Z2S2rMarzak4NMv1kULvWv")

# ── Telegram ──────────────────────────────────────────────────────────────────
# Personal/admin bot (private alerts to the owner)
PERSONAL_BOT_TOKEN = _opt("PERSONAL_BOT_TOKEN")
# Public bot (broadcasts to a public channel)
PUBLIC_BOT_TOKEN   = _opt("PUBLIC_BOT_TOKEN")
# Public channel/chat ID the public bot posts to (e.g. -1001234567890)
PUBLIC_CHANNEL     = _opt("PUBLIC_CHANNEL")
# The owner's Telegram user ID — used for admin-only commands + private alerts
ADMIN_ID           = int(_opt("ADMIN_ID", "0"))

# ── Discord ───────────────────────────────────────────────────────────────────
DISCORD_WEBHOOK_URL = _opt("DISCORD_WEBHOOK_URL")

# ── Wallets ───────────────────────────────────────────────────────────────────
# Comma-separated list of wallet addresses to track for the owner's portfolio.
# Example: WALLETS="addr1,addr2,addr3"
WALLETS = [w.strip() for w in _opt("WALLETS", "").split(",") if w.strip()]

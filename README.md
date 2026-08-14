# ORE Monitor

A real-time monitoring and analytics suite for the [ORE](https://ore.com) mining
protocol on Solana. It watches ~24,000 on-chain miner accounts, detects claim
activity as it happens, tracks long-term holders, and delivers alerts and daily
reports over Telegram and Discord.

Built as a set of independent Python services, each responsible for one job and
communicating through shared on-chain data and lightweight local caches.

---

## What it does

**Live claim detection** — polls the ORE program's miner accounts on a fixed
interval, diffs balances against a rolling baseline, and identifies when a wallet
claims its mined rewards. Classifies each claim as full or partial and reports
the amount, remaining balance, and how long the wallet had been holding.

**Whale alerts** — tiers claims by size (fish / whale / mega) and pushes formatted
alerts to Telegram and Discord in real time.

**Diamond-hands tracking** — maintains a running roster of wallets that have held
their mined ORE for 30+ days without claiming, and produces an end-of-day report
covering new miners, folded holders, and full-vs-partial claim volume.

**Motherlode tracker** — watches the protocol's motherlode reward pool and alerts
when it pays out.

**Personal portfolio bot** — a Telegram bot that lets any user register their own
wallets and query balances, refined-ORE earnings over 7d / 30d / year-to-date
windows, and estimated APY derived from the protocol's on-chain reward factor.

---

## Architecture

```
                    ┌─────────────────────┐
                    │   Solana RPC (ORE)   │
                    └──────────┬──────────┘
                               │  getProgramAccounts / getAccountInfo
        ┌──────────────────────┼──────────────────────┐
        │                      │                       │
┌───────▼───────┐   ┌──────────▼──────────┐   ┌────────▼────────┐
│  orillions.py │   │ diamond_tracker_eod │   │   ml_hit.py     │
│ claim monitor │   │  daily EOD report   │   │ motherlode watch│
└───────┬───────┘   └──────────┬──────────┘   └────────┬────────┘
        │                      │                       │
        └──────────────────────┼───────────────────────┘
                               │
                    ┌──────────▼──────────┐
                    │  Telegram / Discord │
                    └─────────────────────┘

┌────────────────────────────────────────────────────────┐
│  tgbot.py — user-facing Telegram bot (balances, APY,    │
│  per-user wallet registration, refined-earnings report) │
└────────────────────────────────────────────────────────┘
```

Each script reads raw account bytes directly from the chain and decodes them
using the ORE V4 account layouts (fixed byte offsets into the `Miner` and
`Treasury` structs). Reward math uses the protocol's `I80F48` fixed-point
reward factor to compute accrued "refined" ORE without a second RPC round-trip.

---

## The scripts

| Script | Role | Runtime |
|--------|------|---------|
| `orillions.py` | Scans all miner accounts, detects and classifies claims, fires whale alerts | long-running service |
| `diamond_tracker_eod.py` | Builds the end-of-day diamond-hands report | daily (cron) |
| `ml_hit.py` | Watches the motherlode pool and alerts on payouts | long-running service |
| `tgbot.py` | User-facing Telegram bot for balances, APY, and earnings | long-running service |

---

## Technical highlights

- **On-chain binary decoding** — parses raw Solana account data by byte offset
  against the ORE V4 `Miner` (752-byte) and `Treasury` (48-byte) layouts, including
  a `I80F48` fixed-point reward-factor calculation for accrued rewards.
- **Scale-aware reward math** — computes each wallet's true refined balance as
  `stored + (treasury_factor − miner_factor) / 2⁴⁸ × unrefined`, matching the
  protocol's own accounting.
- **Stateful claim detection** — a dual-baseline diff (short-interval snapshot +
  daily high-water mark) catches claims reliably across restarts and quiet periods.
- **RPC-conscious design** — a single account scan is shared across features and
  cached to local CSVs, cutting redundant `getProgramAccounts` calls (the most
  expensive RPC operation) by two-thirds.
- **Resilient I/O** — atomic writes and corruption-tolerant loaders keep the
  registries and caches intact across crashes.

---

## Running it

> Requires Python 3.9+ and a Solana RPC endpoint.

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Configure — copy the template and fill in your values
cp .env.example .env
#    then edit .env with your RPC URL, bot tokens, wallet list, etc.

# 3. Run a service
cd scripts
python orillions.py            # claim monitor
python ml_hit.py               # motherlode watcher
python tgbot.py                # user bot
python diamond_tracker_eod.py  # one-shot EOD report
```

All configuration is read from environment variables (see `.env.example`).
No secrets are hardcoded. Runtime state is written under `DATA_DIR` (default
`./data`), which is gitignored.

---

## Notes

This is a personal project built to monitor a live Solana protocol. The account
layouts and reward math target ORE's V4 program. Bot tokens, RPC keys, wallet
addresses, and channel IDs are supplied via environment variables and are not
included in this repository.

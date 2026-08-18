# Examples

Trading strategy examples for Dr. Manhattan library.

## Setup

**1. Create `.env` in project root:**

```env
# Polymarket
POLYMARKET_PRIVATE_KEY=0x...
POLYMARKET_FUNDER=0x...

# Opinion
OPINION_API_KEY=...
OPINION_PRIVATE_KEY=0x...
OPINION_MULTI_SIG_ADDR=0x...

# Limitless
LIMITLESS_PRIVATE_KEY=0x...

# Kalshi (get API keys from https://kalshi.com/api)
KALSHI_API_KEY_ID=your-api-key-id
KALSHI_PRIVATE_KEY_PEM="-----BEGIN RSA PRIVATE KEY-----\n...\n-----END RSA PRIVATE KEY-----"
# Or use a file path instead:
# KALSHI_PRIVATE_KEY_PATH=/path/to/kalshi-private-key.pem
KALSHI_DEMO=false
```

**2. Run from project root:**

```bash
uv run python examples/spread_strategy.py --exchange polymarket --slug fed-decision
```

## list_all_markets.py

**List markets from any exchange.**

```bash
uv run python examples/list_all_markets.py polymarket
uv run python examples/list_all_markets.py opinion
uv run python examples/list_all_markets.py limitless
uv run python examples/list_all_markets.py kalshi
uv run python examples/list_all_markets.py polymarket --limit 50 --open-only
```

## find_common_markets.py

**Find markets that exist on both Polymarket and Opinion exchanges.**

```bash
uv run python examples/find_common_markets.py
```

## spread_strategy.py

**Exchange-agnostic BBO market making strategy.**

Works with Polymarket, Opinion, Limitless, Kalshi, or any exchange implementing the standard interface. On each tick it joins the best bid/ask for every quoted outcome and never shorts (it only sells an outcome it already holds).

**Usage:**
```bash
# Polymarket
uv run python examples/spread_strategy.py --exchange polymarket --slug fed-decision
uv run python examples/spread_strategy.py -e polymarket -m 12345

# Opinion
uv run python examples/spread_strategy.py --exchange opinion --market-id 813
uv run python examples/spread_strategy.py -e opinion --slug bitcoin

# Kalshi (market ID from URL: kalshi.com/markets/.../MARKET-ID)
uv run python examples/spread_strategy.py -e kalshi -m "KXNBABLK-26JAN15MEMORL-ORLPBANCHERO5-1"
uv run python examples/spread_strategy.py -e kalshi -m "KXATPMATCH-26JAN16DAVHUM-HUM" --order-size 1

# Environment variables
EXCHANGE=polymarket MARKET_SLUG=fed-decision uv run python examples/spread_strategy.py
```

**Options:**
- `--exchange, -e`: Exchange name (polymarket, opinion, limitless, kalshi)
- `--market-id, -m`: Market ID (Polymarket: Gamma numeric id, token id, or slug)
- `--slug, -s`: Market slug/keyword for search
- `--max-position`: Max position per outcome (default: 100)
- `--order-size`: Order size (default: 5)
- `--max-delta`: Max position imbalance before throttling the heavier side (default: 20)
- `--interval`: Seconds between ticks (default: 5)
- `--outcome`: Quote only this outcome's book, e.g. `Yes` (default: quote all outcomes)
- `--no-liquidate`: On shutdown, cancel orders but keep the position (default: sell to flat at the bid)
- `--duration`: Auto-stop after N minutes (default: run until interrupted)
- `--env-file`: Path to a `.env` for credentials (default: nearest `.env`)

### Single-outcome market making (one-sided delta)

To make a two-sided market but only ever carry inventory on one side (e.g. accumulate YES, never NO), quote a single outcome and keep the position on shutdown:

```bash
uv run python examples/spread_strategy.py \
  -e polymarket --market-id 2672689 \
  --outcome Yes --order-size 5 --max-position 10 \
  --interval 3 --no-liquidate \
  --env-file /path/to/.env
```

This bids YES to build a position and asks YES only down to flat (the no-short guard prevents going short), so residual delta is always long-or-flat YES.

Notes:
- In single-outcome mode the `delta` metric (max minus min across outcomes) stays 0, so **`--max-position` is the real inventory cap**, not `--max-delta`. Above, YES is capped at 10 contracts (two 5-lots; Polymarket's min order size is 5).
- `--no-liquidate` is what "leaves the delta": the default shutdown sells the position at the bid, which would dump inventory you intend to hold.
- Near a binary resolution a passive maker is adversely selected (a resting bid tends to fill when the outcome is heading against you), so the carried delta is effectively a directional bet. Size `--max-position` accordingly.

**Before trading:** confirm the funder wallet has USDC and exchange allowance with `uv run python scripts/polymarket/check_approval.py`.

**Warning:** This places REAL orders with REAL money.

## spike_strategy.py

**Mean reversion strategy that buys price dips.**

Detects when price drops below EMA baseline and enters expecting bounce back.

**Usage:**
```bash
uv run python examples/spike_strategy.py --exchange polymarket --slug fed-decision
uv run python examples/spike_strategy.py -e polymarket -m 12345 --spike-threshold 0.02
```

**Options:**
- `--exchange, -e`: Exchange name (polymarket, opinion, limitless, kalshi)
- `--market-id, -m`: Market ID
- `--slug, -s`: Market slug/keyword for search
- `--spike-threshold`: Entry threshold (default: 1.5%)
- `--profit-target`: Take profit (default: 3%)
- `--stop-loss`: Stop loss (default: 2%)

**Warning:** This places REAL orders with REAL money.

## tennis_live_state.py

**Observe-only: Polymarket tennis market prices vs live match state, side by side.**

Discovers open Polymarket tennis markets (Gamma `tennis` tag, read-only — no wallet credentials needed), polls the Live Tennis API for the matching in-play matches, and prints each market's prices next to the live scoreboard (sets, games, points, server, derived break point), flagging a divergence whenever the market favorite is not the current scoreboard leader. Places NO orders; a flagged divergence is a prompt for a human to look, not a trade signal.

Vendor disclosure: contributed by the Live Tennis API team (livetennisapi.com), so judge accordingly. Uses the API's free keyed tier — live scores at 30 req/min and 100 req/day, so at the default 60s poll the daily quota lasts about 100 minutes; use `--interval 900` for all-day checks. Add to `.env`:

```env
# Live Tennis API (free key, no card: https://livetennisapi.com/subscribe/free)
LIVETENNIS_API_KEY=...
```

**Usage:**
```bash
uv run python examples/tennis_live_state.py
uv run python examples/tennis_live_state.py --tour atp --interval 900 --duration 120
```

**Options:**
- `--interval`: Seconds between polls (default: 60; floor 60 to respect the free tier)
- `--duration`: Auto-stop after N minutes (default: run until interrupted)
- `--limit`: Max Polymarket tennis markets to scan (default: 200)
- `--tour`: Only watch one tour (atp, wta, challenger, itf, juniors)

## Creating Custom Strategies

Inherit from `Strategy` base class:

```python
from dr_manhattan import Strategy

class MyStrategy(Strategy):
    def on_tick(self):
        self.log_status()
        self.place_bbo_orders()

strategy = MyStrategy(exchange, market_id="123")
strategy.run()
```

## Resources

- [Polymarket Setup Guide](../wiki/exchanges/polymarket_setup.md)

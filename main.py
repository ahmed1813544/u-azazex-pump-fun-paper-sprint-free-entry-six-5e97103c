"""Selective flow-following paper trader for pump.fun bonding curves.

Protocol: agent-fun/replay/v2. The harness sends a hello line, then one
batch per slot carrying events, marks, fills and the account; we answer
each batch with orders. Orders resolve two slots after the batch they
were decided on, against the curve as it then stands, so a buy decided
in a fast move can fill far above the price that justified it. The main
defence is a tight max_slippage_bps on buys: a rejected order costs
nothing, so we would rather be refused than chase a pump that has
already happened. Sells get wide slippage, because being refused on the
way out is the expensive outcome.

Strategy, in one paragraph: most new coins go to zero and a handful run
very hard, so the bot takes many small, equal stakes in coins that show
broad, sustained buying (many distinct buyers, buy volume clearly ahead
of sell volume, real reserves already meaningful), cuts losers quickly,
and lets winners run behind a trailing stop. It never re-enters a coin
it has left, which also keeps the distinct-coin count climbing toward
the guardrail bar, and it loosens its entry bar only if the pace of
completed round trips falls behind what the bar needs.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -------------------------------------------------------
MIN_REAL_SOL = 10.0         # curve must already hold this much real SOL
MAX_REAL_SOL = 48.0         # near graduation the remaining upside is thin
MIN_AGE_SLOTS = 300         # skip the first chaotic moments after launch
MAX_AGE_SLOTS = 60000       # only coins created recently in the window
FLOW_WINDOW = 300           # slots of trade history scored for entry
MIN_TRADES = 12             # trades inside the flow window
MIN_BUYERS = 9              # distinct buyers inside the flow window
MIN_BUY_SOL = 1.8           # gross buy volume inside the flow window
MIN_BUY_SHARE = 0.60        # buy volume / total volume in the window
MIN_NET_SOL = 0.8           # net inflow inside the flow window
MIN_MOMENTUM = -0.05        # price gain across the flow window
MAX_MOMENTUM = 0.60         # already vertical: the move is spent
MIN_PEAK_RATIO = 0.75       # price vs its all-time peak (not crashed)
MAX_PEAK_RATIO = 0.985      # buying the exact top tick rarely pays
MAX_BUYER_SHARE = 0.60      # one wallet must not dominate the buying

# --- sizing and risk -----------------------------------------------------
STAKE_SOL = 0.03
MIN_STAKE_SOL = 0.015       # comfortably above the 0.01 round-trip bar
BUY_SLIPPAGE_BPS = 150
SELL_SLIPPAGE_BPS = 2500
MAX_BUY_ATTEMPTS = 30       # slippage rejections before giving up a coin
RETRY_GAP_SLOTS = 3
EQUITY_HALVE_SOL = 8.6      # below this estimated equity, halve stakes
EQUITY_STOP_SOL = 7.6       # below this, only quota-sized trades

# --- exits ---------------------------------------------------------------
STOP_LOSS = -0.08
TRAIL_ARM = 0.12            # trailing stop arms after this gain
TRAIL_DROP = 0.08           # exit when price falls this far off the peak
TAKE_PROFIT = 0.55
MAX_HOLD_SLOTS = 450
FLOW_EXIT_SHARE = 0.72      # sell share in the last 100 slots ...
FLOW_EXIT_MIN_SOL = 0.8     # ... on at least this much volume exits early

# --- round-trip pace -----------------------------------------------------
PACE_SLOTS_PER_TRIP = 2000  # one completed trip per this many slots
QUOTA_MIN_REAL_SOL = 6.0
QUOTA_MIN_TRADES = 10
QUOTA_MIN_BUYERS = 6
QUOTA_MIN_BUY_SHARE = 0.58
QUOTA_STAKE_SOL = 0.025


class Coin:
    __slots__ = ("mint", "created_slot", "creator", "trades", "peak_price",
                 "last_price", "attempts", "last_attempt_slot", "done")

    def __init__(self, mint, created_slot, creator):
        self.mint = mint
        self.created_slot = created_slot
        self.creator = creator
        self.trades = deque()       # (slot, is_buy, sol, user, price)
        self.peak_price = 0.0
        self.last_price = 0.0
        self.attempts = 0
        self.last_attempt_slot = -10 ** 9
        self.done = False           # held before or given up: never re-enter


class Position:
    __slots__ = ("mint", "entry_slot", "entry_price", "peak_price",
                 "stake_lamports", "selling")

    def __init__(self, mint, entry_slot, entry_price, stake_lamports):
        self.mint = mint
        self.entry_slot = entry_slot
        self.entry_price = entry_price
        self.peak_price = entry_price
        self.stake_lamports = stake_lamports
        self.selling = False


coins = {}
positions = {}          # mint -> Position, for coins we believe we hold
pending_buys = {}       # client_id -> (mint, stake_lamports, decided_slot)
pending_sells = {}      # client_id -> mint
start_slot = None
completed_trips = 0
bought_mints = set()


def curve_price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def is_buy_event(event):
    value = event.get("is_buy")
    return value is True or value == "True" or value == 1


def event_sol(event):
    raw = event.get("quote_amount", event.get("sol_amount", 0))
    try:
        return int(raw) / LAMPORTS
    except (TypeError, ValueError):
        return 0.0


def note_event(state, event):
    mint = event.get("mint")
    if not mint:
        return None
    kind = event.get("event")
    coin = coins.get(mint)
    if coin is None:
        created = event.get("slot") if kind == "CreateEvent" else None
        coin = Coin(mint, created, event.get("creator"))
        coins[mint] = coin
    if kind == "CreateEvent":
        coin.created_slot = event.get("slot")
        coin.creator = event.get("creator")
    elif kind == "TradeEvent":
        price = curve_price(state.curves.get(mint))
        if price > 0:
            coin.last_price = price
            if price > coin.peak_price:
                coin.peak_price = price
        coin.trades.append((event.get("slot", state.slot), is_buy_event(event),
                            event_sol(event), event.get("user"), price))
        horizon = state.slot - FLOW_WINDOW
        while coin.trades and coin.trades[0][0] < horizon:
            coin.trades.popleft()
    return coin


def note_fills(batch):
    global completed_trips
    for fill in batch["fills"]:
        cid = fill.get("client_id", "")
        status = fill.get("status")
        if cid in pending_buys:
            mint, stake, decided = pending_buys.pop(cid)
            if status == "filled":
                tokens = int(fill.get("token_amount", 0))
                spent = int(fill.get("quote_lamports", stake))
                if tokens > 0:
                    positions[mint] = Position(mint, fill.get("slot", decided),
                                               spent / tokens, spent)
                    bought_mints.add(mint)
            elif status in ("rejected", "failed"):
                coin = coins.get(mint)
                if coin is not None and coin.attempts >= MAX_BUY_ATTEMPTS:
                    coin.done = True
        elif cid in pending_sells:
            mint = pending_sells.pop(cid)
            if status == "filled":
                if mint in positions:
                    del positions[mint]
                    completed_trips += 1
                coin = coins.get(mint)
                if coin is not None:
                    coin.done = True
            else:
                pos = positions.get(mint)
                if pos is not None:
                    pos.selling = False
        elif cid.startswith("_") and status == "filled":
            mint = fill.get("mint")
            if mint in positions:
                del positions[mint]
                completed_trips += 1
            coin = coins.get(mint)
            if coin is not None:
                coin.done = True


def flow_stats(coin, window):
    """Buy/sell volume, distinct buyers and momentum over recent trades."""
    cutoff = coin.trades[-1][0] - window if coin.trades else 0
    buy_sol = 0.0
    sell_sol = 0.0
    buyers = {}
    count = 0
    first_price = 0.0
    for slot, bought, sol, user, price in coin.trades:
        if slot < cutoff:
            continue
        count += 1
        if first_price == 0.0 and price > 0:
            first_price = price
        if bought:
            buy_sol += sol
            if user:
                buyers[user] = buyers.get(user, 0.0) + sol
        else:
            sell_sol += sol
    momentum = 0.0
    if first_price > 0 and coin.last_price > 0:
        momentum = coin.last_price / first_price - 1.0
    top_buyer = max(buyers.values()) if buyers else 0.0
    return {
        "count": count,
        "buy_sol": buy_sol,
        "sell_sol": sell_sol,
        "buyers": len(buyers),
        "momentum": momentum,
        "top_buyer_share": top_buyer / buy_sol if buy_sol > 0 else 1.0,
    }


def entry_score(state, coin, quota):
    """A positive score for an acceptable entry, else None. Higher is
    broader, stronger inflow; used only to rank candidates in one batch."""
    curve = state.curves.get(coin.mint)
    if curve is None or curve.complete or coin.done:
        return None
    if coin.mint in positions or coin.attempts >= MAX_BUY_ATTEMPTS:
        return None
    if state.slot - coin.last_attempt_slot < RETRY_GAP_SLOTS:
        return None
    if coin.created_slot is None:
        return None
    age = state.slot - coin.created_slot
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return None
    real_sol = curve.real_quote_reserves / LAMPORTS
    stats = flow_stats(coin, FLOW_WINDOW)
    total = stats["buy_sol"] + stats["sell_sol"]
    if total <= 0:
        return None
    share = stats["buy_sol"] / total
    if quota:
        if real_sol < QUOTA_MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
            return None
        if stats["count"] < QUOTA_MIN_TRADES or stats["buyers"] < QUOTA_MIN_BUYERS:
            return None
        if share < QUOTA_MIN_BUY_SHARE or stats["buy_sol"] < 0.5:
            return None
    else:
        if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
            return None
        if stats["count"] < MIN_TRADES or stats["buyers"] < MIN_BUYERS:
            return None
        if stats["buy_sol"] < MIN_BUY_SOL or share < MIN_BUY_SHARE:
            return None
        if stats["buy_sol"] - stats["sell_sol"] < MIN_NET_SOL:
            return None
        if not MIN_MOMENTUM <= stats["momentum"] <= MAX_MOMENTUM:
            return None
        if coin.peak_price > 0 and not (
                MIN_PEAK_RATIO * coin.peak_price <= coin.last_price
                <= MAX_PEAK_RATIO * coin.peak_price):
            return None
        if stats["top_buyer_share"] > MAX_BUYER_SHARE:
            return None
    return (stats["buyers"] + 4.0 * share
            + min(stats["buy_sol"] - stats["sell_sol"], 6.0))


def estimated_equity_sol(state):
    equity = state.cash / LAMPORTS
    for mint, holding in state.positions.items():
        price = curve_price(state.curves.get(mint))
        equity += holding.token_amount * price / LAMPORTS * 0.985
    return equity


def exit_reason(state, coin, pos):
    price = curve_price(state.curves.get(pos.mint))
    if price <= 0 or pos.entry_price <= 0:
        return None
    if price > pos.peak_price:
        pos.peak_price = price
    gain = price / pos.entry_price - 1.0
    held = state.slot - pos.entry_slot
    if gain <= STOP_LOSS:
        return "stop"
    if gain >= TAKE_PROFIT:
        return "take-profit"
    if (pos.peak_price / pos.entry_price - 1.0 >= TRAIL_ARM
            and price / pos.peak_price - 1.0 <= -TRAIL_DROP):
        return "trailing"
    if held >= MAX_HOLD_SLOTS:
        return "time"
    if held >= 60 and coin is not None and coin.trades:
        stats = flow_stats(coin, 100)
        total = stats["buy_sol"] + stats["sell_sol"]
        if (total >= FLOW_EXIT_MIN_SOL
                and stats["sell_sol"] / total >= FLOW_EXIT_SHARE
                and gain < 0.05):
            return "flow-reversal"
    return None


def on_batch(state, batch):
    global start_slot
    if start_slot is None:
        start_slot = state.slot
    note_fills(batch)
    touched = []
    seen = set()
    for event in batch["events"]:
        coin = note_event(state, event)
        if coin is not None and coin.mint not in seen:
            seen.add(coin.mint)
            touched.append(coin)

    orders = []
    caps = state.hello["caps"]
    order_cap = caps["max_orders_per_batch"]

    # Exits first: freeing a position slot matters more than a new entry,
    # and a held coin is checked on every batch, traded or not.
    for mint in sorted(positions):
        pos = positions[mint]
        if pos.selling or len(orders) >= order_cap:
            continue
        holding = state.positions.get(mint)
        if holding is None or holding.token_amount <= 0:
            continue
        if exit_reason(state, coins.get(mint), pos) is None:
            continue
        cid = state.client_id()
        orders.append({"side": "sell", "client_id": cid, "mint": mint,
                       "token_amount": holding.token_amount,
                       "max_slippage_bps": SELL_SLIPPAGE_BPS})
        pending_sells[cid] = mint
        pos.selling = True

    # Entries: rank this batch's candidates by inflow breadth.
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    if slots_free <= 0 or len(orders) >= order_cap:
        return orders
    elapsed = max(state.slot - start_slot, 0)
    behind_pace = completed_trips * PACE_SLOTS_PER_TRIP < elapsed
    equity = estimated_equity_sol(state)
    quota_only = equity < EQUITY_STOP_SOL

    ranked = []
    for coin in touched:
        score = entry_score(state, coin, quota=False)
        quota = False
        if score is None and behind_pace:
            score = entry_score(state, coin, quota=True)
            quota = score is not None
        if score is not None and not (quota_only and not quota):
            ranked.append((score, coin.mint, coin, quota))
    ranked.sort(key=lambda item: (-item[0], item[1]))

    free_cash = state.free_cash_lamports()
    tx_fee = state.tx_fee_lamports()
    for _score, mint, coin, quota in ranked:
        if slots_free <= 0 or len(orders) >= order_cap:
            break
        stake_sol = QUOTA_STAKE_SOL if quota else STAKE_SOL
        if equity < EQUITY_HALVE_SOL and not quota:
            stake_sol *= 0.5
        stake = int(stake_sol * LAMPORTS)
        stake = min(stake, state.max_buy_lamports(mint))
        if stake < int(MIN_STAKE_SOL * LAMPORTS):
            continue
        if free_cash < stake + tx_fee:
            continue
        cid = state.client_id()
        orders.append({"side": "buy", "client_id": cid, "mint": mint,
                       "quote_lamports": stake,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        pending_buys[cid] = (mint, stake, state.slot)
        coin.attempts += 1
        coin.last_attempt_slot = state.slot
        free_cash -= stake + tx_fee
        slots_free -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)

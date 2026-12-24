"""Early-launch sniper with a rug filter for the pump.fun replay.

Every coin is watched from its CreateEvent. In its first few slots the
bot reads the opening tape: how much the creator bought, how many other
wallets piled in (a launch bundled by many wallets in its first slot is
usually a cluster waiting to dump), whether the creator has already
sold, and how much real SOL the curve holds. Only launches that pass
the filter are bought, in small size (the harness also caps each buy at
1% of the curve's real SOL reserve). Positions take profit fast, cut
losers, never hold long, and leave at once if the creator sells.

Guardrail pacing: the run needs round trips of at least 0.01 SOL on at
least 20 coins. If distinct coins traded lag a pace over the first
hours of block time, the bot opens tiny probe round trips on liquid
curves (buy, then sell as soon as the buy lands) until back on pace.

Deterministic: no clock, no randomness, no network; iteration only
over insertion-ordered dicts fed by the batch stream.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filter -----------------------------------------------------------
MIN_AGE = 0              # youngest age (slots since create) for a buy
MAX_AGE = 3              # oldest age for a first buy
STAKE_SOL = 0.025        # SOL aimed for per coin (cap still applies)
MIN_BUY_SOL = 0.01       # smallest buy worth sending
MIN_RQ_SOL = 5.0         # real SOL reserve window at decision time: only
MAX_RQ_SOL = 15.0        # launches that already drew real money, not yet run
MIN_DEV_BUY_SOL = 0.0    # creator's buys in the create slot
MAX_DEV_BUY_SOL = 2.5
MIN_TRADES = 0           # trades seen before entry
MIN_BUYERS = 0           # distinct non-creator buyers before entry
MAX_BUYERS = 3           # more than this looks bundled
MAX_SELL_RATIO = 0.2     # SOL sold by others / SOL bought, at most
BUY_SLIP_BPS = 10000

# --- exits ------------------------------------------------------------------
TAKE_PROFIT = 0.20       # sell when liquidation value >= cost * (1 + this)
STOP_LOSS = 0.12         # sell when liquidation value <= cost * (1 - this)
MAX_HOLD = 10            # slots held at most
SELL_SLIP_BPS = 10000

# --- guardrail probes -------------------------------------------------------
TARGET_COINS = 26
PACE_SECS = 2 * 3600
PROBE_SOL = 0.012
MAX_PROBES = 1

CURVE_FEE = 0.0125


class Coin:
    __slots__ = ("created", "creator", "dev_buy", "trades", "buyers",
                 "bought", "sold_others", "dev_sold", "done")

    def __init__(self, created, creator):
        self.created = created
        self.creator = creator
        self.dev_buy = 0.0
        self.trades = 0
        self.buyers = set()
        self.bought = 0.0
        self.sold_others = 0.0
        self.dev_sold = False
        self.done = False


coins = {}       # mint -> Coin
held = {}        # mint -> {"opened": slot, "exiting": bool, "filled": bool}
probes = {}      # mint -> True once selling
traded_coins = set()
first_block_time = None


def liquidation_sol(state, mint):
    pos = state.positions.get(mint)
    curve = state.curves.get(mint)
    if pos is None or curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    tokens = pos.token_amount
    gross = curve.virtual_quote_reserves * tokens / (curve.virtual_token_reserves + tokens)
    return gross * (1.0 - CURVE_FEE) / SOL


def qualifies(state, mint, slot):
    coin = coins.get(mint)
    curve = state.curves.get(mint)
    if coin is None or curve is None or curve.complete or coin.done:
        return False
    age = slot - coin.created
    if age < MIN_AGE or age > MAX_AGE:
        return False
    rq = curve.real_quote_reserves / SOL
    if rq < MIN_RQ_SOL or rq > MAX_RQ_SOL:
        return False
    if not (MIN_DEV_BUY_SOL <= coin.dev_buy <= MAX_DEV_BUY_SOL):
        return False
    if coin.trades < MIN_TRADES:
        return False
    if not (MIN_BUYERS <= len(coin.buyers) <= MAX_BUYERS):
        return False
    if coin.dev_sold:
        return False
    if coin.bought > 0 and coin.sold_others / coin.bought > MAX_SELL_RATIO:
        return False
    return True


def on_batch(state, batch):
    global first_block_time
    slot = batch["slot"]
    caps = state.hello["caps"]
    orders = []
    touched = []
    block_time = None

    for e in batch["events"]:
        mint = e["mint"]
        if e.get("block_time") is not None:
            block_time = e["block_time"]
            if first_block_time is None:
                first_block_time = block_time
        if e["event"] == "CreateEvent":
            if mint not in coins:
                coins[mint] = Coin(e["slot"], e.get("creator", ""))
            touched.append(mint)
        elif e["event"] == "TradeEvent":
            coin = coins.get(mint)
            if coin is None:
                coin = Coin(slot, e.get("creator", ""))
                coins[mint] = coin
            sol = int(e.get("quote_amount") or e.get("sol_amount") or 0) / SOL
            user = e.get("user", "")
            coin.trades += 1
            if e["is_buy"]:
                coin.bought += sol
                if user == coin.creator:
                    if e["slot"] == coin.created:
                        coin.dev_buy += sol
                else:
                    coin.buyers.add(user)
            else:
                if user == coin.creator:
                    coin.dev_sold = True
                else:
                    coin.sold_others += sol
            touched.append(mint)
        elif e["event"] == "CompleteEvent":
            coin = coins.get(mint)
            if coin is not None:
                coin.done = True

    for f in batch["fills"]:
        if f.get("status") == "filled" and not str(f.get("client_id", "")).startswith("_"):
            traded_coins.add(f["mint"])
            h = held.get(f["mint"])
            if h is not None:
                h["filled"] = True

    free = state.free_cash_lamports()
    slots_left = caps["max_open_positions"] - state.committed_position_count()

    def try_buy(mint, want_sol):
        nonlocal free
        cap = state.max_buy_lamports(mint)
        amount = min(cap, int(want_sol * SOL))
        if amount < int(MIN_BUY_SOL * SOL):
            return 0
        if len(orders) >= caps["max_orders_per_batch"]:
            return 0
        if free < amount + state.tx_fee_lamports():
            return 0
        orders.append({
            "side": "buy", "mint": mint,
            "quote_lamports": amount, "max_slippage_bps": BUY_SLIP_BPS,
        })
        free -= amount + state.tx_fee_lamports()
        return amount

    def try_sell(mint):
        pos = state.positions.get(mint)
        if pos is None or len(orders) >= caps["max_orders_per_batch"]:
            return False
        orders.append({
            "side": "sell", "mint": mint,
            "token_amount": pos.token_amount, "max_slippage_bps": SELL_SLIP_BPS,
        })
        return True

    # --- exits ----------------------------------------------------------------
    for mint in list(held):
        h = held[mint]
        curve = state.curves.get(mint)
        pos = state.positions.get(mint)
        if curve is not None and curve.complete:
            del held[mint]
            continue
        if pos is None:
            if h["filled"] and not any(
                p.order["mint"] == mint for p in state.pending.values()
            ):
                del held[mint]
            continue
        if h["exiting"]:
            continue
        value = liquidation_sol(state, mint)
        cost = pos.cost_lamports / SOL
        coin = coins.get(mint)
        if (
            value >= cost * (1.0 + TAKE_PROFIT)
            or value <= cost * (1.0 - STOP_LOSS)
            or slot - h["opened"] >= MAX_HOLD
            or (coin is not None and coin.dev_sold)
        ):
            if try_sell(mint):
                h["exiting"] = True

    # --- probe exits ------------------------------------------------------------
    for mint in list(probes):
        curve = state.curves.get(mint)
        pos = state.positions.get(mint)
        if curve is not None and curve.complete:
            del probes[mint]
            continue
        if pos is not None and not probes[mint]:
            if try_sell(mint):
                probes[mint] = True
        elif pos is None and (
            probes[mint]
            or not any(p.order["mint"] == mint for p in state.pending.values())
        ):
            del probes[mint]

    # --- sniper entries -----------------------------------------------------------
    seen = set()
    for mint in touched:
        if mint in seen or mint in held or mint in probes:
            continue
        seen.add(mint)
        if slots_left <= 0:
            break
        coin = coins.get(mint)
        if coin is None or coin.done:
            continue
        if slot - coin.created > MAX_AGE:
            coin.done = True
            continue
        if not qualifies(state, mint, slot):
            continue
        if try_buy(mint, STAKE_SOL):
            held[mint] = {"opened": slot, "exiting": False, "filled": False}
            coin.done = True
            slots_left -= 1

    # --- guardrail probes -----------------------------------------------------------
    if (
        first_block_time is not None
        and block_time is not None
        and len(probes) < MAX_PROBES
        and slots_left > 0
        and len(traded_coins) < TARGET_COINS
    ):
        elapsed = max(0, block_time - first_block_time)
        due = TARGET_COINS * min(1.0, elapsed / PACE_SECS)
        if len(traded_coins) + len(probes) < due:
            for mint in touched:
                if mint in held or mint in probes or mint in traded_coins:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves < 5 * SOL:
                    continue
                if try_buy(mint, PROBE_SOL):
                    probes[mint] = False
                    slots_left -= 1
                break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)

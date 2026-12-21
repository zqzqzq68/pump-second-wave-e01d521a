"""Second-wave reclaim bot for the pumpfun-replay hello/batch/orders/slot protocol.

Idea: most fresh pump.fun coins die in their first minutes, and the very first
spike is usually one wallet. This bot waits for a second wave instead: a coin
must have pulled in real SOL, several distinct buyers and a buy-dominated tape,
and its price must still be near its peak (a reclaim, not a falling knife)
before any paper SOL goes in. Exits are mechanical: a profit ladder, a hard
stop, a trailing stop once a trade has worked, and a time stop so a slot in
the five-position book is never parked in a dead coin. A late-window relax
keeps the twenty-distinct-mint guardrail reachable without forcing early junk.
Everything is a pure function of the batches seen: no clock, no randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
SLIP_BPS = 2500


class Coin:
    __slots__ = (
        "mint", "born_slot", "trades", "buyers", "buy_sol", "sell_sol",
        "birth_price", "peak_price", "peak_real", "history", "creator",
    )

    def __init__(self, mint, slot, price, creator):
        self.mint = mint
        self.born_slot = slot
        self.trades = 0
        self.buyers = set()
        self.buy_sol = 0
        self.sell_sol = 0
        self.birth_price = price
        self.peak_price = price
        self.peak_real = 0
        self.history = []
        self.creator = creator


class Book:
    """Per-position memory the account snapshot does not carry."""

    __slots__ = ("entry_slot", "entry_real", "peak_ratio", "trimmed")

    def __init__(self, slot, real):
        self.entry_slot = slot
        self.entry_real = real
        self.peak_ratio = 1.0
        self.trimmed = False


coins = {}
books = {}
ever_bought = set()
first_slot = None


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def note_event(state, event):
    mint = event.get("mint")
    if not mint:
        return
    slot = event.get("slot", state.slot)
    curve = state.curves.get(mint)
    price = price_of(curve)
    kind = event.get("event")
    if kind == "CreateEvent":
        if mint not in coins:
            coins[mint] = Coin(mint, slot, price, event.get("creator") or event.get("user"))
        return
    coin = coins.get(mint)
    if coin is None:
        # First seen mid-life (no create in this window): anchor birth here.
        coin = Coin(mint, slot, price, event.get("creator"))
        coins[mint] = coin
    if kind != "TradeEvent":
        return
    coin.trades += 1
    amount = int(event.get("sol_amount") or event.get("quote_amount") or 0)
    if event.get("is_buy"):
        coin.buy_sol += amount
        user = event.get("user")
        if user and user != coin.creator:
            coin.buyers.add(user)
    else:
        coin.sell_sol += amount
    if price > coin.peak_price:
        coin.peak_price = price
    if curve is not None and curve.real_quote_reserves > coin.peak_real:
        coin.peak_real = curve.real_quote_reserves
    if price > 0 and (not coin.history or slot - coin.history[-1][0] >= 25):
        coin.history.append((slot, price))
        if len(coin.history) > 240:
            del coin.history[:120]


def momentum(coin, slot, price):
    """Price versus roughly a hundred slots ago; 1.0 when history is thin."""
    old = None
    for when, then in coin.history:
        if when <= slot - 100:
            old = then
        else:
            break
    if not old:
        return 1.0
    return price / old


def entry_score(state, coin, curve, relaxed):
    """Return (score, target_lamports) or None when the coin is not buyable."""
    slot = state.slot
    age = slot - coin.born_slot
    price = price_of(curve)
    if price <= 0 or coin.birth_price <= 0 or curve.complete:
        return None
    real = curve.real_quote_reserves
    run_up = price / coin.birth_price
    off_peak = price / coin.peak_price if coin.peak_price > 0 else 0.0
    tape = coin.buy_sol + coin.sell_sol
    buy_share = coin.buy_sol / tape if tape > 0 else 0.0
    mom = momentum(coin, slot, price)
    if relaxed:
        ok = (
            10 <= age <= 6000
            and real >= int(0.8 * SOL)
            and coin.trades >= 6
            and len(coin.buyers) >= 3
            and 1.25 <= run_up <= 20.0
            and off_peak >= 0.55
        )
    else:
        ok = (
            80 <= age <= 2500
            and real >= int(6.0 * SOL)
            and coin.trades >= 35
            and len(coin.buyers) >= 15
            and buy_share >= 0.68
            and 1.6 <= run_up <= 5.0
            and 0.58 <= off_peak <= 0.88
            and mom >= 1.03
        )
    if not ok:
        return None
    # Strength blends breadth (buyers), depth (real SOL) and tape dominance;
    # run-up past ~6x adds nothing, it only adds exit risk.
    strength = (
        min(len(coin.buyers), 40) / 40.0
        + min(real / (30.0 * SOL), 1.0)
        + buy_share
        + min(run_up, 6.0) / 6.0
        + min(mom, 1.5) / 1.5
    )
    target = int((0.08 + 0.04 * strength) * SOL)
    return strength, target


def exit_orders(state, orders, budget):
    """Mechanical exits first, so a freed position slot can be reused."""
    for mint in sorted(state.positions):
        if len(orders) >= budget:
            break
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete or holding.cost_lamports <= 0:
            continue
        if any(p.order["mint"] == mint for p in state.pending.values()):
            continue
        book = books.get(mint)
        if book is None:
            book = Book(state.slot, curve.real_quote_reserves)
            books[mint] = book
        value = holding.token_amount * price_of(curve)
        ratio = value / holding.cost_lamports
        if ratio > book.peak_ratio:
            book.peak_ratio = ratio
        held = state.slot - book.entry_slot
        liquidity_gone = (
            book.entry_real > 0
            and curve.real_quote_reserves < 0.35 * book.entry_real
        )
        sell_all = (
            ratio <= 0.80
            or ratio >= 2.6
            or (book.peak_ratio >= 1.3 and ratio <= 0.75 * book.peak_ratio)
            or held >= 2500
            or liquidity_gone
        )
        if sell_all:
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SLIP_BPS,
            })
            books.pop(mint, None)
        elif ratio >= 1.8 and not book.trimmed:
            book.trimmed = True
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": holding.token_amount // 2,
                "max_slippage_bps": SLIP_BPS,
            })
    return orders


def on_batch(state, batch):
    global first_slot
    if first_slot is None:
        first_slot = state.slot
    for event in batch["events"]:
        note_event(state, event)
    caps = state.hello["caps"]
    budget = caps["max_orders_per_batch"]
    orders = exit_orders(state, [], budget)

    elapsed = state.slot - first_slot
    # The guardrail wants round trips on twenty distinct mints; only relax
    # the entry bar when time, not taste, is what threatens it.
    relaxed = elapsed > 18000 and len(ever_bought) < 24
    desperate = elapsed > 38000 and len(ever_bought) < 22

    slots_free = caps["max_open_positions"] - state.committed_position_count()
    # Sells queued above free their slot only once filled, so do not count
    # them here; the position cap would reject the buy anyway.
    if slots_free <= 0 or len(orders) >= budget:
        return orders
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    # Keep a cash buffer for fees and later, better coins.
    spendable = free - int(0.6 * SOL)

    candidates = []
    for mint, coin in coins.items():
        if mint in ever_bought or mint in state.positions:
            continue
        curve = state.curves.get(mint)
        if curve is None:
            continue
        scored = entry_score(state, coin, curve, relaxed or desperate)
        if scored is None and desperate:
            real = curve.real_quote_reserves
            if real >= int(0.5 * SOL) and coin.trades >= 4 and not curve.complete:
                scored = (0.1, int(0.06 * SOL))
        if scored is not None:
            candidates.append((scored[0], mint, scored[1]))
    candidates.sort(key=lambda item: (-item[0], item[1]))

    for _score, mint, target in candidates:
        if slots_free <= 0 or len(orders) >= budget:
            break
        cap = state.max_buy_lamports(mint)
        amount = min(target, cap * 95 // 100, spendable)
        if amount < int(0.05 * SOL):
            continue
        orders.append({
            "side": "buy", "mint": mint, "quote_lamports": amount,
            "max_slippage_bps": SLIP_BPS,
        })
        ever_bought.add(mint)
        curve = state.curves[mint]
        books[mint] = Book(state.slot, curve.real_quote_reserves)
        spendable -= amount + tx
        slots_free -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)

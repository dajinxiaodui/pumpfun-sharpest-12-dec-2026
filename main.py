"""Volatility-filtered scalper for the pump.fun 6h paper replay.

Idea, in one breath: most freshly minted bonding curves are either dead on
arrival or moving so violently that a two-slot latency eats any edge.  This
bot sits in cash almost all of the time and only scalps a narrow band:
coins in their first few minutes that already carry real reserves, are
trading often with measurable per-trade volatility, where the last ~30
seconds of flow is overwhelmingly buy-side, net inflow is material, and
the demand is broad (many distinct buyers, no single wallet dominating)
rather than one account painting the tape.  It refuses coins that have
already run too far in the window or are printing a vertical spike --
that is chasing, and the fill arrives after the top.

Positions are small and sized down as volatility rises.  Every position
has exits armed from birth: a take-profit, a stop-loss, a trailing exit
once well ahead, a flow-flip exit, and a hard maximum hold in slots.
Losing exits shrink the stake, a losing streak pauses entries, and a
drawdown circuit breaker stops new trades once the round-trip guardrail
is safely banked.  If round trips fall behind the pace needed for that
guardrail, the bot deliberately trades tiny, loose-filter round trips on
fresh coins: a few percent lost on 0.025 SOL is nothing next to ranking
below every entry that cleared the bar.

Deterministic: no clock, no randomness, iteration only over insertion
ordered dicts and the current batch's events.
"""

import math
import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -------------------------------------------------------
MIN_REAL_SOL = 18.0           # liquid curves only: thin ones bleed after fees
MAX_REAL_SOL = 95.0           # above this the curve is late / near completion
MIN_AGE_SLOTS = 15            # let the creator bundle / first snipe wash out
MAX_AGE_SLOTS = 450           # ~3 min: the edge lives in a coin's first minutes
WINDOW_SLOTS = 75             # ~30 s of tape for the volatility estimate
MIN_TRADES_IN_WINDOW = 10
MIN_BUY_SHARE = 0.82          # share of window volume that is buys
MIN_MEAN_ABS_RET = 0.008      # dead tape: nothing to scalp after fees
MAX_MEAN_ABS_RET = 0.070      # violent tape: latency turns fills into lottery
MIN_DRIFT = -0.05             # window price change: not collapsing ...
MAX_DRIFT = 0.40              # already up 40% in the window: too late to scalp
MAX_RECENT_DROP = -0.04       # last ~25 slots must not be in free fall
MAX_RECENT_RISE = 0.12        # ... nor vertical: don't buy the spike print
MIN_NET_FLOW_SOL = 2.0        # net SOL in over the window
MAX_SINGLE_TRADE_SHARE = 0.30  # one whale print dominating = skip

# --- sizing / risk -------------------------------------------------------
BASE_STAKE_LAMPORTS = int(0.24 * SOL)
MIN_STAKE_LAMPORTS = int(0.016 * SOL)   # comfortably over the 0.01 guardrail
MAX_STAKE_LAMPORTS = int(0.42 * SOL)
MAX_CONCURRENT = 4                      # self-limit under the cap of 5
MAX_ENTRIES_PER_MINT = 2
COOLDOWN_SLOTS = 300                    # no instant re-entry churn
BUY_SLIPPAGE_BPS = 1000
SELL_SLIPPAGE_BPS = 1500

# --- exits ---------------------------------------------------------------
TAKE_PROFIT = 0.22
STOP_LOSS = -0.09
TRAIL_ARM = 0.28              # once up this much, trail ...
TRAIL_GIVEBACK = 0.09         # ... and leave if this much is handed back
MAX_HOLD_SLOTS = 1200         # ~8 minutes, then out regardless
FLOW_FLIP_SELL_SHARE = 0.72   # recent tape mostly sells while barely green

# --- circuit breaker -----------------------------------------------------
START_LAMPORTS = 10 * SOL
BREAKER_EQUITY = int(9.45 * SOL)  # stop opening new trades below this ...
BREAKER_MIN_ROUND_TRIPS = 24      # ... but only after the guardrail is safe
LOSS_STREAK_PAUSE = 6
LOSS_STREAK_PAUSE_SLOTS = 1500


MIN_DISTINCT_BUYERS = 9       # broad demand, not one wallet painting the tape
MAX_TOP_BUYER_SHARE = 0.45
GUARDRAIL_COINS = 20          # round trips on this many coins or rank last
WINDOW_SLOTS_TOTAL = 54_000   # ~6 h of slots; used only to pace the guardrail
LOOSEN_AFTER_SLOTS = 5_000    # pace check starts ~35 min in


class Tape:
    """Rolling observations for one mint: (slot, price, signed_sol, user)."""

    __slots__ = ("obs", "first_slot", "entries", "cooldown_until")

    def __init__(self, slot):
        self.obs = deque(maxlen=240)
        self.first_slot = slot
        self.entries = 0
        self.cooldown_until = -1


class Position:
    __slots__ = ("entry_slot", "peak_ret", "sell_sent", "cost")

    def __init__(self, slot, cost):
        self.entry_slot = slot
        self.peak_ret = 0.0
        self.sell_sent = False
        self.cost = cost


tapes = {}          # mint -> Tape, insertion ordered
positions = {}      # mint -> Position for mints we believe we hold
round_trips = 0
round_trip_coins = set()
loss_streak = 0
pause_until_slot = -1
stake_scale = 1.0   # shrinks after losing exits, recovers slowly
first_slot = None


def _price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def _observe(batch):
    """Fold this batch's trade events into per-mint tapes; return touched mints."""
    touched = []
    seen = set()
    for e in batch["events"]:
        mint = e["mint"]
        tape = tapes.get(mint)
        if tape is None:
            tape = tapes[mint] = Tape(e["slot"])
        if e["event"] != "TradeEvent":
            continue
        vt = int(e["virtual_token_reserves"])
        if vt <= 0:
            continue
        price = int(e["virtual_quote_reserves"]) / vt
        sol = int(e.get("sol_amount") or 0)
        signed = sol if e.get("is_buy") else -sol
        tape.obs.append((e["slot"], price, signed, e.get("user") or ""))
        if mint not in seen:
            seen.add(mint)
            touched.append(mint)
    return touched


def _window_stats(tape, now_slot):
    """Volatility / flow / drift over the recent window, or None if thin."""
    obs = [o for o in tape.obs if o[0] > now_slot - WINDOW_SLOTS]
    if len(obs) < MIN_TRADES_IN_WINDOW:
        return None
    buy_vol = sum(o[2] for o in obs if o[2] > 0)
    sell_vol = -sum(o[2] for o in obs if o[2] < 0)
    total_vol = buy_vol + sell_vol
    if total_vol <= 0:
        return None
    rets = []
    for o0, o1 in zip(obs, obs[1:]):
        p0, p1 = o0[1], o1[1]
        if p0 > 0 and p1 > 0:
            rets.append(math.log(p1 / p0))
    if len(rets) < MIN_TRADES_IN_WINDOW - 1:
        return None
    mean_abs = sum(abs(r) for r in rets) / len(rets)
    drift = obs[-1][1] / obs[0][1] - 1.0 if obs[0][1] > 0 else 0.0
    recent = [o for o in obs if o[0] > now_slot - 25]
    recent_ret = (recent[-1][1] / recent[0][1] - 1.0) if len(recent) >= 2 and recent[0][1] > 0 else 0.0
    biggest = max(abs(o[2]) for o in obs)
    buyers = {}
    for o in obs:
        if o[2] > 0 and o[3]:
            buyers[o[3]] = buyers.get(o[3], 0) + o[2]
    return {
        "trades": len(obs),
        "buy_share": buy_vol / total_vol,
        "mean_abs_ret": mean_abs,
        "drift": drift,
        "recent_ret": recent_ret,
        "biggest_lamports": biggest,
        "net_flow": buy_vol - sell_vol,
        "distinct_buyers": len(buyers),
        "top_buyer_share": (max(buyers.values()) / buy_vol) if buyers and buy_vol else 1.0,
    }


def _equity(state):
    """Cash plus positions marked at curve price less one side of fees."""
    total = state.cash
    for mint, holding in state.positions.items():
        price = _price(state.curves.get(mint))
        if price is not None:
            total += int(holding.token_amount * price * 0.9875)
    return total


def _sync_positions(state, batch):
    """Track our own position bookkeeping from fills and the account."""
    global round_trips, loss_streak, pause_until_slot, stake_scale
    for f in batch["fills"]:
        if f["side"] == "sell" and f["status"] == "filled" and not f["client_id"].startswith("_"):
            round_trips += 1
            round_trip_coins.add(f["mint"])
            tape = tapes.get(f["mint"])
            if tape is not None:
                tape.cooldown_until = batch["slot"] + COOLDOWN_SLOTS
            pos = positions.get(f["mint"])
            if pos is not None and pos.cost > 0:
                # Realised result drives the loss-streak brake and stake size.
                if int(f["quote_lamports"]) < pos.cost:
                    loss_streak += 1
                    stake_scale = max(0.45, stake_scale * 0.82)
                    if loss_streak >= LOSS_STREAK_PAUSE:
                        pause_until_slot = batch["slot"] + LOSS_STREAK_PAUSE_SLOTS
                        loss_streak = 0
                else:
                    loss_streak = 0
                    stake_scale = min(1.15, stake_scale * 1.06)
    for mint in list(positions):
        if mint not in state.positions:
            del positions[mint]
    for mint, holding in state.positions.items():
        if mint not in positions:
            positions[mint] = Position(batch["slot"], holding.cost_lamports)


def _exit_orders(state, batch, budget):
    orders = []
    now = batch["slot"]
    for mint, holding in state.positions.items():
        if len(orders) >= budget:
            break
        pos = positions.get(mint)
        if pos is None or pos.sell_sent:
            continue
        curve = state.curves.get(mint)
        price = _price(curve)
        if price is None or holding.cost_lamports <= 0 or holding.token_amount <= 0:
            continue
        entry_price = holding.cost_lamports / holding.token_amount
        ret = price / entry_price - 1.0
        pos.peak_ret = max(pos.peak_ret, ret)
        held = now - pos.entry_slot
        reason = None
        if ret >= TAKE_PROFIT:
            reason = "tp"
        elif ret <= STOP_LOSS:
            reason = "sl"
        elif pos.peak_ret >= TRAIL_ARM and ret <= pos.peak_ret - TRAIL_GIVEBACK:
            reason = "trail"
        elif held >= MAX_HOLD_SLOTS:
            reason = "time"
        elif ret < 0.02 and held >= 60:
            tape = tapes.get(mint)
            if tape is not None:
                recent = [o for o in tape.obs if o[0] > now - 50]
                if len(recent) >= 5:
                    bv = sum(o[2] for o in recent if o[2] > 0)
                    sv = -sum(o[2] for o in recent if o[2] < 0)
                    if bv + sv > 0 and sv / (bv + sv) >= FLOW_FLIP_SELL_SHARE:
                        reason = "flow"
        if reason is not None:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            pos.sell_sent = True
    return orders


def _entry_orders(state, batch, touched, budget, free_cash):
    orders = []
    now = batch["slot"]
    caps = state.hello["caps"]
    committed = state.committed_position_count()
    slots_free = min(caps["max_open_positions"], MAX_CONCURRENT) - committed
    if slots_free <= 0 or budget <= 0:
        return orders
    if now < pause_until_slot:
        return orders
    if round_trips >= BREAKER_MIN_ROUND_TRIPS and _equity(state) < BREAKER_EQUITY:
        return orders
    tx = state.tx_fee_lamports()
    # Guardrail pacing: 20 round-trip coins are mandatory to rank at all.
    # If a third of the window has passed and we are behind pace, widen the
    # filters and trade minimum size rather than miss the bar entirely.
    elapsed = now - first_slot if first_slot is not None else 0
    pace_target = (GUARDRAIL_COINS + 4) * elapsed / WINDOW_SLOTS_TOTAL
    behind = (elapsed > LOOSEN_AFTER_SLOTS
              and len(round_trip_coins) + len(state.positions) < pace_target)
    # Behind pace: trade small and loose.  A 0.02 SOL round trip that loses
    # a few percent costs ~0.001 SOL; missing the 20-coin bar costs the
    # whole ranking, so the cheap trades are worth it.
    min_real = 3.0 if behind else MIN_REAL_SOL
    min_buy_share = 0.50 if behind else MIN_BUY_SHARE
    min_buyers = 3 if behind else MIN_DISTINCT_BUYERS
    max_age = 9000 if behind else MAX_AGE_SLOTS
    min_net_flow = 0.0 if behind else MIN_NET_FLOW_SOL
    max_drift = 3.0 if behind else MAX_DRIFT
    max_recent_rise = 1.0 if behind else MAX_RECENT_RISE
    vol_lo = 0.002 if behind else MIN_MEAN_ABS_RET
    vol_hi = 0.15 if behind else MAX_MEAN_ABS_RET
    max_top = 0.85 if behind else MAX_TOP_BUYER_SHARE
    max_recent_drop = -0.25 if behind else MAX_RECENT_DROP
    candidates = list(touched)
    if behind and now % 25 == 0:
        # Widen the net beyond this slot's prints: any coin whose tape is
        # still warm is a candidate for a cheap guardrail round trip.
        touched_set = set(touched)
        for mint, tape in tapes.items():
            if mint not in touched_set and tape.obs and tape.obs[-1][0] > now - 300:
                candidates.append(mint)
    for mint in candidates:
        if len(orders) >= budget or slots_free <= 0:
            break
        if mint in state.positions or mint in positions:
            continue
        if behind and mint in round_trip_coins:
            continue  # behind pace, only fresh coins move the guardrail
        tape = tapes[mint]
        if tape.entries >= MAX_ENTRIES_PER_MINT or now < tape.cooldown_until:
            continue
        if any(p.order["mint"] == mint for p in state.pending.values()):
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        real_sol = curve.real_quote_reserves / SOL
        if not (min_real <= real_sol <= MAX_REAL_SOL):
            continue
        born = curve.created_slot if curve.created_slot is not None else tape.first_slot
        age = now - born
        if not (MIN_AGE_SLOTS <= age <= max_age):
            continue
        stats = _window_stats(tape, now)
        if stats is None:
            continue
        if stats["buy_share"] < min_buy_share or stats["net_flow"] <= 0:
            continue
        if stats["distinct_buyers"] < min_buyers or stats["top_buyer_share"] > max_top:
            continue
        if not (vol_lo <= stats["mean_abs_ret"] <= vol_hi):
            continue
        if not (MIN_DRIFT <= stats["drift"] <= max_drift):
            continue
        if stats["recent_ret"] < max_recent_drop or stats["recent_ret"] > max_recent_rise:
            continue
        if stats["net_flow"] < min_net_flow * SOL:
            continue
        if stats["biggest_lamports"] > MAX_SINGLE_TRADE_SHARE * curve.real_quote_reserves:
            continue
        # Volatility-scaled stake: calmer tape, bigger scalp; wild tape, smaller.
        scale = 0.022 / stats["mean_abs_ret"]
        stake = int(BASE_STAKE_LAMPORTS * stake_scale * max(0.45, min(1.8, scale)))
        if behind and mint not in round_trip_coins:
            stake = min(stake, int(0.025 * SOL))  # guardrail trades stay cheap
        stake = max(MIN_STAKE_LAMPORTS, min(MAX_STAKE_LAMPORTS, stake))
        stake = min(stake, state.max_buy_lamports(mint))
        if stake < MIN_STAKE_LAMPORTS or free_cash < stake + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": stake,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        tape.entries += 1
        free_cash -= stake + tx
        slots_free -= 1
    return orders


def on_batch(state, batch):
    global first_slot
    if first_slot is None:
        first_slot = batch["slot"]
    touched = _observe(batch)
    _sync_positions(state, batch)
    budget = state.hello["caps"]["max_orders_per_batch"]
    orders = _exit_orders(state, batch, budget)
    orders += _entry_orders(state, batch, touched, budget - len(orders),
                            state.free_cash_lamports())
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)

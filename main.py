"""Pump.fun 6h paper-trading bot (agent-fun/replay/v2, stdlib only).

Strategy, in plain words:
  * Follow momentum: buy a coin whose mark price rose >=4% over the last
    6 batches, or a fresh coin that surged >=8% within its first 4 batches.
  * Small fixed size (0.4 SOL) so the 10 SOL bankroll cycles through many
    coins; never more than 5 open positions.
  * Exit fast: take profit at +15%, stop loss at -10%, trailing exit -8%
    from the peak while in profit, a 60-batch time exit, and an exit when
    the bonding curve is nearly complete (real SOL reserves >= 70 SOL).
  * Only buy while the move is still rising on the latest batch, so a
    momentum signal that already reversed does not get chased.
  * A 30-batch cooldown stops the bot re-buying a coin it just sold.
  * Fully deterministic: mints are scanned in sorted order, no randomness,
    no clock, no network. One JSON reply per batch, echoing its seq.
"""

import json
import sys

BUY_LAMPORTS = 400_000_000          # 0.4 SOL per entry
MIN_ROUND_TRIP = 10_000_000         # 0.01 SOL, the guardrail minimum
CASH_BUFFER = 50_000_000            # keep 0.05 SOL cash in reserve
MAX_POSITIONS = 5
HISTORY = 8                         # batches of price history kept
MOMENTUM_WINDOW = 6
MOMENTUM_MIN = 0.04                 # +4% over the window
FRESH_WINDOW = 4
FRESH_MIN = 0.08                    # +8% since first seen
TAKE_PROFIT = 1.15
STOP_LOSS = 0.90
TRAIL_DROP = 0.92                   # sell if price falls 8% off its peak
MAX_HOLD_BATCHES = 60
COOLDOWN_BATCHES = 30
CURVE_NEAR_COMPLETE = 70_000_000_000  # 70 SOL of real reserves
SLIPPAGE_BPS = 500
RESERVE_CAP_BPS = 80                # stay under the 100 bps order cap


def price_of(vq, vt):
    """SOL (lamports) per token from virtual reserves, or None."""
    if vt > 0 and vq > 0:
        return vq / vt
    return None


def main():
    cash = 0
    max_positions = MAX_POSITIONS
    max_orders = 16
    seq = 0
    counter = 0
    # mint -> list of recent prices (oldest first, at most HISTORY)
    history = {}
    # mint -> batch seq when first seen
    first_seen = {}
    # mint -> real SOL reserves from the latest trade event
    real_sol = {}
    # mint -> {"entry": price, "peak": price, "batch": seq}
    held = {}
    completed = set()
    sold_at = {}

    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            cash = int(msg["capital"]["lamports"])
            max_positions = int(msg["caps"]["max_open_positions"])
            max_orders = int(msg["caps"]["max_orders_per_batch"])
            continue
        if kind == "done":
            break
        if kind != "batch":
            continue
        seq = int(msg["seq"])

        # ---- ingest marks: official per-mint prices for this batch ----
        marks = {}
        for mark in msg.get("marks", []):
            p = price_of(int(mark["virtual_quote_reserves"]),
                         int(mark["virtual_token_reserves"]))
            if p is not None:
                marks[mark["mint"]] = p

        # ---- ingest events: fresh mints, completions, trade prices ----
        for ev in msg.get("events", []):
            mint = ev.get("mint")
            if mint is None:
                continue
            if ev["event"] == "CompleteEvent":
                completed.add(mint)
                continue
            if ev["event"] == "CreateEvent":
                if mint not in first_seen:
                    first_seen[mint] = seq
                continue
            if ev["event"] == "TradeEvent":
                if mint not in first_seen:
                    first_seen[mint] = seq
                real_sol[mint] = int(ev["real_sol_reserves"])
                if mint not in marks:
                    p = price_of(int(ev["virtual_sol_reserves"]),
                                int(ev["virtual_token_reserves"]))
                    if p is not None:
                        marks[mint] = p

        # ---- update price history from this batch's marks ----
        for mint, p in marks.items():
            hist = history.get(mint)
            if hist is None:
                history[mint] = [p]
                first_seen.setdefault(mint, seq)
            else:
                hist.append(p)
                if len(hist) > HISTORY:
                    del hist[0]

        # ---- sync holdings with the harness account (ground truth) ----
        account = msg.get("account", {})
        cash = int(account.get("cash_lamports", cash))
        live = {}
        for pos in account.get("positions", []):
            mint = pos["mint"]
            tokens = int(pos["token_amount"])
            cost = int(pos["cost_lamports"])
            live[mint] = tokens
            entry = cost / tokens if tokens > 0 else 0.0
            old = held.get(mint)
            if old is None:
                held[mint] = {"entry": entry, "peak": entry, "batch": seq}
            else:
                old["entry"] = entry
        for mint in list(held):
            if mint not in live:
                del held[mint]
                sold_at[mint] = seq

        # ---- update peaks for held coins ----
        for mint in held:
            p = marks.get(mint)
            if p is not None and p > held[mint]["peak"]:
                held[mint]["peak"] = p

        orders = []

        # ---- sells first: exits free slots and lock in results ----
        for mint in sorted(held):
            info = held[mint]
            p = marks.get(mint)
            tokens = live.get(mint, 0)
            if tokens <= 0:
                continue
            reason = None
            if mint in completed:
                reason = "complete"
            elif real_sol.get(mint, 0) >= CURVE_NEAR_COMPLETE:
                reason = "curve-full"
            elif p is not None:
                if p >= info["entry"] * TAKE_PROFIT:
                    reason = "take-profit"
                elif p <= info["entry"] * STOP_LOSS:
                    reason = "stop-loss"
                elif p > info["entry"] and p <= info["peak"] * TRAIL_DROP:
                    reason = "trailing"
                elif seq - info["batch"] >= MAX_HOLD_BATCHES:
                    reason = "time-exit"
            if reason is not None and len(orders) < max_orders:
                counter += 1
                orders.append({
                    "side": "sell",
                    "client_id": "s%06d" % counter,
                    "mint": mint,
                    "token_amount": str(tokens),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })

        # ---- buys: momentum on coins we do not hold ----
        open_slots = max_positions - len(held)
        if open_slots > 0:
            for mint in sorted(history):
                if len(orders) >= max_orders or open_slots <= 0:
                    break
                if mint in held or mint in completed:
                    continue
                if seq - sold_at.get(mint, -10 ** 9) < COOLDOWN_BATCHES:
                    continue
                hist = history[mint]
                if len(hist) < MOMENTUM_WINDOW:
                    continue
                now = hist[-1]
                ref = hist[-MOMENTUM_WINDOW]
                if now <= hist[-2]:
                    continue  # move already reversing; do not chase it
                fresh = seq - first_seen.get(mint, seq) <= FRESH_WINDOW
                surge = now >= hist[0] * (1.0 + FRESH_MIN)
                momentum = ref > 0 and now >= ref * (1.0 + MOMENTUM_MIN)
                if not (momentum or (fresh and surge)):
                    continue
                size = BUY_LAMPORTS
                real_q = None
                for mark in msg.get("marks", []):
                    if mark["mint"] == mint:
                        real_q = int(mark["real_quote_reserves"])
                        break
                if real_q is not None:
                    cap = real_q * RESERVE_CAP_BPS // 10000
                    if cap < size:
                        size = cap
                room = cash - CASH_BUFFER
                if room < size:
                    size = room
                if size < MIN_ROUND_TRIP:
                    continue
                counter += 1
                orders.append({
                    "side": "buy",
                    "client_id": "b%06d" % counter,
                    "mint": mint,
                    "quote_lamports": str(size),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                open_slots -= 1

        out.write(json.dumps({"type": "reply", "seq": seq,
                              "orders": orders}, separators=(",", ":")))
        out.write("\n")
        out.flush()


if __name__ == "__main__":
    main()

"""Pump21 paper bot: hello batch orders slot protocol, momentum with probes."""
import os
import sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot
SOL = 1_000_000_000
tapes = {}
held = {}
probes = {}
done_coins = set()
state0 = {"t0": None, "t1": None, "fills": 0}

def tape(mint):
    return tapes.setdefault(mint, {"born": None, "tr": [], "tries": 0, "exit": -10**9})

def flow(t, now, w):
    s = 0.0
    for slot, buy, sol, user, price in reversed(t["tr"]):
        if slot <= now - w:
            break
        s += sol if buy else -sol
    return s

def signal(t, now, rq):
    if rq < 1.5 or rq > 70 or t["born"] is None or now - t["born"] < 300:
        return False
    buy = sell = old = new = 0.0
    buys = 0
    users = {}
    start = -1.0
    high = last = 0.0
    for slot, is_buy, sol, user, price in t["tr"]:
        if slot <= now - 40:
            start = price
            continue
        if start < 0:
            start = price
        signed = sol if is_buy else -sol
        if slot <= now - 20:
            old += signed
        else:
            new += signed
        if is_buy:
            buy += sol
            buys += 1
            users[user] = users.get(user, 0.0) + sol
        else:
            sell += sol
        high = max(high, price)
        last = price
    if buys < 3 or len(users) < 4 or buy - sell < 0.8 or start <= 0:
        return False
    up = last / start - 1
    return 0.03 <= up <= 1.2 and last >= high * 0.94 and new > 0 and new >= old

def on_batch(state, batch):
    now = batch["slot"]
    traded = []
    for f in batch["fills"]:
        if f["status"] == "filled" and not f["client_id"].startswith("_"):
            state0["fills"] += 1
            done_coins.add(f["mint"])
    for e in batch["events"]:
        if e.get("block_time") is not None:
            if state0["t0"] is None:
                state0["t0"] = e["block_time"]
            state0["t1"] = max(state0["t1"] or 0, e["block_time"])
        t = tape(e["mint"])
        if e["event"] == "CreateEvent":
            t["born"] = e["slot"]
        elif e["event"] == "TradeEvent":
            price = int(e["virtual_quote_reserves"]) / max(1, int(e["virtual_token_reserves"]))
            t["tr"].append((e["slot"], e["is_buy"], int(e["sol_amount"]) / SOL, e["user"], price))
            if e["mint"] not in traded:
                traded.append(e["mint"])
    for mint in traded:
        tr = tapes[mint]["tr"]
        while tr and tr[0][0] <= now - 60:
            tr.pop(0)

    orders = []
    cap = state.hello["caps"]["max_orders_per_batch"]
    tx = state.tx_fee_lamports() / SOL
    pending = {p.order["mint"] for p in state.pending.values()}
    # exits
    for mint in list(held):
        h = held[mint]
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending:
                del held[mint]
                tape(mint)["exit"] = now
            continue
        h["filled"] = True
        if curve is None or curve.complete:
            continue
        tokens = pos.token_amount
        value = tokens * curve.virtual_quote_reserves / (curve.virtual_token_reserves + tokens) / SOL * 0.9875 - tx
        cost = pos.cost_lamports / SOL
        h["peak"] = max(h["peak"], value)
        h["value"] = value
        out = h["out"] or value < cost * 0.82
        out = out or (h["peak"] >= cost * 1.08 and value < h["peak"] * 0.75)
        out = out or now - h["opened"] > 1200
        if out and mint not in pending and len(orders) < cap:
            h["out"] = True
            orders.append({"side": "sell", "mint": mint, "token_amount": tokens, "max_slippage_bps": 10000})

    for mint in list(probes):
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending:
                del probes[mint]
            continue
        if curve and not curve.complete and mint not in pending and len(orders) < cap:
            orders.append({"side": "sell", "mint": mint, "token_amount": pos.token_amount, "max_slippage_bps": 10000})
    free = state.free_cash_lamports() / SOL
    slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    exposure = sum(h["spent"] for h in held.values())

    for mint in traded:
        if len(orders) >= cap:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in pending or mint in probes:
            continue
        t = tapes[mint]
        rq = curve.real_quote_reserves / SOL
        h = held.get(mint)
        if h is None:
            if slots_left <= 1 or len(held) >= 4 or t["tries"] >= 2 or now - t["exit"] < 150:
                continue
            if not signal(t, now, rq):
                continue
            want = 0.1
        else:
            if h["out"] or not h["filled"] or h["spent"] >= 1.1 or rq > 70:
                continue
            pos = state.positions.get(mint)
            if pos is None or h["value"] < pos.cost_lamports / SOL or flow(t, now, 40) <= 0:
                continue
            want = min(0.25, 1.2 - h["spent"])
        amount = min(state.max_buy_lamports(mint) / SOL, want, 5.0 - exposure, free - tx)
        if amount < 0.01:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": int(amount * SOL), "max_slippage_bps": 1500})
        free -= amount + tx
        exposure += amount
        if h is None:
            held[mint] = {"opened": now, "peak": 0.0, "spent": amount, "out": False, "filled": False, "value": 0.0}
            t["tries"] += 1
            slots_left -= 1
        else:
            h["spent"] += amount

    # probes guarantee 20+ coins with 0.02 SOL round trips, paced over 4 hours
    if not probes and slots_left > 0 and state0["t0"] is not None:
        pace = min(1.0, ((state0["t1"] or state0["t0"]) - state0["t0"]) / 14400)
        if len(done_coins) < 28 * pace or len(done_coins) < 24:
            for mint in traded:
                if len(orders) >= cap or probes:
                    break
                if mint in held or mint in pending or mint in state.positions or mint in done_coins:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete or curve.real_quote_reserves / SOL < 3:
                    continue
                if free < 0.02 + 2 * tx:
                    break
                orders.append({"side": "buy", "mint": mint, "quote_lamports": 20_000_000, "max_slippage_bps": 1500})
                probes[mint] = True
    return orders

if __name__ == "__main__":
    makefun_bot.run(on_batch)

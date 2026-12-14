"""Does entering a long-standing consensus do worse than entering a fresh one?

For every paper consensus entry, reconstruct which tracked traders were on that side at entry
time and how long each had held it (from open/flip/close events; positions held before we
started tracking count as old). Then compare returns of entries whose supporters were mostly
fresh against entries whose supporters were mostly old.

Return per trade is price-based (side x exit/entry - 1), so sizing and rebalances don't distort
it; open trades are marked at the current price.
"""
import bisect
from collections import defaultdict


def consensus_entry_age(db, marks: dict, fresh_hours: float = 72) -> dict:
    fills = db.q("SELECT * FROM paper_fills WHERE strategy='consensus' ORDER BY id")
    trades, open_by_coin = [], {}
    for f in fills:
        if f["reason"].startswith("consensus lost"):
            t = open_by_coin.pop(f["coin"], None)
            if t:
                t["exit_px"], t["exit_ts"] = f["px"], f["ts"]
        elif f["reason"].startswith("consensus ") and f["coin"] not in open_by_coin:
            t = {"coin": f["coin"], "side": 1 if f["delta"] > 0 else -1, "entry_px": f["px"], "ts": f["ts"]}
            open_by_coin[f["coin"]] = t
            trades.append(t)
    if not trades:
        return {"trades": 0}

    coins = {t["coin"] for t in trades}
    ph = ",".join("?" * len(coins))
    ev = defaultdict(list)  # (addr, coin) -> [(ts, kind, prev, new)]
    for e in db.q(f"SELECT address, coin, ts, kind, prev_szi, new_szi FROM events "
                  f"WHERE kind IN ('open','flip','close') AND coin IN ({ph}) ORDER BY ts", tuple(coins)):
        ev[(e["address"], e["coin"])].append((e["ts"], e["kind"], e["prev_szi"], e["new_szi"]))
    cur = defaultdict(dict)
    for p in db.q(f"SELECT address, coin, szi FROM trader_positions WHERE coin IN ({ph})", tuple(coins)):
        cur[p["coin"]][p["address"]] = p["szi"]
    addrs = {a for a, _ in ev} | {a for c in cur.values() for a in c}

    def supporter_age(addr, coin, side, T):
        """Hours the trader had held `side` at T; None = not holding; inf = since before tracking."""
        es = ev.get((addr, coin), [])
        i = bisect.bisect_right([x[0] for x in es], T)
        if i > 0:
            ts, kind, prev, new = es[i - 1]
            if kind == "close" or (new > 0) != (side > 0):
                return None
            return (T - ts) / 3600
        if i < len(es):  # first lifecycle event is after T: was it holding before?
            _, kind, prev, new = es[i]
            return float("inf") if prev and (prev > 0) == (side > 0) and kind in ("close", "flip") else None
        szi = cur[coin].get(addr)  # never opened/closed while tracked: held throughout if still held
        return float("inf") if szi and (szi > 0) == (side > 0) else None

    rows = []
    for t in trades:
        ages = [a for a in (supporter_age(x, t["coin"], t["side"], t["ts"] + 1) for x in addrs) if a is not None]
        exit_px = t.get("exit_px") or marks.get(t["coin"])
        if not exit_px or not ages:
            continue
        fresh = sum(1 for a in ages if a <= fresh_hours)
        rows.append({"coin": t["coin"], "ret": t["side"] * (exit_px / t["entry_px"] - 1),
                     "closed": "exit_px" in t, "fresh_share": fresh / len(ages), "supporters": len(ages),
                     "day1": t["ts"] - trades[0]["ts"] < 6 * 3600})

    def cohort(rs):
        if not rs:
            return {"n": 0}
        rets = sorted(r["ret"] for r in rs)
        return {"n": len(rs), "avg_ret_pct": round(100 * sum(rets) / len(rets), 2),
                "median_ret_pct": round(100 * rets[len(rets) // 2], 2),
                "win_rate": round(sum(1 for r in rets if r > 0) / len(rets), 2),
                "closed": sum(1 for r in rs if r["closed"])}

    return {
        "trades": len(rows), "fresh_hours": fresh_hours,
        "mostly_fresh": cohort([r for r in rows if r["fresh_share"] >= 0.5]),
        "mixed": cohort([r for r in rows if 0 < r["fresh_share"] < 0.5]),
        "all_old": cohort([r for r in rows if r["fresh_share"] == 0]),
        "first_day_entries": cohort([r for r in rows if r["day1"]]),
        "later_entries": cohort([r for r in rows if not r["day1"]]),
    }

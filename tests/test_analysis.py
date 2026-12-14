from app.analysis import consensus_entry_age
from app.db import DB

H = 3600


def test_cohorts_split_fresh_and_old():
    db = DB(":memory:")
    ins = lambda *r: db.x("INSERT INTO events(ts,address,coin,kind,prev_szi,new_szi,px) VALUES(?,?,?,?,?,?,1)", r)
    fill = lambda ts, coin, d, px, reason: db.x(
        "INSERT INTO paper_fills(ts,strategy,source,coin,delta,px,fee,reason) VALUES(?, 'consensus','consensus',?,?,?,0,?)",
        (ts, coin, d, px, reason))
    # OLD: three traders held BTC short since before tracking, closed later
    for a in "abc":
        ins(500 * H, a, "BTC", "close", -1, 0)
    fill(100 * H, "BTC", -1, 100, "consensus 0L/3S")
    fill(400 * H, "BTC", 1, 110, "consensus lost (0L/1S)")    # lost 10%
    # FRESH: three traders opened ETH short within the day before entry
    for a in "abc":
        ins(90 * H, a, "ETH", "open", 0, -1)
    fill(100 * H, "ETH", -1, 10, "consensus 0L/3S")             # still open, marked below
    r = consensus_entry_age(db, {"ETH": 9.0}, fresh_hours=72)
    assert r["mostly_fresh"]["n"] == 1 and r["mostly_fresh"]["avg_ret_pct"] == 10.0
    assert r["all_old"]["n"] == 1 and r["all_old"]["avg_ret_pct"] == -10.0

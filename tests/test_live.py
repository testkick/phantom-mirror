import asyncio

import pytest

from app.config import Config
from app.db import DB
from app.engine import Engine
from app.live import LiveTrader

ACCT = "0x" + "e" * 40


def addr(i):
    return "0x" + f"{i:040x}"


class FakeHL:
    def __init__(self, equity=100.0, positions=None):
        self.equity, self.pos = equity, positions or {}

    async def state(self, a):
        return {"account_value": self.equity, "positions": {c: {"szi": s} for c, s in self.pos.items()}}


class FakeEx:
    """Live-style executor that records orders and fills them at mid."""
    live = True

    def __init__(self, hl):
        self.hl, self.orders = hl, []

    async def set_leverage(self, coin, lev):
        return {"status": "ok"}

    def round_size(self, coin, sz):
        return round(sz, 4)

    async def open(self, coin, is_buy, sz, mid):
        self.orders.append(("open", coin, is_buy, sz))
        self.hl.pos[coin] = self.hl.pos.get(coin, 0) + (sz if is_buy else -sz)
        return {"filled": sz, "avg_px": mid}

    async def reduce(self, coin, sz, mid, is_buy):
        self.orders.append(("reduce", coin, is_buy, sz))
        self.hl.pos[coin] = self.hl.pos.get(coin, 0) + (sz if is_buy else -sz)
        return {"filled": sz, "avg_px": mid}


def setup(n_traders=6, **over):
    cfg = Config()
    cfg.live_mode, cfg.hl_account_address = "live", ACCT
    cfg.consensus_min_traders, cfg.consensus_min_share = 3, 0.0
    cfg.consensus_exit_min_traders, cfg.consensus_exit_min_share = 2, 0.0
    cfg.live_max_positions, cfg.live_exposure, cfg.live_max_position_usd = 2, 1.0, 1e9
    for k, v in over.items():
        setattr(cfg, k, v)
    db = DB(":memory:")
    for i in range(n_traders):
        db.x("INSERT INTO traders(address,chain,role,added_at) VALUES(?, 'hl', 'voter', 0)", (addr(i),))
    eng = Engine(db, cfg)
    hl = FakeHL(equity=100.0)
    ex = FakeEx(hl)
    return db, eng, LiveTrader(db, cfg, eng, hl, executor=ex), hl, ex


def votes(eng, coin, longs, shorts, mids, t):
    """Make the first `longs` traders long and the next `shorts` short `coin`."""
    for i in range(longs + shorts):
        s = 1 if i < longs else -1
        cur = eng.db.one("SELECT szi FROM trader_positions WHERE address=? AND coin=?", (addr(i), coin))
        pos = {r["coin"]: {"szi": r["szi"], "entry_px": 1, "leverage": 1}
               for r in eng.db.q("SELECT * FROM trader_positions WHERE address=?", (addr(i),))}
        pos[coin] = {"szi": s, "entry_px": 1, "leverage": 1}
        eng.ingest_trader(addr(i), {"account_value": 1e6, "positions": pos}, mids, t)


def drop(eng, coin, who, mids, t):
    for i in who:
        pos = {r["coin"]: {"szi": r["szi"], "entry_px": 1, "leverage": 1}
               for r in eng.db.q("SELECT * FROM trader_positions WHERE address=?", (addr(i),)) if r["coin"] != coin}
        eng.ingest_trader(addr(i), {"account_value": 1e6, "positions": pos}, mids, t)


MIDS = {"BTC": 100.0, "ETH": 10.0, "SOL": 5.0, "DOGE": 1.0}


def test_enters_strongest_signals_sized_from_equity_and_caps_positions():
    db, eng, L, hl, ex = setup()
    for i in range(6):
        eng.ingest_trader(addr(i), {"account_value": 1e6, "positions": {}}, MIDS, 1)
    votes(eng, "BTC", 0, 4, MIDS, 2)      # 4 short
    votes(eng, "ETH", 0, 6, MIDS, 2)      # 6 short: strongest
    votes(eng, "SOL", 3, 0, MIDS, 2)      # 3 long... overwritten by ETH loop? no: different coin
    asyncio.run(L.run(MIDS, 3))
    opened = [o[1] for o in ex.orders]
    assert opened == ["ETH", "BTC"]                       # 2 slots, strongest first
    p = L.positions()
    assert p["ETH"]["size"] == pytest.approx(-5.0)        # $100 equity / 2 slots = $50 at $10
    assert p["BTC"]["size"] == pytest.approx(-0.5)


def test_skips_orders_under_minimum_and_explains():
    db, eng, L, hl, ex = setup(live_max_positions=20)
    for i in range(6):
        eng.ingest_trader(addr(i), {"account_value": 1e6, "positions": {}}, MIDS, 1)
    votes(eng, "ETH", 0, 6, MIDS, 2)
    asyncio.run(L.run(MIDS, 3))                          # $100 / 20 = $5 per position
    assert ex.orders == [] and "minimum order" in L.last["note"]


def test_never_trades_a_coin_you_hold_manually_and_exits_when_support_goes():
    db, eng, L, hl, ex = setup()
    hl.pos["BTC"] = 0.3                                   # yours, opened by hand
    for i in range(6):
        eng.ingest_trader(addr(i), {"account_value": 1e6, "positions": {}}, MIDS, 1)
    votes(eng, "BTC", 0, 5, MIDS, 2)
    votes(eng, "ETH", 0, 5, MIDS, 2)
    asyncio.run(L.run(MIDS, 3))
    assert [o[1] for o in ex.orders] == ["ETH"]
    drop(eng, "ETH", range(4), MIDS, 4)                   # only 1 short left: below exit minimum of 2
    asyncio.run(L.run(MIDS, 5))
    assert ex.orders[-1][:2] == ("reduce", "ETH") and "ETH" not in L.positions()
    assert hl.pos["BTC"] == 0.3                           # untouched


def test_pause_and_daily_loss_stop_entries_but_not_exits():
    db, eng, L, hl, ex = setup(live_consensus_daily_loss_usd=10)
    for i in range(6):
        eng.ingest_trader(addr(i), {"account_value": 1e6, "positions": {}}, MIDS, 1)
    votes(eng, "ETH", 0, 5, MIDS, 2)
    L.set_paused(True)
    asyncio.run(L.run(MIDS, 3))
    assert ex.orders == []
    L.set_paused(False)
    asyncio.run(L.run(MIDS, 4))
    assert len(ex.orders) == 1
    hl.equity = 80.0                                      # -$20 today: over the $10 limit
    votes(eng, "BTC", 0, 5, MIDS, 5)
    drop(eng, "ETH", range(4), MIDS, 5)
    asyncio.run(L.run(MIDS, 6))
    assert [o[:2] for o in ex.orders[1:]] == [("reduce", "ETH")]   # exit ran, BTC entry did not
    assert L.last["halt_reason"] == "daily loss limit"


def test_skip_existing_signals_waits_for_a_fresh_one():
    db, eng, L, hl, ex = setup(live_skip_existing_signals=True)
    for i in range(6):
        eng.ingest_trader(addr(i), {"account_value": 1e6, "positions": {}}, MIDS, 1)
    votes(eng, "ETH", 0, 5, MIDS, 2)                      # already active when live starts
    asyncio.run(L.run(MIDS, 3))
    assert ex.orders == []
    votes(eng, "BTC", 0, 5, MIDS, 4)                      # forms after start: eligible
    asyncio.run(L.run(MIDS, 5))
    assert [o[1] for o in ex.orders] == ["BTC"]
    drop(eng, "ETH", range(5), MIDS, 6)                   # ETH signal ends...
    asyncio.run(L.run(MIDS, 7))
    votes(eng, "ETH", 0, 5, MIDS, 8)                      # ...and forms again: now eligible
    asyncio.run(L.run(MIDS, 9))
    assert [o[1] for o in ex.orders] == ["BTC", "ETH"]


def test_position_closed_outside_the_bot_is_released():
    db, eng, L, hl, ex = setup()
    for i in range(6):
        eng.ingest_trader(addr(i), {"account_value": 1e6, "positions": {}}, MIDS, 1)
    votes(eng, "ETH", 0, 5, MIDS, 2)
    asyncio.run(L.run(MIDS, 3))
    hl.pos["ETH"] = 0                                     # you closed it in Phantom
    drop(eng, "ETH", range(5), MIDS, 4)
    asyncio.run(L.run(MIDS, 5))
    assert "ETH" not in L.positions()
    assert db.one("SELECT status FROM live_orders ORDER BY id DESC LIMIT 1")["status"] == "info"


def test_refuses_main_wallet_key_and_falls_back_to_dry_run():
    from eth_account import Account
    acct = Account.create()
    cfg = Config()
    cfg.live_mode, cfg.hl_account_address, cfg.hl_agent_private_key = "live", acct.address, acct.key.hex()
    db = DB(":memory:")
    L = LiveTrader(db, cfg, Engine(db, cfg), FakeHL())
    assert L.mode == "dryrun" and "main wallet" in L.error


def test_live_without_key_stays_in_dry_run_and_key_never_exposed():
    cfg = Config()
    cfg.live_mode, cfg.hl_agent_private_key = "live", ""
    db = DB(":memory:")
    L = LiveTrader(db, cfg, Engine(db, cfg), FakeHL())
    assert L.mode == "dryrun" and "HL_ACCOUNT_ADDRESS" in L.error
    cfg.hl_agent_private_key = "0xsecret"
    assert "0xsecret" not in str(cfg.public())


def test_dry_run_simulates_without_touching_the_account():
    cfg = Config()
    cfg.live_mode, cfg.hl_account_address = "dryrun", ACCT
    cfg.consensus_min_traders, cfg.consensus_min_share, cfg.live_max_positions = 3, 0.0, 2
    db = DB(":memory:")
    for i in range(6):
        db.x("INSERT INTO traders(address,chain,added_at) VALUES(?, 'hl', 0)", (addr(i),))
    eng = Engine(db, cfg)
    hl = FakeHL(equity=100.0)
    L = LiveTrader(db, cfg, eng, hl)
    for i in range(6):
        eng.ingest_trader(addr(i), {"account_value": 1e6, "positions": {}}, MIDS, 1)
    votes(eng, "ETH", 0, 5, MIDS, 2)
    asyncio.run(L.run(MIDS, 3))
    o = db.one("SELECT * FROM live_orders")
    assert o["status"] == "dryrun" and o["fill_px"] == pytest.approx(10 * 0.99)   # pessimistic slippage
    assert hl.pos == {}                                                           # nothing sent

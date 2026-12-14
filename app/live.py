"""Live mode: trade the consensus signals on your own Hyperliquid account (Phantom perps).

Modes (LIVE_MODE):
  off     - nothing happens
  dryrun  - every decision is made against your real account balance (HL_ACCOUNT_ADDRESS)
            and logged with the order it would send; fills are simulated at mid +/- slippage
  live    - orders are sent to Hyperliquid, signed by an API wallet (HL_AGENT_PRIVATE_KEY)

The API wallet can place and cancel orders for your account but cannot withdraw. Using the
main wallet's own key is refused. Phantom shows the resulting positions, because Phantom perps
are this same Hyperliquid account.

Rules:
  - Follows the same consensus board as the paper strategy, but holds at most LIVE_MAX_POSITIONS
    (strongest signals first) because a small account can't hold 30 positions above
    Hyperliquid's $10 minimum order.
  - Size per position = equity x LIVE_EXPOSURE / LIVE_MAX_POSITIONS, capped at LIVE_MAX_POSITION_USD.
  - Exits with the same rule as paper (support below the exit minimum, or the majority flips).
  - Only touches coins it opened itself. A coin you hold manually is never traded.
  - LIVE_SKIP_EXISTING_SIGNALS: ignore signals already active when live mode starts, so you only
    enter a coin once its consensus has ended and formed again.
  - Halts new entries (exits still run) when paused, or after losing LIVE_DAILY_LOSS_USD today.
"""
import asyncio
import json
import math
import time

from .engine import _sign


class SimExecutor:
    """Dry run: fills at mid +/- the slippage limit (pessimistic)."""
    live = False

    def __init__(self, slippage: float):
        self.slippage = slippage

    async def set_leverage(self, coin, lev):
        return {"status": "ok"}

    def round_size(self, coin, sz):
        return round(sz, 6)

    async def open(self, coin, is_buy, sz, mid):
        px = mid * (1 + self.slippage) if is_buy else mid * (1 - self.slippage)
        return {"filled": sz, "avg_px": px, "detail": "simulated"}

    async def reduce(self, coin, sz, mid, is_buy):
        px = mid * (1 + self.slippage) if is_buy else mid * (1 - self.slippage)
        return {"filled": sz, "avg_px": px, "detail": "simulated"}


class HLExecutor:
    """Real orders through the official SDK, signed by an API wallet."""
    live = True

    def __init__(self, agent_key: str, account_address: str, base_url: str, slippage: float, dexs: list[str]):
        from eth_account import Account
        from hyperliquid.exchange import Exchange
        self.agent = Account.from_key(agent_key)
        if self.agent.address.lower() == account_address.lower():
            raise ValueError("HL_AGENT_PRIVATE_KEY is your main wallet's key. Create an API wallet on "
                             "app.hyperliquid.xyz/API and use its key instead.")
        self.slippage = slippage
        self.ex = Exchange(self.agent, base_url, account_address=account_address, perp_dexs=dexs)
        self.levered: set[str] = set()

    def _sz_decimals(self, coin):
        info = self.ex.info
        return info.asset_to_sz_decimals[info.coin_to_asset[info.name_to_coin[coin]]]

    def round_size(self, coin, sz):
        d = self._sz_decimals(coin)
        return math.floor(sz * 10 ** d) / 10 ** d

    @staticmethod
    def _parse(resp) -> dict:
        try:
            st = resp["response"]["data"]["statuses"][0]
        except Exception:
            return {"filled": 0.0, "avg_px": None, "detail": json.dumps(resp)[:300]}
        if "filled" in st:
            return {"filled": float(st["filled"]["totalSz"]), "avg_px": float(st["filled"]["avgPx"]), "detail": "filled"}
        return {"filled": 0.0, "avg_px": None, "detail": json.dumps(st)[:300]}

    async def set_leverage(self, coin, lev):
        if coin in self.levered:
            return {"status": "ok"}
        r = await asyncio.to_thread(self.ex.update_leverage, int(lev), coin, True)
        if isinstance(r, dict) and r.get("status") == "ok":
            self.levered.add(coin)
        return r

    async def open(self, coin, is_buy, sz, mid):
        return self._parse(await asyncio.to_thread(self.ex.market_open, coin, is_buy, sz, None, self.slippage))

    async def reduce(self, coin, sz, mid, is_buy):
        # reduce-only: can never flip or grow a position by accident
        return self._parse(await asyncio.to_thread(self.ex.market_close, coin, sz, None, self.slippage))


class LiveTrader:
    def __init__(self, db, cfg, engine, hl, executor=None):
        self.db, self.cfg, self.engine, self.hl = db, cfg, engine, hl
        self.mode = cfg.live_mode if cfg.live_mode in ("dryrun", "live") else "off"
        self.error: str | None = None
        self.executor = executor
        self.last: dict = {}
        if self.mode == "live" and executor is None:
            missing = [n for n, v in (("HL_ACCOUNT_ADDRESS", cfg.hl_account_address),
                                      ("HL_AGENT_PRIVATE_KEY", cfg.hl_agent_private_key)) if not v]
            if missing:
                self.error = "Live mode needs " + " and ".join(missing) + ". Staying in dry run."
                self.mode = "dryrun"
            else:
                try:
                    dexs = [""] + (["xyz"] if cfg.live_allow_hip3 else [])
                    self.executor = HLExecutor(cfg.hl_agent_private_key, cfg.hl_account_address,
                                               cfg.hl_exchange_url, cfg.live_slippage, dexs)
                except Exception as e:
                    self.error = f"Couldn't start live trading: {e}. Staying in dry run."
                    self.mode = "dryrun"
        if self.mode == "dryrun" and self.executor is None:
            self.executor = SimExecutor(cfg.live_slippage)
        # a mode change starts a fresh book; positions from the other mode are not carried over
        if self.mode != "off" and self._kv("live_mode_started") != self.mode:
            self.db.x("DELETE FROM live_positions WHERE mode<>?", (self.mode,))
            self._set("live_mode_started", self.mode)
            self._set("live_mode_since", time.time())
            self._set("live_initial_signals", None)

    # ---------------------------------------------------------------- small helpers
    def _kv(self, k, default=None):
        r = self.db.one("SELECT v FROM kv WHERE k=?", (k,))
        return json.loads(r["v"]) if r else default

    def _set(self, k, v):
        if v is None:
            self.db.x("DELETE FROM kv WHERE k=?", (k,))
        else:
            self.db.x("INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)", (k, json.dumps(v)))

    def paused(self) -> bool:
        return bool(self._kv("live_paused", False))

    def set_paused(self, p: bool):
        self._set("live_paused", bool(p))

    def positions(self) -> dict[str, dict]:
        return {r["coin"]: r for r in self.db.q("SELECT * FROM live_positions WHERE mode=?", (self.mode,))}

    def _log(self, now, coin, action, side, usd, sz, ref_px, res, status, detail="", pnl=0.0):
        self.db.x("INSERT INTO live_orders(ts,mode,coin,action,side,usd,sz,ref_px,fill_px,filled_sz,status,detail,pnl) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (now, self.mode, coin, action, side, usd, sz, ref_px, (res or {}).get("avg_px"),
                   (res or {}).get("filled", 0.0), status, (detail or (res or {}).get("detail", ""))[:300], pnl))

    async def account(self) -> dict:
        """Equity and all positions on the account (manual ones included)."""
        if self.cfg.hl_account_address:
            st = await self.hl.state(self.cfg.hl_account_address.lower())
            return {"equity": st["account_value"], "positions": {c: p["szi"] for c, p in st["positions"].items()}}
        if self.mode == "live":
            raise RuntimeError("HL_ACCOUNT_ADDRESS not set")
        return {"equity": self.cfg.live_dryrun_equity, "positions": {}}  # dry run without an address

    # ---------------------------------------------------------------- one poll
    async def run(self, mids: dict, now: float) -> None:
        if self.mode == "off":
            return
        cfg = self.cfg
        acct = await self.account()
        held = self.positions()
        if self.mode == "dryrun":  # simulated book: real balance + simulated realized and open P&L
            realized = self.db.one("SELECT COALESCE(SUM(pnl),0) s FROM live_orders WHERE mode='dryrun' AND ts>=?",
                                   (self._kv("live_mode_since", 0),))["s"]
            equity = acct["equity"] + realized + sum(p["size"] * (mids.get(c, p["entry_px"]) - p["entry_px"])
                                                     for c, p in held.items())
        else:
            equity = acct["equity"]
            for coin in list(held):  # closed outside the bot (by you, or liquidated): stop managing it
                if abs(acct["positions"].get(coin, 0.0)) < 1e-12:
                    self.db.x("DELETE FROM live_positions WHERE mode=? AND coin=?", (self.mode, coin))
                    self._log(now, coin, "gone", "", 0, 0, mids.get(coin), None, "info",
                              "position no longer on the account; stopped managing it")
                    del held[coin]

        # day-start equity for the daily loss limit (UTC day)
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        ds = self._kv("live_day_start")
        if not ds or ds["day"] != day:
            ds = {"day": day, "equity": equity}
            self._set("live_day_start", ds)
        loss_halt = equity < ds["equity"] - cfg.live_consensus_daily_loss_usd
        halted = self.paused() or loss_halt

        board = self.engine.consensus_board()
        th = self.engine.thresholds()
        active = {c for c, b in board.items() if b["signal"]}
        initial = self._kv("live_initial_signals")
        if initial is None:
            initial = sorted(active)
            self._set("live_initial_signals", initial)
        # a pre-existing signal becomes eligible once it has ended and formed again
        initial = [c for c in initial if c in active]
        self._set("live_initial_signals", initial)

        target = min(equity * cfg.live_exposure / cfg.live_max_positions, cfg.live_max_position_usd) if equity > 0 else 0
        manual = {c for c, s in acct["positions"].items() if c not in held and abs(s) > 0}
        orders = 0
        self.last = {"ts": now, "equity": equity, "target_usd": target, "halted": halted,
                     "halt_reason": "paused" if self.paused() else ("daily loss limit" if loss_halt else ""),
                     "manual_coins": sorted(manual), "skipped_existing": initial if cfg.live_skip_existing_signals else []}

        # 1. exits (always allowed, even when halted)
        for coin, p in list(held.items()):
            mid = mids.get(coin)
            if not mid:
                continue
            b = board.get(coin, {"long": 0, "short": 0, "signal": 0})
            mine = b["long"] if p["size"] > 0 else b["short"]
            total = b["long"] + b["short"]
            keep = mine >= th["exit"] and total and mine / total >= cfg.consensus_exit_agreement \
                and not (b["signal"] and b["signal"] != _sign(p["size"]))
            if keep:
                continue
            await self._reduce(now, coin, p, abs(p["size"]), mid, f"consensus lost ({b['long']}L/{b['short']}S)")
            orders += 1
            held = self.positions()

        if halted:
            return

        # 2. resize positions that drifted far from target (only grow if not halted; shrink always fine)
        for coin, p in list(held.items()):
            mid = mids.get(coin)
            if not mid or target <= 0 or orders >= cfg.live_max_orders_per_poll:
                continue
            cur = abs(p["size"]) * mid
            if abs(cur - target) / target <= cfg.live_rebalance_threshold or abs(cur - target) < cfg.live_min_order_usd:
                continue
            if cur > target:
                await self._reduce(now, coin, p, (cur - target) / mid, mid, f"resize to ${target:,.0f}")
            else:
                await self._open(now, coin, _sign(p["size"]), (target - cur) / mid, mid, f"resize to ${target:,.0f}", p)
            orders += 1
        held = self.positions()

        # 3. entries: strongest agreement first
        if target < cfg.live_min_order_usd:
            self.last["note"] = (f"Each position would be ${target:,.2f}, under Hyperliquid's minimum order. "
                                 f"Add funds or lower LIVE_MAX_POSITIONS.")
            return
        cands = []
        for coin, b in board.items():
            if not b["signal"] or coin in held or coin in manual or not mids.get(coin):
                continue
            if ":" in coin and not cfg.live_allow_hip3:
                continue
            if cfg.live_skip_existing_signals and coin in initial:
                continue
            n = b["long"] if b["signal"] > 0 else b["short"]
            cands.append((n, n / (b["long"] + b["short"]), coin, b))
        cands.sort(key=lambda x: (-x[0], -x[1], x[2]))
        for n, share, coin, b in cands:
            if len(held) >= cfg.live_max_positions or orders >= cfg.live_max_orders_per_poll:
                break
            await self._open(now, coin, b["signal"], target / mids[coin], mids[coin], f"consensus {b['long']}L/{b['short']}S", None)
            orders += 1
            held = self.positions()

    # ---------------------------------------------------------------- order helpers
    async def _open(self, now, coin, side, sz, mid, reason, existing):
        ex = self.executor
        sz = ex.round_size(coin, sz)
        usd = sz * mid
        if usd < self.cfg.live_min_order_usd:
            self._log(now, coin, "open" if existing is None else "add", "buy" if side > 0 else "sell",
                      usd, sz, mid, None, "skipped", "under minimum order size")
            return
        if existing is None:
            lev = await ex.set_leverage(coin, self.cfg.live_coin_leverage)
            if isinstance(lev, dict) and lev.get("status") not in (None, "ok"):
                self._log(now, coin, "leverage", "", 0, 0, mid, None, "error", json.dumps(lev)[:300])
                return
        try:
            res = await ex.open(coin, side > 0, sz, mid)
        except Exception as e:
            self._log(now, coin, "open", "buy" if side > 0 else "sell", usd, sz, mid, None, "error", f"{type(e).__name__}: {e}")
            return
        filled = res.get("filled") or 0.0
        status = "filled" if filled >= sz * 0.999 else ("partial" if filled > 0 else "rejected")
        self._log(now, coin, "open" if existing is None else "add", "buy" if side > 0 else "sell", usd, sz, mid, res,
                  status if ex.live else "dryrun", reason)
        if filled <= 0:
            return
        if existing is None:
            self.db.x("INSERT OR REPLACE INTO live_positions(mode,coin,size,entry_px,opened_at) VALUES(?,?,?,?,?)",
                      (self.mode, coin, side * filled, res["avg_px"], now))
        else:
            old = abs(existing["size"])
            new = old + filled
            entry = (old * existing["entry_px"] + filled * res["avg_px"]) / new
            self.db.x("UPDATE live_positions SET size=?, entry_px=? WHERE mode=? AND coin=?",
                      (side * new, entry, self.mode, coin))

    async def _reduce(self, now, coin, p, sz, mid, reason):
        ex = self.executor
        closing_all = sz >= abs(p["size"]) * 0.999
        sz = abs(p["size"]) if closing_all else ex.round_size(coin, sz)
        is_buy = p["size"] < 0
        if not closing_all and sz * mid < self.cfg.live_min_order_usd:
            return
        try:
            res = await ex.reduce(coin, sz, mid, is_buy)
        except Exception as e:
            self._log(now, coin, "close" if closing_all else "reduce", "buy" if is_buy else "sell", sz * mid, sz, mid,
                      None, "error", f"{type(e).__name__}: {e}")
            return
        filled = res.get("filled") or 0.0
        status = "filled" if filled >= sz * 0.999 else ("partial" if filled > 0 else "rejected")
        pnl = filled * (res["avg_px"] - p["entry_px"]) * _sign(p["size"]) if filled and res.get("avg_px") else 0.0
        self._log(now, coin, "close" if closing_all else "reduce", "buy" if is_buy else "sell", sz * mid, sz, mid, res,
                  status if ex.live else "dryrun", reason, pnl)
        if filled <= 0:
            return
        left = abs(p["size"]) - filled
        if left <= abs(p["size"]) * 1e-6:
            self.db.x("DELETE FROM live_positions WHERE mode=? AND coin=?", (self.mode, coin))
        else:
            self.db.x("UPDATE live_positions SET size=? WHERE mode=? AND coin=?", (_sign(p["size"]) * left, self.mode, coin))

    async def close_all(self, mids: dict, now: float) -> int:
        n = 0
        for coin, p in self.positions().items():
            mid = mids.get(coin)
            if mid:
                await self._reduce(now, coin, p, abs(p["size"]), mid, "closed from dashboard")
                n += 1
        return n

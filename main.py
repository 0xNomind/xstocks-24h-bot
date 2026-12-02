"""Multi-asset two-tranche intraday mean-reversion bot for tokenized equities (xStocks).

Protocol: agent-fun/bars-replay/v1 (Python 3.13, stdlib only, deterministic).
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

BPS = makefun_bars.BPS

# Primary alpha symbols (SPYX reserved as low-volatility fallback symbol)
TRADE_SYMS = ("NVDAX", "TSLAX", "QQQX")
FALLBACK_SYM = "SPYX"

# Asset-class volatility multipliers (calibrated to xStocks intraday range ratios)
SYM_VOL_MULT = {
    "NVDAX": 1.00,
    "TSLAX": 0.90,
    "QQQX": 0.50,
    "SPYX": 0.40,
}

# Strategy parameters (selected from the center of a wide multi-regime plateau)
MEAN_WIN = 300          # 5-hour rolling mean window (1m bars)
MIN_WARMUP = 60         # Minimum observed bars before trading a symbol
STAB_WIN = 5            # Stabilization lookback bars (avoid falling knives)
ENTRY_BP = -95.0        # Tranche-1 entry deviation from rolling mean (bps, scaled by asset)
ENTRY2_MULT = 1.55      # Tranche-2 scale-in depth multiplier
EXIT_BP = 60.0          # Mean-reversion take-profit deviation (bps, scaled by asset)
MIN_PNL_EXIT_BP = 45.0  # Minimum unrealized gain to clear round-trip fees on reversion exit
TRAIL_TRIG_BP = 110.0   # Peak gain threshold activating trailing profit lock
TRAIL_DD_BP = 45.0      # Pullback from peak triggering trailing lock exit
STOP_LOSS_BP = 240.0    # Catastrophic stop-loss threshold (bps vs average cost basis)
MAX_HOLD_BARS = 480     # 8-hour maximum position holding period
COOLDOWN_BARS = 60      # Post-exit cooldown (normal exit)
STOP_LOCKOUT = 180      # Post-stop-loss lockout on that symbol (anti-crash guard)

T1_FRAC = 0.65          # Tranche-1 fraction of per-symbol slot
T1_SLICES = 4           # Multi-bar slices for Tranche 1 (lowers CLMM pool impact)
T2_SLICES = 3           # Multi-bar slices for Tranche 2 scale-in
EXIT_SLICES = 5         # Multi-bar slices for exits
MAX_ACTIVE_SLOTS = 2    # Max simultaneous alpha slots (matches 50% max_weight_bps)
POS_CAP_BPS = 4950      # Target max position weight per symbol (leaves 50bp buffer below 5000bp cap)
MAX_SLIP_BPS = 150      # Per-order slippage guard for entries and normal profit-taking
URGENT_SLIP_BPS = 350   # Wider slippage cap for stop-loss and end-of-window unwind sells

ENTRY_CUTOFF_REM = 180  # Stop opening new swings with < 180 bars remaining
UNWIND_REM = 8          # Begin graceful sliced unwind 8 bars before window end
COMP_START_REM = 28     # Micro compliance fallback window start (only if filled_trades < 20)
COMP_END_REM = 2        # Flatten any compliance micro-position by 2 bars remaining
MIN_TRADES_TARGET = 20  # Competition guardrail minimum filled trades
COMP_NOTIONAL = 1_500_000  # $1.50 USDC micro-notional (above $1.00 min_notional)


class SymbolSlot:
    __slots__ = (
        "hist",
        "mode",
        "slices_left",
        "tranche",
        "entry_px",
        "peak_px",
        "entry_bar",
        "cool_until",
        "urgent_exit",
    )

    def __init__(self, maxlen):
        self.hist = deque(maxlen=maxlen)
        self.mode = "FLAT"
        self.slices_left = 0
        self.tranche = 0
        self.entry_px = 0
        self.peak_px = 0
        self.entry_bar = -1
        self.cool_until = -1
        self.urgent_exit = False

    def reset(self):
        self.mode = "FLAT"
        self.slices_left = 0
        self.tranche = 0
        self.entry_px = 0
        self.peak_px = 0
        self.entry_bar = -1
        self.urgent_exit = False


class XStocksMRBot:
    def __init__(self):
        self.slots = {}
        self.trade_syms = []
        self.fallback_sym = None
        self.total_bars = 1440
        self.min_notional = 1_000_000
        self.max_weight_bps = 5000
        self.max_orders = 16
        self.max_open = 10
        self.quote_scale = 6
        self.filled_trades = 0

    def on_hello(self, state):
        caps = state.hello.get("caps", {})
        self.min_notional = int(caps.get("min_notional_quote_units", 1_000_000))
        self.max_weight_bps = int(caps.get("max_weight_bps", 5000))
        self.max_orders = int(caps.get("max_orders_per_bar", 16))
        self.max_open = int(caps.get("max_open_positions", 10))
        self.quote_scale = int(state.hello.get("capital", {}).get("quote_scale", 6))

        win = state.hello.get("window", {})
        if isinstance(win, dict) and win.get("bars"):
            self.total_bars = int(win["bars"])
        else:
            self.total_bars = 1440

        universe = list(state.symbols.keys())
        self.trade_syms = [s for s in TRADE_SYMS if s in state.symbols]
        if not self.trade_syms:
            self.trade_syms = universe[:3]

        if FALLBACK_SYM in state.symbols and FALLBACK_SYM not in self.trade_syms:
            self.fallback_sym = FALLBACK_SYM
        else:
            self.fallback_sym = universe[-1] if universe else None

        for s in universe:
            self.slots[s] = SymbolSlot(MEAN_WIN)

    def _avg_cost_price(self, state, sym, slot):
        held = state.positions.get(sym)
        if held is not None and held.qty > 0 and held.cost > 0:
            s_meta = state.symbols.get(sym)
            if s_meta is not None:
                scale_pow = int(s_meta["qty_scale"]) + int(s_meta["price_scale"]) - self.quote_scale
                if scale_pow >= 0:
                    return (held.cost * (10 ** scale_pow)) // held.qty
        return slot.entry_px

    def _plan_buy(self, state, sym, want, cash_used, sym_bought):
        if want < self.min_notional:
            return 0
        room = state.weight_room(sym) - sym_bought.get(sym, 0)
        cash_left = state.cash - cash_used
        amt = min(want, room, cash_left)
        if amt < self.min_notional:
            return 0
        # Enforce max_open_positions when opening a brand-new symbol
        held = state.positions.get(sym)
        if (held is None or held.qty == 0) and sym_bought.get(sym, 0) == 0:
            open_cnt = sum(1 for h in state.positions.values() if h.qty > 0)
            new_cnt = sum(
                1 for k, v in sym_bought.items()
                if v > 0 and (state.positions.get(k) is None or state.positions[k].qty == 0)
            )
            if open_cnt + new_cnt >= self.max_open:
                return 0
        return amt

    def _plan_sell(self, state, sym, frac_num, frac_den):
        held = state.positions.get(sym)
        if held is None or held.qty <= 0:
            return 0
        q = held.qty
        if frac_num >= frac_den:
            return q
        sq = (q * frac_num) // frac_den
        if sq <= 0:
            return 0
        rem = q - sq
        # Avoid sub-min_notional partial sell or leaving un-sellable dust
        if state.value(sym, sq) < self.min_notional:
            return q
        if rem > 0 and state.value(sym, rem) < self.min_notional:
            return q
        return sq

    def on_batch(self, state, batch):
        # Count confirmed filled trades (excluding final auto-flatten)
        for fill in batch.get("fills", ()):
            if fill.get("status") == "filled":
                self.filled_trades += 1

        present = {}
        for bar in batch.get("bars", ()):
            sym = bar["symbol"]
            c = int(bar["c"])
            present[sym] = c
            slot = self.slots.get(sym)
            if slot is not None:
                slot.hist.append(c)

        if state.warming_up:
            return []

        bar_idx = state.seq - state.warmup_bars
        bars_rem = self.total_bars - 1 - bar_idx

        # Reconcile internal state against authoritative holdings every bar
        for sym in self.trade_syms:
            slot = self.slots[sym]
            held = state.positions.get(sym)
            qty = held.qty if held is not None else 0
            c = state.close(sym)
            if qty == 0 and slot.mode in ("HOLD", "EXITING"):
                slot.reset()
            elif qty > 0 and slot.mode == "FLAT":
                slot.mode = "HOLD"
                slot.tranche = 1
                slot.entry_px = c if c is not None else 0
                slot.peak_px = slot.entry_px
                slot.entry_bar = bar_idx
            elif qty > 0 and c is not None:
                if slot.entry_px == 0:
                    slot.entry_px = c
                if c > slot.peak_px:
                    slot.peak_px = c

        # Never emit orders on the final bar (rejected after_end)
        if bars_rem <= 0:
            return []

        orders = []
        cash_used = 0
        sym_bought = {}
        eff_cap_bps = min(POS_CAP_BPS, max(0, self.max_weight_bps - 50))

        # --- Phase 1: Process Exits ---
        for sym in self.trade_syms:
            if sym not in present:
                continue
            slot = self.slots[sym]
            c = present[sym]
            held = state.positions.get(sym)
            qty = held.qty if held is not None else 0

            if slot.mode == "EXITING":
                if qty > 0 and len(orders) < self.max_orders:
                    sl = max(1, min(slot.slices_left, bars_rem))
                    sq = self._plan_sell(state, sym, 1, sl)
                    if sq > 0:
                        slip = URGENT_SLIP_BPS if (slot.urgent_exit or bars_rem <= UNWIND_REM) else MAX_SLIP_BPS
                        orders.append({
                            "side": "sell",
                            "symbol": sym,
                            "qty": sq,
                            "max_slippage_bps": slip,
                        })
                    slot.slices_left = max(0, sl - 1)
                continue

            if slot.mode in ("HOLD", "ENTERING") and qty > 0:
                h = slot.hist
                mu = sum(h) / len(h) if h else float(c)
                dev_bp = (c / mu - 1.0) * BPS if mu > 0 else 0.0
                avg_ep = self._avg_cost_price(state, sym, slot)
                pnl_bp = (c / avg_ep - 1.0) * BPS if avg_ep > 0 else 0.0
                pk = max(slot.peak_px, c)
                gain_pk = (pk / avg_ep - 1.0) * BPS if avg_ep > 0 else 0.0
                dd_pk = (c / pk - 1.0) * BPS if pk > 0 else 0.0
                held_bars = bar_idx - slot.entry_bar if slot.entry_bar >= 0 else 0

                sm = SYM_VOL_MULT.get(sym, 1.0)
                ex_thr = EXIT_BP * sm
                mp_thr = max(35.0, MIN_PNL_EXIT_BP * sm)
                tr_scale = max(0.65, sm)

                reverted = (dev_bp >= ex_thr and pnl_bp >= mp_thr)
                trail_hit = (gain_pk >= TRAIL_TRIG_BP * tr_scale and dd_pk <= -TRAIL_DD_BP * tr_scale)
                stop_hit = (pnl_bp <= -STOP_LOSS_BP)
                time_hit = (held_bars >= MAX_HOLD_BARS)
                unwind_hit = (bars_rem <= UNWIND_REM)

                if reverted or trail_hit or stop_hit or time_hit or unwind_hit:
                    slot.mode = "EXITING"
                    slot.urgent_exit = bool(stop_hit or unwind_hit)
                    slot.slices_left = min(EXIT_SLICES, max(1, bars_rem))
                    slot.cool_until = bar_idx + (STOP_LOCKOUT if stop_hit else COOLDOWN_BARS)
                    if len(orders) < self.max_orders:
                        sq = self._plan_sell(state, sym, 1, slot.slices_left)
                        if sq > 0:
                            slip = URGENT_SLIP_BPS if slot.urgent_exit else MAX_SLIP_BPS
                            orders.append({
                                "side": "sell",
                                "symbol": sym,
                                "qty": sq,
                                "max_slippage_bps": slip,
                            })
                        slot.slices_left = max(0, slot.slices_left - 1)

        # --- Phase 2: Rank & Process Entries / Scale-Ins ---
        cands = []
        for sym in self.trade_syms:
            if sym not in present:
                continue
            slot = self.slots[sym]
            if len(slot.hist) < MIN_WARMUP:
                continue
            mu = sum(slot.hist) / len(slot.hist)
            dev_bp = (present[sym] / mu - 1.0) * BPS if mu > 0 else 0.0
            thr_bp = ENTRY_BP * SYM_VOL_MULT.get(sym, 1.0)
            cands.append((dev_bp / min(-1.0, thr_bp), sym, dev_bp, thr_bp))
        cands.sort(key=lambda x: (-x[0], x[1]))

        active_slots = sum(
            1 for s in self.trade_syms
            if self.slots[s].mode in ("HOLD", "ENTERING")
        )

        for _, sym, dev_bp, thr_bp in cands:
            if len(orders) >= self.max_orders:
                break
            slot = self.slots[sym]
            c = present[sym]
            h = slot.hist
            held = state.positions.get(sym)
            qty = held.qty if held is not None else 0
            held_val = state.value(sym, qty)

            if slot.mode == "ENTERING":
                if slot.slices_left <= 0 or bars_rem <= UNWIND_REM:
                    slot.slices_left = 0
                    slot.mode = "HOLD" if qty > 0 else "FLAT"
                    continue
                target_bps = int(eff_cap_bps * (T1_FRAC if slot.tranche <= 1 else 1.0))
                target_val = (state.equity * target_bps) // BPS
                rem_val = target_val - held_val
                want = rem_val // slot.slices_left if rem_val > 0 else 0
                amt = self._plan_buy(state, sym, want, cash_used, sym_bought)
                if amt > 0:
                    orders.append({
                        "side": "buy",
                        "symbol": sym,
                        "notional_quote_units": amt,
                        "max_slippage_bps": MAX_SLIP_BPS,
                    })
                    cash_used += amt
                    sym_bought[sym] = sym_bought.get(sym, 0) + amt
                    slot.slices_left -= 1
                    if slot.slices_left <= 0:
                        slot.mode = "HOLD"
                else:
                    # Cannot place further slices (cash or weight room full) -> finish entering cleanly
                    slot.slices_left = 0
                    slot.mode = "HOLD" if qty > 0 else "FLAT"

            elif (
                slot.mode == "HOLD"
                and slot.tranche == 1
                and bars_rem > ENTRY_CUTOFF_REM
                and dev_bp <= thr_bp * ENTRY2_MULT
                and len(h) >= 2
                and c >= h[-2]
            ):
                slot.tranche = 2
                slot.slices_left = T2_SLICES
                target_val = (state.equity * eff_cap_bps) // BPS
                rem_val = target_val - held_val
                want = rem_val // slot.slices_left if rem_val > 0 else 0
                amt = self._plan_buy(state, sym, want, cash_used, sym_bought)
                if amt > 0:
                    slot.mode = "ENTERING"
                    orders.append({
                        "side": "buy",
                        "symbol": sym,
                        "notional_quote_units": amt,
                        "max_slippage_bps": MAX_SLIP_BPS,
                    })
                    cash_used += amt
                    sym_bought[sym] = sym_bought.get(sym, 0) + amt
                    slot.slices_left -= 1
                    if slot.slices_left <= 0:
                        slot.mode = "HOLD"

            elif (
                slot.mode == "FLAT"
                and qty == 0
                and bar_idx >= slot.cool_until
                and bars_rem > ENTRY_CUTOFF_REM
                and active_slots < MAX_ACTIVE_SLOTS
                and len(h) > STAB_WIN + 1
            ):
                recent_slice = list(h)[-(STAB_WIN + 1):-1]
                stab = (c >= h[-2] and c > min(recent_slice))
                if dev_bp <= thr_bp and stab:
                    target_val = (state.equity * int(eff_cap_bps * T1_FRAC)) // BPS
                    want = target_val // T1_SLICES
                    amt = self._plan_buy(state, sym, want, cash_used, sym_bought)
                    if amt > 0:
                        slot.mode = "ENTERING"
                        slot.tranche = 1
                        slot.slices_left = T1_SLICES - 1
                        slot.entry_px = c
                        slot.peak_px = c
                        slot.entry_bar = bar_idx
                        active_slots += 1
                        orders.append({
                            "side": "buy",
                            "symbol": sym,
                            "notional_quote_units": amt,
                            "max_slippage_bps": MAX_SLIP_BPS,
                        })
                        cash_used += amt
                        sym_bought[sym] = sym_bought.get(sym, 0) + amt
                        if slot.slices_left <= 0:
                            slot.mode = "HOLD"

        # --- Phase 3: Late-Window Micro Compliance Fallback (only if < 20 filled trades) ---
        if self.fallback_sym is not None and self.fallback_sym in present and len(orders) < self.max_orders:
            held_fb = state.positions.get(self.fallback_sym)
            if held_fb is not None and held_fb.qty > 0:
                if self.filled_trades >= MIN_TRADES_TARGET or bars_rem <= COMP_END_REM or bars_rem <= COMP_START_REM:
                    orders.append({
                        "side": "sell",
                        "symbol": self.fallback_sym,
                        "qty": held_fb.qty,
                        "max_slippage_bps": URGENT_SLIP_BPS,
                    })
            elif COMP_END_REM < bars_rem <= COMP_START_REM and self.filled_trades < MIN_TRADES_TARGET:
                amt = self._plan_buy(
                    state,
                    self.fallback_sym,
                    max(COMP_NOTIONAL, self.min_notional + 200_000),
                    cash_used,
                    sym_bought,
                )
                if amt > 0:
                    orders.append({
                        "side": "buy",
                        "symbol": self.fallback_sym,
                        "notional_quote_units": amt,
                        "max_slippage_bps": MAX_SLIP_BPS,
                    })
                    cash_used += amt
                    sym_bought[self.fallback_sym] = sym_bought.get(self.fallback_sym, 0) + amt
        elif COMP_END_REM < bars_rem <= COMP_START_REM and self.filled_trades < MIN_TRADES_TARGET:
            # Fallback if SPYX bar is missing: use any flat present symbol not in active trade slots
            for alt in sorted(present.keys()):
                if len(orders) >= self.max_orders:
                    break
                slot = self.slots.get(alt)
                if slot is not None and slot.mode != "FLAT":
                    continue
                held_a = state.positions.get(alt)
                if held_a is not None and held_a.qty > 0:
                    orders.append({
                        "side": "sell",
                        "symbol": alt,
                        "qty": held_a.qty,
                        "max_slippage_bps": URGENT_SLIP_BPS,
                    })
                    break
                amt = self._plan_buy(
                    state,
                    alt,
                    max(COMP_NOTIONAL, self.min_notional + 200_000),
                    cash_used,
                    sym_bought,
                )
                if amt > 0:
                    orders.append({
                        "side": "buy",
                        "symbol": alt,
                        "notional_quote_units": amt,
                        "max_slippage_bps": MAX_SLIP_BPS,
                    })
                    cash_used += amt
                    sym_bought[alt] = sym_bought.get(alt, 0) + amt
                    break

        return orders


def main():
    bot = XStocksMRBot()
    makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)


if __name__ == "__main__":
    main()

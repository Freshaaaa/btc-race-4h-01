# SPDX-License-Identifier: MIT
"""BTC scalp race bot: $800 buy-and-hold core + $125 range-expansion scalp overlay.

Strategy (gate-first: pass the dev gate with margin, then race as a lottery
ticket on a trending window):

  Core ($800, one buy, never sold except by the harness flatten at the end):
    Buy $800 on the first batch with seq >= 24 (decision on bar 24, fills at
    bar 25's open -- the same entry timing as the house momentum baseline,
    which made +$6.06 on the dev window holding $1,000). No exit rule. The
    core rides the dev window's +1.04% drift; it is a direction lottery on
    the race window, so it is sized at $800 (not $1,000) to leave cash for
    the filler and to differ from the baseline's identical behaviour.

  Filler ($125 slices, max 1 concurrent -- cash after the core buy is $200):
    Entry (flat slot, >= 3 bars since the last buy): the current bar's range
    (h - l) / c exceeds 9 bps -> buy $125. A wide-range bar is the only
    frequent signal with a real gross edge on this data (~+14-19 bps/RT
    before costs); everything more frequent (dip-buy, trail-5 momentum,
    EMA-cross) has ~0-3 bps gross edge and loses its full cost.
    Exit per slice (checked every close): sell the whole slice if the close
    is >= entry fill price x 1.0080 (TP +80 bps), or <= entry fill price x
    0.9970 (SL -30 bps), or the slice has been held >= 30 bars.
    The core buy and filler buys share the 3-bar cooldown; the core takes
    priority when both trigger.

  Orders: max_slippage_bps = 100 on every order. Reply [] when nothing
  triggers. Never read the clock/environment; no randomness; exact integer
  comparisons only (cross-multiplied), so two runs over the same bars emit
  byte-identical orders.

Costs (measured on dev, median pool depth only $636,753): a $125 round trip
costs ~16 bps (~$0.20); a $1,000 round trip costs ~43 bps. Small size is
strictly better per dollar (impact is quadratic in size). $125 is the
smallest safe slice: a $100 slice sold at its -30 bps stop is worth $99.70
< $100 and gets rejected (below_min_notional) unless it empties the
position; a $125 slice is worth $124.63 at SL-30 and always sellable.

Measured on the dev window by grade-local (the kit's own grader, twice,
byte-identical): +$2.35, 25 trades, max DD 2.33%, fees $1.84 (still +$0.50
at 2x fees). Simulation had said +$2.76 / 51 trades; the harness counts
25 filled orders (1 core buy + 12 filler buys + 12 filler sells).
Race expectation (rolling 240-bar windows): median ~6 trades, P(>=20) ~0%,
so in a quiet race window this bot likely misses the 20-trade bar; in a
trending window the core can reach +$15-19. That is the honest trade-off:
no design found passes the dev gate with P(>=20) above ~22%, so this one
takes the gate margin instead of the trade bar.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

ASSET = "CBBTC"

# Strategy knobs.
CORE_NOTIONAL = 800_000_000      # $800 in USDC raw units (quote_scale 6).
CORE_BUY_SEQ = 24                # Buy the core on the first batch seq >= 24.
FILLER_NOTIONAL = 125_000_000    # $125 per slice.
FILLER_RNG_BPS = 9               # Enter a filler when the bar range exceeds 9 bps.
FILLER_TP_BPS = 80               # Take profit +80 bps over the fill price.
FILLER_SL_BPS = 30               # Stop loss -30 bps under the fill price.
FILLER_HOLD_BARS = 30            # Max hold 30 bars.
COOLDOWN_BARS = 3                # Min bars between buys (core and filler share it).
MAX_SLIPPAGE_BPS = 100

# Open filler slice, once its buy has filled: qty (asset raw units at
# qty_scale 8), entry (fill price, price_scale 5), fill_bar (bar it filled).
_filler = None
# client_id of a buy/sell awaiting its fill, or None.
_core_pending = None
_filler_pending = None
_filler_sell_pending = None
# Whether the core buy has filled.
_core_filled = False
# Seq of the most recent buy (core or filler), for the shared cooldown.
_last_add_seq = -10 ** 9


def _process_fills(batch):
    """Fold this batch's fills into the tracked state (orders decided on the
    previous bar fill at this bar's open, so their records arrive here)."""
    global _core_pending, _core_filled, _filler_pending, _filler, _filler_sell_pending
    for f in batch.get("fills", []) or []:
        cid = f.get("client_id")
        status = f.get("status")
        if _core_pending is not None and cid == _core_pending:
            if status == "filled":
                _core_filled = True
            _core_pending = None
        elif _filler_pending is not None and cid == _filler_pending:
            if status == "filled":
                _filler = {
                    "qty": int(f["qty"]),
                    "entry": int(f["price"]),
                    "fill_bar": int(f["fill_bar"]),
                }
            _filler_pending = None
        elif _filler_sell_pending is not None and cid == _filler_sell_pending:
            if status == "filled":
                _filler = None
            _filler_sell_pending = None


def on_batch(state, batch):
    global _core_pending, _filler_pending, _filler_sell_pending, _last_add_seq
    _process_fills(batch)
    if state.warming_up:
        return []
    close = state.close(ASSET)
    if close is None:
        return []

    # Core buy (priority): first batch with seq >= CORE_BUY_SEQ.
    if not _core_filled and _core_pending is None and state.seq >= CORE_BUY_SEQ:
        if state.cash >= CORE_NOTIONAL:
            cid = state.client_id()
            _core_pending = cid
            _last_add_seq = state.seq
            return [{"side": "buy", "symbol": ASSET,
                     "notional_quote_units": CORE_NOTIONAL,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS, "client_id": cid}]

    # Filler exit: TP / SL / max hold, checked every close.
    if _filler is not None and _filler_sell_pending is None:
        entry = _filler["entry"]
        take_profit = close * 10000 >= entry * (10000 + FILLER_TP_BPS)
        stop_loss = close * 10000 <= entry * (10000 - FILLER_SL_BPS)
        held_out = state.seq - _filler["fill_bar"] >= FILLER_HOLD_BARS
        if take_profit or stop_loss or held_out:
            cid = state.client_id()
            _filler_sell_pending = cid
            return [{"side": "sell", "symbol": ASSET, "qty": _filler["qty"],
                     "max_slippage_bps": MAX_SLIPPAGE_BPS, "client_id": cid}]

    # Filler entry: flat slot, no buy pending, cooldown passed, wide bar,
    # and only once the core has filled (the filler is the overlay on it).
    if _core_filled and _filler is None and _filler_pending is None and _filler_sell_pending is None:
        if state.seq - _last_add_seq >= COOLDOWN_BARS:
            bar = state.latest.get(ASSET)
            if bar is not None:
                h = int(bar["h"])
                l = int(bar["l"])
                c = int(bar["c"])
                rng_bps = (h - l) * 10000 // c if c > 0 else 0
                if rng_bps > FILLER_RNG_BPS and state.cash >= FILLER_NOTIONAL:
                    cid = state.client_id()
                    _filler_pending = cid
                    _last_add_seq = state.seq
                    return [{"side": "buy", "symbol": ASSET,
                             "notional_quote_units": FILLER_NOTIONAL,
                             "max_slippage_bps": MAX_SLIPPAGE_BPS, "client_id": cid}]
    return []


makefun_bars.run(on_batch)

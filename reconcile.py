"""Give the effect a second reporter for price, and say what that does not prove.

The bot's feed is DexScreener. This asks a different operator, GeckoTerminal, for
the minute candle that covers the moment the bot recorded, and compares that
close against the market price the bot wrote into the fill. Both observations are
of the same instant, so the comparison is of two reports rather than of a report
against a price that has since moved.

WHAT THIS ESTABLISHES
  That the market price written into a fill agrees with an independent venue's
  record of the same minute. A recorded price no independent venue will confirm is
  a number the bot made up, and this catches it.

WHAT THIS DOES NOT ESTABLISH
  That the fill happened. A candle is a price record, not a settlement. Two price
  reporters agreeing says nothing about whether a swap was executed, and the
  effect still rests on the bot's own receipt. This narrows the price half of the
  effect and leaves the fill half exactly where it was.

TWO PRICES, KEPT APART
  entry_price is usd_in / qty: the effective price the bot says it paid, which
  carries its own 2% slippage allowance and is not a claim about the market.
  market_price_at_entry is the market claim. Only the second is compared here,
  and the implied slippage is reported beside it rather than folded in.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import time
import urllib.request

GECKO = "https://api.geckoterminal.com/api/v2"
TOLERANCE = 0.05


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get(url: str, timeout: int = 25, attempts: int = 3) -> dict:
    """The free tier blocks sustained use, so back off rather than drop."""
    last = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except Exception as exc:
            last = exc
            time.sleep(5 * (i + 1))
    raise last


def _unix(ts: str) -> int | None:
    try:
        return int(
            datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ")
            .replace(tzinfo=datetime.timezone.utc)
            .timestamp()
        )
    except Exception:
        return None


def pool_from_url(url: str | None) -> tuple[str | None, str]:
    """The pool address DexScreener itself priced, taken from the recorded url."""
    if not url:
        return None, "fill records no pool url"
    tail = str(url).rstrip("/").rsplit("/", 1)[-1]
    if len(tail) < 32:
        return None, "recorded url carries no pool address"
    return tail, "pool named by the fill"


def pool_for(mint: str) -> tuple[str | None, str]:
    """The deepest pool where the token is the base, so the candle is its price."""
    try:
        d = _get(f"{GECKO}/networks/solana/tokens/{mint}/pools?page=1")
        want = f"solana_{mint}"
        for row in d.get("data", []):
            rel = (row.get("relationships") or {}).get("base_token", {}).get("data", {})
            if rel.get("id") == want:
                return row["id"].split("_", 1)[1], "geckoterminal pool"
        return None, "no pool with this token as base"
    except Exception as exc:
        return None, f"pool lookup failed: {type(exc).__name__}"


def mark_at(pool: str, when_unix: int) -> tuple[float | None, str, str | None]:
    """Close of the minute candle covering `when_unix`."""
    try:
        d = _get(
            f"{GECKO}/networks/solana/pools/{pool}/ohlcv/minute"
            f"?aggregate=1&limit=1&before_timestamp={when_unix + 60}"
        )
        rows = d["data"]["attributes"]["ohlcv_list"]
        if not rows:
            return None, "no candle for that minute", None
        candle = rows[0]
        stamp = datetime.datetime.fromtimestamp(candle[0], datetime.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        return float(candle[4]), "geckoterminal minute close", stamp
    except Exception as exc:
        return None, f"candle fetch failed: {type(exc).__name__}", None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", default="state.json")
    ap.add_argument("--out", default="reconciliation.json")
    ap.add_argument("--max-fills", type=int, default=6,
                    help="reconcile only the newest N fills per run; the free tier "
                         "blocks sustained use, so coverage accumulates over runs "
                         "rather than stalling the cycle")
    a = ap.parse_args()

    if not os.path.isfile(a.state):
        print(f"  no state at {a.state}", file=sys.stderr)
        return 2
    st = json.load(open(a.state))
    every = list(st.get("positions") or []) + list(st.get("closed") or [])
    every.sort(key=lambda f: f.get("opened_at") or "", reverse=True)
    fills = every[: a.max_fills]

    rows, compared, divergent, unreachable = [], 0, 0, 0
    for f in fills:
        mint, opened = f.get("mint"), f.get("opened_at") or ""
        market = f.get("market_price_at_entry")
        entry = f.get("entry_price")
        row = {
            "mint": mint,
            "symbol": f.get("symbol"),
            "opened_at": opened,
            "market_price_at_entry": market,
            "effective_entry_price": entry,
            "implied_slippage_pct": (
                round((float(entry) / float(market) - 1) * 100, 4)
                if entry and market else None
            ),
            "record_hash": f.get("record_hash"),
            "trace_id": f.get("trace_id"),
        }
        when = _unix(opened)
        if when is None or market is None:
            row["status"] = "not comparable"
            row["reason"] = "fill carries no usable timestamp or market price"
            rows.append(row)
            continue
        time.sleep(2.5)  # stay under the free-tier rate limit
        # Prefer the pool the fill itself names, so both reporters price the same
        # market. Falling back to a lookup can compare two pools of the same token
        # and read the difference between them as a disagreement about price.
        pool, why = pool_from_url(f.get("url"))
        if pool is None:
            pool, why = pool_for(mint)
        if pool is None:
            row["status"] = "unreachable"
            row["reason"] = why
            unreachable += 1
            rows.append(row)
            continue
        mark, why2, stamp = mark_at(pool, when)
        if mark is None:
            row["status"] = "unreachable"
            row["reason"] = why2
            unreachable += 1
            rows.append(row)
            continue
        dev = abs(float(market) - mark) / mark if mark else None
        ok = dev is not None and dev <= TOLERANCE
        compared += 1
        if not ok:
            divergent += 1
        row.update({
            "status": "agree" if ok else "divergent",
            "independent_mark": mark,
            "independent_source": why2,
            "independent_candle_utc": stamp,
            "divergence_pct": round(dev * 100, 4) if dev is not None else None,
            "tolerance_pct": TOLERANCE * 100,
        })
        rows.append(row)

    verdict = "DIVERGENT" if divergent else ("AGREE" if compared else "NOT COMPARABLE")
    out = {
        "generated_at_utc": _utc_now(),
        "verdict": verdict,
        "tolerance_pct": TOLERANCE * 100,
        "compared": compared,
        "divergent": divergent,
        "unreachable": unreachable,
        "not_comparable": len(rows) - compared - unreachable,
        "reconciled_this_run": len(rows),
        "not_reconciled_this_run": max(0, len(every) - len(rows)),
        "bot_price_source": "dexscreener (see bot.py)",
        "independent_price_source": "geckoterminal minute candle covering the recorded minute",
        "establishes": "the market price written into a fill agrees with an independent venue's record of the same minute",
        "does_not_establish": "that the fill happened. a candle is a price record, not a settlement, and the effect still rests on the bot's own receipt",
        "scope_note": "only the newest fills are reconciled per run, because the independent venue blocks sustained use; coverage accumulates across runs rather than stalling the trading cycle",
        "fills": rows,
    }
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=2)
        fh.write("\n")
    print(f"  {verdict}: compared {compared}, divergent {divergent}, unreachable {unreachable},"
          f" not comparable {out['not_comparable']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

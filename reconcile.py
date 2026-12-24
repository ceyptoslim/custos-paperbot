"""Give the effect a second reporter for price, and say what that does not prove.

The bot's feed is DexScreener. This asks a different operator, GeckoTerminal, for
the minute candle covering the moment the bot recorded, on the pool the fill itself
names, so both reports are of the same market at the same instant.

WHAT THIS ESTABLISHES
  That the market price written into a fill agrees with an independent venue's
  record of that same minute.

WHAT THIS DOES NOT ESTABLISH
  That the fill happened. A candle is a price record, not a settlement. The effect
  still rests on the bot's own receipt.

COVERAGE ACCUMULATES
  The independent venue is a free endpoint that blocks sustained use, and an
  earlier version asked it for every fill on every run, which is why the published
  artifact read 6/6 unreachable: the runner was refused, not disagreed with. So
  results are merged across runs. A fill that already has a verdict keeps it, and
  each run only fetches for fills with no verdict yet, a couple at a time. The
  artifact therefore accumulates coverage instead of restarting every hour, and an
  unreachable venue is retried on a later run rather than being frozen as a result.

  Every failure carries its HTTP status, so a refusal to serve can be told apart
  from a token the venue does not index.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request

GECKO = "https://api.geckoterminal.com/api/v2"
TOLERANCE = 0.05
# Bump when the resolution logic changes. Cached verdicts from an older logic are
# invalid and must not be reused.
RECONCILE_VERSION = 2
TERMINAL = ("agree", "divergent", "not comparable", "not indexed")


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get(url: str, timeout: int = 25, attempts: int = 4) -> dict:
    """Back off rather than drop. The venue is free and blocks sustained use."""
    last = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as exc:
            last = f"HTTP {exc.code}"
            time.sleep(10 * (i + 1))
        except Exception as exc:
            last = f"{type(exc).__name__}"
            time.sleep(5 * (i + 1))
    raise RuntimeError(str(last))


def _unix(ts: str) -> int | None:
    try:
        return int(
            datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ")
            .replace(tzinfo=datetime.timezone.utc)
            .timestamp()
        )
    except Exception:
        return None


def pool_from_url(mint: str, url: str | None) -> tuple[str | None, str, dict]:
    """The pool the fill names, resolved to the venue's own casing.

    DexScreener lowercases the address in its url. Solana addresses are base58 and
    case-sensitive, so passing that lowercase string to GeckoTerminal returned 404
    for every fill and the reconciliation reported a coverage limit that was really
    a string mismatch. Amit Thakur read it as an address problem rather than a
    coverage limit and he was right.

    So the token's pool list is fetched and the url segment is matched
    case-insensitively, then the venue's own casing is used for the candle call.
    That keeps the same-market requirement: the pool still has to be the one the
    fill named, and a url segment matching no listed pool is reported as such.
    """
    if not url:
        return None, "fill records no pool url", {}
    tail = str(url).rstrip("/").rsplit("/", 1)[-1]
    if len(tail) < 32:
        return None, "recorded url carries no pool address", {}
    try:
        d = _get(f"{GECKO}/networks/solana/tokens/{mint}/pools?page=1")
        for row in d.get("data", []):
            pid = row["id"].split("_", 1)[1]
            if pid.lower() == tail.lower():
                rel = (row.get("relationships") or {}).get("base_token", {}).get("data", {})
                attrs = row.get("attributes") or {}
                return pid, "pool named by the fill, venue casing", {
                    "url_segment": tail,
                    "pool_address": pid,
                    "pool_case_differs": pid != tail,
                    "pool_is_base_token": rel.get("id") == f"solana_{mint}",
                    "pool_reserve_usd": attrs.get("reserve_in_usd"),
                }
        return None, f"url segment {tail[:8]}.. matches none of the token's listed pools", {"url_segment": tail}
    except Exception as exc:
        return None, f"pool list unavailable: {exc}", {"url_segment": tail}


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
        c = rows[0]
        stamp = datetime.datetime.fromtimestamp(c[0], datetime.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        return float(c[4]), "geckoterminal minute close", stamp
    except Exception as exc:
        return None, f"candle fetch failed: {exc}", None


def key_of(f: dict) -> str:
    return f"{f.get('trace_id') or ''}|{f.get('mint')}|{f.get('opened_at')}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", default="state.json")
    ap.add_argument("--out", default="reconciliation.json")
    ap.add_argument("--max-fetches", type=int, default=8,
                    help="fills to fetch this run; the rest keep their prior verdict "
                         "or wait for a later run, so coverage accumulates")
    a = ap.parse_args()

    if not os.path.isfile(a.state):
        print(f"  no state at {a.state}", file=sys.stderr)
        return 2
    st = json.load(open(a.state))
    fills = list(st.get("positions") or []) + list(st.get("closed") or [])

    prior: dict[str, dict] = {}
    if os.path.isfile(a.out):
        try:
            old = json.load(open(a.out))
            # Verdicts produced by an older resolution logic are not evidence about
            # the current one. The casing bug marked 41 fills "not indexed" as a
            # terminal finding, and keeping those meant the fix could never be
            # observed: every later run found a terminal row and moved on. A version
            # bump discards them, so a fix takes effect on the next run.
            if old.get("reconcile_version") == RECONCILE_VERSION:
                for row in old.get("fills", []):
                    if row.get("status") in TERMINAL:
                        prior[key_of(row)] = row
            else:
                print(f"  prior verdicts from logic v{old.get('reconcile_version')} discarded")
        except Exception:
            prior = {}

    rows, fetched = [], 0
    # Oldest first, on purpose. The queue used to run newest first, which walked
    # straight into the fills least likely to be priceable: brand-new tokens trade
    # on pools the independent venue has not indexed, so every run spent its fetch
    # budget on 404s while the older fills, which do have indexed pools, sat behind
    # them. Coverage was zero not because the mechanism failed but because it was
    # reading the list from the wrong end. Oldest first reaches evidence.
    for f in sorted(fills, key=lambda x: x.get("opened_at") or ""):
        k = key_of(f)
        if k in prior:
            rows.append(prior[k])
            continue
        base = {
            "mint": f.get("mint"),
            "symbol": f.get("symbol"),
            "opened_at": f.get("opened_at"),
            "market_price_at_entry": f.get("market_price_at_entry"),
            "effective_entry_price": f.get("entry_price"),
            "implied_slippage_pct": (
                round((float(f["entry_price"]) / float(f["market_price_at_entry"]) - 1) * 100, 4)
                if f.get("entry_price") and f.get("market_price_at_entry") else None
            ),
            "record_hash": f.get("record_hash"),
            "trace_id": f.get("trace_id"),
        }
        when = _unix(f.get("opened_at") or "")
        if when is None or f.get("market_price_at_entry") is None:
            base["status"] = "not comparable"
            base["reason"] = "fill carries no usable timestamp or market price"
            rows.append(base)
            continue
        if fetched >= a.max_fetches:
            base["status"] = "deferred"
            base["reason"] = "not fetched this run; the venue blocks sustained use, so coverage accumulates"
            rows.append(base)
            continue
        fetched += 1
        pool, why, pool_meta = pool_from_url(f.get("mint"), f.get("url"))
        if pool is None:
            base["status"] = "not comparable"
            base["reason"] = why
            rows.append(base)
            continue
        mark, why2, stamp = mark_at(pool, when)
        if mark is None:
            # A 404 is permanent: the venue does not index this pool, and retrying
            # it every run would hold the queue forever, which is exactly what
            # happened. It is recorded as a terminal finding so the next run moves
            # on to the fills behind it. Anything else is transient and retried.
            base.update(pool_meta)
            if "HTTP 404" in why2:
                base["status"] = "not indexed"
                base["reason"] = "the venue does not index this pool: " + why2
            else:
                base["status"] = "unreachable"
                base["reason"] = why2
            rows.append(base)
            continue
        dev = abs(float(f["market_price_at_entry"]) - mark) / mark if mark else None
        ok = dev is not None and dev <= TOLERANCE
        base.update(pool_meta)
        base.update({
            "status": "agree" if ok else "divergent",
            "independent_mark": mark,
            "independent_source": why2,
            "independent_candle_utc": stamp,
            "divergence_pct": round(dev * 100, 4) if dev is not None else None,
            "tolerance_pct": TOLERANCE * 100,
        })
        rows.append(base)

    compared = [r for r in rows if r["status"] in ("agree", "divergent")]
    divergent = [r for r in compared if r["status"] == "divergent"]
    verdict = "DIVERGENT" if divergent else ("AGREE" if compared else "NOT COMPARABLE")

    out = {
        "generated_at_utc": _utc_now(),
        "verdict": verdict,
        "reconcile_version": RECONCILE_VERSION,
        "tolerance_pct": TOLERANCE * 100,
        "compared": len(compared),
        "divergent": len(divergent),
        "agree": len(compared) - len(divergent),
        "unreachable": sum(1 for r in rows if r["status"] == "unreachable"),
        "not_indexed": sum(1 for r in rows if r["status"] == "not indexed"),
        "deferred": sum(1 for r in rows if r["status"] == "deferred"),
        "not_comparable": sum(1 for r in rows if r["status"] == "not comparable"),
        "fetched_this_run": fetched,
        "fills_total": len(rows),
        "bot_price_source": "dexscreener (see bot.py)",
        "independent_price_source": "geckoterminal minute candle, on the pool the fill names",
        "establishes": "the market price written into a fill agrees with an independent venue's record of the same minute",
        "does_not_establish": "that the fill happened. a candle is a price record, not a settlement, and the effect still rests on the bot's own receipt",
        "coverage_note": "verdicts accumulate across runs because the independent venue blocks sustained use; a deferred or unreachable fill is retried later and is not a result",
        "fills": rows,
    }
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=2)
        fh.write("\n")
    print(f"  {verdict}: compared {out['compared']} (agree {out['agree']}, divergent {out['divergent']})"
          f" unreachable {out['unreachable']} deferred {out['deferred']} fetched {fetched}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

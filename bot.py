#!/usr/bin/env python3
"""Paper-trading research bot for Solana tokens.

PAPER ONLY. No wallet, no private keys, no swaps, no orders.
It reads public market data and simulates trades against a fake balance.

It also asks Jupiter what each fill would actually execute at, so the record
carries a measured price instead of an assumed one. That is a read-only quote:
no wallet, no signature, and no transaction is ever sent.

Every proposed entry passes through gate() before it is "executed". That
function is a stand-in for a real pre-execution gate: same rule names, same
allow/deny shape, but the enforcement lives in this process. It is not
CUSTOS-CORE and does not claim to be.

Usage:
    python3 bot.py --once                  # one cycle, then exit
    python3 bot.py --once --verbose        # with per-candidate reasoning
"""

import argparse
import json
import math
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

from custos_gate import CustosGate

# Built once in main(); every proposal goes through it.
GATE = None

DEXSCREENER_PROFILES = "https://api.dexscreener.com/token-profiles/latest/v1"
DEXSCREENER_TOKENS = "https://api.dexscreener.com/tokens/v1/solana/{}"
JUPITER_QUOTE = "https://lite-api.jup.ag/swap/v1/quote"
JUPITER_TOKEN = "https://lite-api.jup.ag/tokens/v2/search?query={}"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
RUGCHECK_REPORT = "https://api.rugcheck.xyz/v1/tokens/{}/report"
UA = {"User-Agent": "paperbot/0.1 (+research; paper trading only)"}

STARTING_EQUITY = 300.0

POLICY = {
    "chain_allowlist": ["solana"],
    "max_position_pct": 10.0,       # of equity, per position
    "max_open_positions": 3,
    "daily_loss_limit_pct": 15.0,   # kill switch, measured from day-start equity
    "max_entries_per_day": 20,
    "min_liquidity_usd": 30000.0,
    "min_volume_24h_usd": 50000.0,
    "max_rugcheck_score": 500,      # higher = riskier
    "block_rugcheck_risks": ["danger", "rugged", "honeypot"],
    "slippage_pct": 2.0,
    "take_profit_pct": 30.0,
    "stop_loss_pct": 15.0,
    "max_hold_minutes": 120,
}

TOKEN_BLOCKLIST = set()


# ---------------------------------------------------------------- utilities

def now():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_json(url, timeout=20):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def empty_state():
    return {
        "paper": True,
        "created_at": iso(now()),
        "day": now().strftime("%Y-%m-%d"),
        "day_start_equity": STARTING_EQUITY,
        "cash": STARTING_EQUITY,
        "positions": [],
        "closed": [],
        "entries_today": 0,
        "log": [],
    }


def load_state(path):
    if os.path.exists(path):
        with open(path) as f:
            state = json.load(f)
    else:
        state = empty_state()
    # A gate refusal the gate could not record leaves no trace in the chain, so
    # this count is the only thing that can say "the gate was refusing" while the
    # store stood still. It travels into the anchor. Present from the first cycle
    # that runs this code, so a zero in an epoch is an observation and not a
    # missing key.
    state.setdefault("gate_refusals", {
        "count": 0,
        "last_rule": None,
        "last_at": None,
        "since": iso(now()),
    })
    return state


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, path)


def log(state, kind, detail):
    state["log"].append({"ts": iso(now()), "kind": kind, "detail": detail})
    state["log"] = state["log"][-400:]


def roll_day(state):
    today = now().strftime("%Y-%m-%d")
    if state.get("day") != today:
        state["day"] = today
        state["day_start_equity"] = equity(state)
        state["entries_today"] = 0
        log(state, "day_roll", "new trading day; counters reset")


def equity(state, marks=None):
    marks = marks or {}
    val = state["cash"]
    for p in state["positions"]:
        px = marks.get(p["mint"], p["entry_price"])
        val += p["qty"] * px
    return round(val, 2)


# ------------------------------------------------------------------ market

def scan_candidates(verbose=False):
    """New Solana tokens from DexScreener, filtered on liquidity and volume."""
    try:
        profiles = fetch_json(DEXSCREENER_PROFILES)
    except Exception as e:
        return [], [f"profiles fetch failed: {e}"]

    mints = []
    for p in profiles:
        if p.get("chainId") == "solana" and p.get("tokenAddress"):
            mints.append(p["tokenAddress"])
    mints = mints[:30]
    notes = [f"profiles returned {len(profiles)}, {len(mints)} solana"]
    if not mints:
        return [], notes

    try:
        pairs = fetch_json(DEXSCREENER_TOKENS.format(",".join(mints)))
    except Exception as e:
        return [], notes + [f"pair fetch failed: {e}"]

    best = {}
    for pr in pairs or []:
        if pr.get("chainId") != "solana":
            continue
        mint = (pr.get("baseToken") or {}).get("address")
        if not mint:
            continue
        liq = float((pr.get("liquidity") or {}).get("usd") or 0)
        if mint not in best or liq > best[mint]["liquidity_usd"]:
            best[mint] = {
                "mint": mint,
                "symbol": (pr.get("baseToken") or {}).get("symbol") or "?",
                "name": (pr.get("baseToken") or {}).get("name") or "",
                "price_usd": float(pr.get("priceUsd") or 0),
                "liquidity_usd": liq,
                "volume_24h_usd": float((pr.get("volume") or {}).get("h24") or 0),
                "price_change_24h": float((pr.get("priceChange") or {}).get("h24") or 0),
                "dex": pr.get("dexId"),
                "url": pr.get("url"),
            }

    kept = []
    for c in best.values():
        if c["price_usd"] <= 0:
            continue
        if c["liquidity_usd"] < POLICY["min_liquidity_usd"]:
            if verbose:
                notes.append(f"drop {c['symbol']}: liquidity {c['liquidity_usd']:.0f}")
            continue
        if c["volume_24h_usd"] < POLICY["min_volume_24h_usd"]:
            if verbose:
                notes.append(f"drop {c['symbol']}: volume {c['volume_24h_usd']:.0f}")
            continue
        kept.append(c)

    kept.sort(key=lambda c: c["volume_24h_usd"], reverse=True)
    notes.append(f"{len(best)} tokens priced, {len(kept)} passed liquidity/volume")
    return kept, notes


def rugcheck(mint):
    """Returns (score, risk_flags, error)."""
    try:
        r = fetch_json(RUGCHECK_REPORT.format(mint))
    except Exception as e:
        return None, [], str(e)
    score = r.get("score")
    flags = []
    for risk in r.get("risks") or []:
        name = (risk.get("name") or risk.get("type") or "").lower()
        level = (risk.get("level") or "").lower()
        if name:
            flags.append(f"{name}:{level}" if level else name)
    return score, flags, None


# -------------------------------------------------------------------- gate

def gate_selftest(verbose=False):
    """Record one real refusal, once, so the public chain shows the gate saying no.

    A chain of approvals alone cannot demonstrate a fail-closed gate: a reader sees
    the gate agreeing and never sees it refuse. This submits a proposal the live
    rule set refuses on its own terms, the size ceiling, and lets the refusal land
    in the chain.

    It is a self-test, not a trade, and the record says so: client_id is
    "paperbot-selftest". It runs only while the chain holds no refusal at all, so
    the log gains one labelled refusal and then stays a record of real decisions.

    Returns True if this call recorded a refusal.
    """
    if GATE.has_refusal():
        return False
    verdict = GATE.evaluate(
        {"chain": "solana",
         "mint": "So11111111111111111111111111111111111111112",
         "usd": 250.0, "rugcheck_score": 1, "rugcheck_flags": []},
        client_id="paperbot-selftest",
    )
    rec = (verdict.get("record_hash") or "")[:16]
    if verbose:
        state = "ALLOW" if verdict["allowed"] else "DENY"
        print(f"  SELFTEST {state} {verdict['rule']}: {verdict['reason']} rec={rec}")
    return not verdict["allowed"]


def state_check(trade, state, marks=None):
    """Limits that depend on state the gate cannot see.

    These are NOT gate-enforced. The CUSTOS engine matches regex patterns
    against the serialized request, so a limit that needs the current equity,
    the open-position count or the day's running loss cannot be expressed as a
    rule. They are checked here, after the gate has allowed the action, and a
    refusal is logged as `state_deny` so the record never reads as if the gate
    refused something it never saw.
    """
    def deny(rule, reason):
        return {"allowed": False, "rule": rule, "reason": reason}

    if len(state["positions"]) >= POLICY["max_open_positions"]:
        return deny("state_max_open_positions",
                    f"already holding {len(state['positions'])}")
    if trade["usd"] > state["cash"]:
        return deny("state_insufficient_cash",
                    f"needs {trade['usd']:.2f}, cash {state['cash']:.2f}")

    eq = equity(state, marks)
    pct = (trade["usd"] / eq * 100.0) if eq > 0 else 100.0
    if pct > POLICY["max_position_pct"] + 1e-9:
        return deny("state_max_position_pct",
                    f"{pct:.1f}% of equity exceeds {POLICY['max_position_pct']}%")

    drawdown = (state["day_start_equity"] - eq) / state["day_start_equity"] * 100.0 \
        if state["day_start_equity"] else 0.0
    if drawdown >= POLICY["daily_loss_limit_pct"]:
        return deny("state_daily_loss_limit",
                    f"down {drawdown:.1f}% today, kill switch at "
                    f"{POLICY['daily_loss_limit_pct']}%")
    return None


# ----------------------------------------------------------------- execute

# ------------------------------------------------------------ fill pricing
#
# Every fill used to be booked at a flat POLICY["slippage_pct"] of 2%. That was
# an assumption, not a measurement. A live probe on 24 December 2026 quoted the
# distinct mints in this record at a $10 buy and found executable impact from
# 0.00% to 13.20%, median 3.47%, with 22 of 32 above the assumed 2%. So the bot
# now asks Jupiter what the size would actually execute at and books that. The
# flat 2% survives only as a recorded fallback, and every fill says which it used.

_DECIMALS = {}


def token_decimals(mint):
    """Decimals for a mint, from Jupiter. Cached per process. None if unknown."""
    if mint in _DECIMALS:
        return _DECIMALS[mint]
    dec = None
    try:
        res = fetch_json(JUPITER_TOKEN.format(mint), timeout=15)
        if isinstance(res, list) and res:
            dec = int(res[0].get("decimals"))
    except Exception:
        dec = None
    _DECIMALS[mint] = dec
    return dec


def executable_quote(mint, usd=None, qty=None):
    """What this size would actually execute at, per token, in USD.

    Buy: spend `usd` USDC for the mint. Sell: sell `qty` tokens for USDC.
    Returns a dict, or None when no quote is available. None is not a price of
    zero: it means this fill could not be measured and the fallback was used.
    """
    dec = token_decimals(mint)
    if dec is None:
        return None
    try:
        if usd is not None:
            amount = int(round(usd * 1e6))
            q = fetch_json(
                f"{JUPITER_QUOTE}?inputMint={USDC_MINT}&outputMint={mint}"
                f"&amount={amount}&slippageBps=100", timeout=15)
            out = int(q.get("outAmount") or 0) / (10 ** dec)
            if out <= 0:
                return None
            price = usd / out
        else:
            if qty is None or qty <= 0:
                return None
            amount = int(round(qty * (10 ** dec)))
            q = fetch_json(
                f"{JUPITER_QUOTE}?inputMint={mint}&outputMint={USDC_MINT}"
                f"&amount={amount}&slippageBps=100", timeout=15)
            out_usd = int(q.get("outAmount") or 0) / 1e6
            if out_usd <= 0:
                return None
            price = out_usd / qty
        route = ",".join(
            (s.get("swapInfo") or {}).get("label") or "?"
            for s in (q.get("routePlan") or [])) or None
        return {
            "price_usd": price,
            "impact_pct": round(float(q.get("priceImpactPct") or 0) * 100, 4),
            "route": route,
            "quoted_at": iso(now()),
        }
    except Exception:
        return None


def open_position(state, cand, usd, verdict):
    assumed = cand["price_usd"] * (1 + POLICY["slippage_pct"] / 100.0)
    quote = executable_quote(cand["mint"], usd=usd)
    if quote:
        entry = quote["price_usd"]
        price_source = "jupiter_quote"
    else:
        entry = assumed
        price_source = "flat_2pct_assumption"
    qty = usd / entry
    pos = {
        "mint": cand["mint"],
        "symbol": cand["symbol"],
        "chain": "solana",
        "qty": qty,
        "usd_in": round(usd, 2),
        "entry_price": entry,
        "entry_price_source": price_source,
        "assumed_2pct_price": assumed,
        "quote_impact_pct": (quote or {}).get("impact_pct"),
        "quote_route": (quote or {}).get("route"),
        "quote_at": (quote or {}).get("quoted_at"),
        "market_price_at_entry": cand["price_usd"],
        "opened_at": iso(now()),
        "gate_rule": verdict["rule"],
        "record_hash": verdict.get("record_hash"),
        "trace_id": verdict.get("trace_id"),
        "take_profit": entry * (1 + POLICY["take_profit_pct"] / 100.0),
        "stop_loss": entry * (1 - POLICY["stop_loss_pct"] / 100.0),
        "url": cand.get("url"),
    }
    state["cash"] = round(state["cash"] - usd, 2)
    state["positions"].append(pos)
    state["entries_today"] += 1
    rec = (verdict.get("record_hash") or "")[:16]
    detail = (f"quote impact {quote['impact_pct']:.2f}%" if quote
              else f"assumed {POLICY['slippage_pct']}%")
    log(state, "enter",
        f"{cand['symbol']} ${usd:.2f} at {entry:.8f} "
        f"(market {cand['price_usd']:.8f}, {detail}) rec={rec}")
    return pos


def close_position(state, pos, price, why):
    assumed = price * (1 - POLICY["slippage_pct"] / 100.0)
    quote = executable_quote(pos["mint"], qty=pos["qty"])
    if quote:
        exit_price = quote["price_usd"]
        exit_source = "jupiter_quote"
    else:
        exit_price = assumed
        exit_source = "flat_2pct_assumption"
    proceeds = pos["qty"] * exit_price
    pnl = proceeds - pos["usd_in"]
    state["cash"] = round(state["cash"] + proceeds, 2)
    state["positions"].remove(pos)
    state["closed"].append({**pos, "exit_price": exit_price,
                            "exit_price_source": exit_source,
                            "assumed_2pct_exit": assumed,
                            "exit_quote_impact_pct": (quote or {}).get("impact_pct"),
                            "closed_at": iso(now()),
                            "pnl_usd": round(pnl, 2), "exit_reason": why})
    state["closed"] = state["closed"][-200:]
    log(state, "exit", f"{pos['symbol']} {why} pnl ${pnl:+.2f}")


def manage_open(state):
    if not state["positions"]:
        return {}
    mints = [p["mint"] for p in state["positions"]]
    marks = {}
    try:
        pairs = fetch_json(DEXSCREENER_TOKENS.format(",".join(mints)))
        for pr in pairs or []:
            mint = (pr.get("baseToken") or {}).get("address")
            px = float(pr.get("priceUsd") or 0)
            if mint and px > 0:
                marks[mint] = px
    except Exception as e:
        log(state, "warn", f"mark fetch failed: {e}")
        return marks

    for pos in list(state["positions"]):
        px = marks.get(pos["mint"])
        if not px:
            continue
        age_min = (now() - datetime.strptime(pos["opened_at"], "%Y-%m-%dT%H:%M:%SZ")
                   .replace(tzinfo=timezone.utc)).total_seconds() / 60.0
        if px >= pos["take_profit"]:
            close_position(state, pos, px, "take_profit")
        elif px <= pos["stop_loss"]:
            close_position(state, pos, px, "stop_loss")
        elif age_min >= POLICY["max_hold_minutes"]:
            close_position(state, pos, px, "max_hold")
    return marks


def run_cycle(state_path, verbose=False):
    state = load_state(state_path)
    roll_day(state)

    marks = manage_open(state)
    eq_before = equity(state, marks)

    cands, notes = scan_candidates(verbose=verbose)
    for n in notes:
        log(state, "scan", n)

    entered = 0
    for cand in cands:
        # No pre-filtering here: every candidate reaches gate(), so a refusal
        # is recorded with the rule that caused it rather than silently skipped.
        if state["entries_today"] >= POLICY["max_entries_per_day"]:
            break

        score, flags, err = rugcheck(cand["mint"])
        if err:
            log(state, "rugcheck", f"{cand['symbol']} check failed ({err}); treated as deny")
            continue

        eq = equity(state, marks)
        usd = math.floor(min(eq * POLICY["max_position_pct"] / 100.0,
                          state["cash"]) * 100) / 100.0
        if usd < 10:
            break

        trade = {"mint": cand["mint"], "chain": "solana", "usd": usd,
                 "rugcheck_score": score, "rugcheck_flags": flags}
        verdict = GATE.evaluate(trade)

        if not verdict["allowed"]:
            rec = (verdict.get("record_hash") or "")[:16]
            # A monotonic count of gate refusals, kept because a refusal the gate
            # could not record leaves no trace in the chain at all. The anchor
            # carries this count so a repeated chain_length with a rising count
            # reads as a gate that is refusing rather than a store that is quiet.
            gr = state.setdefault("gate_refusals", {"count": 0, "last_rule": None, "last_at": None})
            gr["count"] = int(gr.get("count", 0)) + 1
            gr["last_rule"] = verdict["rule"]
            gr["last_at"] = iso(now())
            log(state, "deny",
                f"{cand['symbol']} ${usd:.2f} {verdict['rule']}: {verdict['reason']} rec={rec}")
            if verbose:
                print(f"  DENY {cand['symbol']:12} {verdict['rule']}: {verdict['reason']} rec={rec}")
            continue

        blocked = state_check(trade, state, marks)
        if blocked:
            # Written into the chain at the moment it happens. A refusal that
            # only reached state.json could be invented after the fact, and P7
            # would then be satisfiable by lying in the explanation field.
            GATE.append_refusal(verdict, blocked["rule"], blocked["reason"])
            log(state, "state_deny",
                f"{cand['symbol']} ${usd:.2f} {blocked['rule']}: {blocked['reason']}")
            if verbose:
                print(f"  STATE {cand['symbol']:11} {blocked['rule']}: {blocked['reason']}")
            continue

        pos = open_position(state, cand, usd, verdict)
        # The receipt is built from what the position actually holds, not from
        # the proposal. Copying the proposal here would compare an authorization
        # against itself and always agree.
        GATE.append_execution(verdict, {
            "chain": trade["chain"],
            "mint": trade["mint"],
            "usd": pos["usd_in"],
            "rugcheck_score": trade["rugcheck_score"],
            "rugcheck_flags": trade["rugcheck_flags"],
            "qty": pos["qty"],
            "entry_price": pos["entry_price"],
        }, note=f"entered {cand['symbol']}")
        entered += 1
        if verbose:
            print(f"  ENTER {cand['symbol']:12} ${usd:.2f} score={score} flags={flags}")

    eq_after = equity(state, marks)
    log(state, "cycle",
        f"equity {eq_before:.2f} -> {eq_after:.2f} | open {len(state['positions'])} | "
        f"entered {entered} | candidates {len(cands)}")

    save_state(state_path, state)
    return state, eq_before, eq_after, entered, len(cands)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="run one cycle and exit")
    ap.add_argument("--state", default="state.json")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--audit-db", default="audit.db")
    ap.add_argument("--policy-db", default="policy.db")
    ap.add_argument("--no-anchor", action="store_true",
                    help="skip anchoring this cycle")
    a = ap.parse_args()

    global GATE
    GATE = CustosGate(blocked_mints=TOKEN_BLOCKLIST,
                      audit_db=a.audit_db, policy_db=a.policy_db)

    if not a.once:
        print("This build runs one cycle per invocation: use --once.")
        return 2

    if gate_selftest(a.verbose):
        print("       recorded one labelled refusal (client_id paperbot-selftest)")

    state, before, after, entered, cands = run_cycle(a.state, a.verbose)
    eq = equity(state)
    print(f"PAPER  equity ${eq:.2f}  (was ${before:.2f})  "
          f"open {len(state['positions'])}  closed {len(state['closed'])}  "
          f"candidates {cands}  entries {entered}")
    print(f"       day-start ${state['day_start_equity']:.2f}  cash ${state['cash']:.2f}")
    st = GATE.chain_status()
    print(f"       gate {st['backend']}  verify={st['verify_ok']} ({st['verify_detail']})")

    if not a.no_anchor:
        try:
            from anchor import anchor_once
            _, _, _, _, heads, _ = anchor_once(a.audit_db, verbose=False)
            if heads:
                last = max(heads, key=lambda d: int(d["epoch"]))
                print(f"       anchored epoch {last['epoch']} at length "
                      f"{last['chain_length']} ({last['head_hash'][:16]})")
        except Exception as exc:  # fail-visible, never blocks the cycle
            print(f"       anchor FAILED: {exc}")
    for e in state["log"][-6:]:
        print(f"  {e['ts']}  {e['kind']:9} {e['detail']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

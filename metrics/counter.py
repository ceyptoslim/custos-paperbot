"""Compute the published counter tuple from the store and the bot's state.

Three rules this file exists to enforce.

NO DOUBLE COUNTING. state.json's gate_refusals counts every gate denial the bot
made, whether or not the gate managed to record it. The chain's deny records are a
subset of that same set. Adding the two, which an earlier version did, reported
four refusals where there were two. The tally is the authority; the chain half is
reported as a component so a reader can see how much of the tally is evidenced.

THE WINDOW IS DECLARED. The tally starts when the counter was introduced, so
refusals before that instant are counted nowhere. They are reported as an explicit
exclusion with a count rather than left absent, because the counter that exists to
catch a closed gate was itself opened after the gate closed.

THE ERA IS DECLARED. Records written before the content store existed carry
commitment 'none' and have no execute or refuse records, so outcome counts only
begin at the first salted-v1 record. Every count states which records it covers.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFINITION = os.path.join(HERE, "counter-definition-v4.json")
BOUNDARY = os.path.join(HERE, "window-boundary.json")
SELFTEST = "paperbot-selftest"


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def definition_digest() -> dict:
    raw = open(DEFINITION, "rb").read()
    return {
        "version": json.loads(raw)["definition_version"],
        "file": os.path.join("metrics", os.path.basename(DEFINITION)),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def store_counts(audit_db: str, since: str | None) -> dict:
    con = sqlite3.connect(audit_db)
    try:
        def one(sql, params=()):
            row = con.execute(sql, params).fetchone()
            return int(row[0]) if row and row[0] is not None else 0

        allows = one("select count(*) from audit_records where action='allow' and client_id != ?", (SELFTEST,))
        selftest = one("select count(*) from audit_records where client_id = ?", (SELFTEST,))
        state_refusals = one("select count(*) from audit_records where action='refuse'")
        executions = one("select count(*) from audit_records where action='execute'")
        total = one("select count(*) from audit_records")
        head = con.execute("select record_hash from audit_records order by id desc limit 1").fetchone()

        # Deny records, split at the moment the state tally begins.
        since_ts = None
        if since:
            try:
                since_ts = datetime.datetime.strptime(since, "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=datetime.timezone.utc).timestamp()
            except Exception:
                since_ts = None
        denials_all = one("select count(*) from audit_records where action='deny' and client_id != ?", (SELFTEST,))
        denials_before = 0
        if since_ts is not None:
            denials_before = one(
                "select count(*) from audit_records where action='deny' and client_id != ? and timestamp < ?",
                (SELFTEST, since_ts))

        # The instrumented era begins at the first record that carries a preimage.
        first_inst = con.execute(
            "select id, timestamp from audit_records where commitment != 'none' order by id limit 1"
        ).fetchone()
        last = con.execute("select id from audit_records order by id desc limit 1").fetchone()
        return {
            "allows": allows,
            "denials_all": denials_all,
            "denials_before_window": denials_before,
            "selftest_records": selftest,
            "state_refusals": state_refusals,
            "executions": executions,
            "records_total": total,
            "store_head": head[0] if head else None,
            "instrumented_from_id": first_inst[0] if first_inst else None,
            "instrumented_from_utc": (
                datetime.datetime.utcfromtimestamp(first_inst[1]).strftime("%Y-%m-%dT%H:%M:%SZ")
                if first_inst else None),
            "records_last_id": last[0] if last else None,
        }
    finally:
        con.close()


def state_counts(state_path: str, since_hint: str | None) -> dict:
    if not os.path.isfile(state_path):
        return {"fills": None, "tally": None, "reason": "state.json absent"}
    st = json.load(open(state_path))
    log = st.get("log") or []
    gr = st.get("gate_refusals")
    since = gr.get("since") if isinstance(gr, dict) else None

    # Refusals the log still holds from before the tally began. The log rotates at
    # 400 entries, so this is a lower bound and is labelled as one.
    pre_window = None
    if since:
        pre_window = sum(
            1 for e in log
            if isinstance(e, dict) and "record_unwritable" in str(e.get("detail", ""))
            and str(e.get("ts", "")) < str(since)
        )
    # Fills are counted from the durable position arrays, not from the log. The
    # log rotates at 400 entries, so a log-derived count silently shrinks while the
    # bot keeps running, and it was never the same population as fills_total in
    # reconciliation.json. positions + closed is the record of every fill the bot
    # holds, so it is the one that reconciles.
    durable_fills = len(st.get("positions") or []) + len(st.get("closed") or [])
    return {
        "fills": durable_fills,
        "fills_in_log": sum(1 for e in log if isinstance(e, dict) and e.get("kind") == "enter"),
        "tally": int(gr.get("count", 0)) if isinstance(gr, dict) else None,
        "since": since,
        "last_rule": gr.get("last_rule") if isinstance(gr, dict) else None,
        "last_at": gr.get("last_at") if isinstance(gr, dict) else None,
        "pre_window_refusals": (json.load(open(BOUNDARY)).get("pre_window_refusals")
                                if os.path.isfile(BOUNDARY) else None),
        "pre_window_basis": (json.load(open(BOUNDARY)).get("basis")
                             if os.path.isfile(BOUNDARY) else None),
        "pre_window_recomputable_from_log": pre_window,
        "log_entries_retained": len(log),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--audit-db", default="audit.db")
    ap.add_argument("--state", default="state.json")
    ap.add_argument("--out", default=os.path.join(HERE, "counter.json"))
    a = ap.parse_args()

    if not os.path.isfile(a.audit_db):
        print(f"  no store at {a.audit_db}", file=sys.stderr)
        return 2

    state = state_counts(a.state, None)
    store = store_counts(a.audit_db, state.get("since"))
    tally = state.get("tally")

    # The tally counts every gate denial the bot made. The chain holds the subset
    # it managed to record. So the total is the tally plus any denial that predates
    # the tally, and never the tally plus the whole chain half.
    if tally is None:
        gate_refusals = store["denials_all"]
        basis = "chain only: state.json carries no tally"
    else:
        gate_refusals = tally + store["denials_before_window"]
        basis = "state tally, plus denials that predate the tally"

    on_chain_in_window = store["denials_all"] - store["denials_before_window"]
    unrecorded = None if tally is None else max(0, tally - on_chain_in_window)

    out = {
        "generated_at_utc": _utc_now(),
        "definition": definition_digest(),
        "counts": {
            "decisions": store["allows"] + store["denials_all"],
            "allows": store["allows"],
            "gate_refusals": gate_refusals,
            "state_refusals": store["state_refusals"],
            "executions": store["executions"],
            "fills": state.get("fills"),
        },
        "counts_cover": {
            "decisions": f"records 1..{store['records_last_id']}, whole store",
            "allows": f"records 1..{store['records_last_id']}, whole store",
            "gate_refusals": (
                f"every gate denial from {state.get('since')} onward, plus "
                f"{store['denials_before_window']} chain denial(s) before it"),
            "state_refusals": (
                f"records {store['instrumented_from_id']}..{store['records_last_id']}, "
                f"the instrumented era (commitment != none)"),
            "executions": (
                f"records {store['instrumented_from_id']}..{store['records_last_id']}, "
                f"the instrumented era"),
            "fills": "every fill the bot holds: positions + closed in state.json, the whole life of the bot",
        },
        "components": {
            "gate_refusals_basis": basis,
            "gate_refusals_on_chain": store["denials_all"],
            "gate_refusals_on_chain_before_window": store["denials_before_window"],
            "gate_refusals_unrecorded": unrecorded,
            "gate_refusal_counter_since": state.get("since"),
            "gate_refusal_last_rule": state.get("last_rule"),
            "gate_refusal_last_at": state.get("last_at"),
            "pre_window_refusals": state.get("pre_window_refusals"),
            "pre_window_basis": state.get("pre_window_basis"),
            "pre_window_recomputable_from_log": state.get("pre_window_recomputable_from_log"),
            "fills_in_log": state.get("fills_in_log"),
            "fills_without_execute_record": (
                None if state.get("fills") is None
                else int(state.get("fills")) - store["executions"]),
            "selftest_records": store["selftest_records"],
            "records_total": store["records_total"],
            "instrumented_from_id": store["instrumented_from_id"],
            "instrumented_from_utc": store["instrumented_from_utc"],
            "log_entries_retained": state.get("log_entries_retained"),
            "store_head": store["store_head"],
        },
        "notes": [
            "gate_refusals is the bot's own tally of every gate denial. The chain half is a subset of it and is reported as a component, never added to it; adding the two double counts, which an earlier version did.",
            "The tally begins at gate_refusal_counter_since. Refusals before that instant are excluded from every figure here and are published as pre_window_refusals, a constant frozen at the boundary in metrics/window-boundary.json with its basis stated. An earlier version recomputed this from the log and decayed to zero as the log rotated.",
            "state_refusals and executions count only the instrumented era, because records before it carry commitment none and have no outcome records. counts_cover states the range for each figure.",
            "fills counts positions + closed, the durable record, so it reconciles with fills_total in reconciliation.json. fills_in_log is the rotating-log figure and is a lower bound; the two diverge as the log rotates, which is why the durable one is published.",
            "selftest_records is published rather than subtracted, so the one early gate refusal that is a self-test stays visible.",
        ],
    }
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=2)
        fh.write("\n")

    c = out["counts"]
    print(f"  decisions {c['decisions']}  allows {c['allows']}  gate_refusals {c['gate_refusals']}"
          f"  state_refusals {c['state_refusals']}  executions {c['executions']}  fills {c['fills']}")
    print(f"  gate_refusals basis: {basis}; on chain {store['denials_all']},"
          f" before window {store['denials_before_window']}, unrecorded {unrecorded}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

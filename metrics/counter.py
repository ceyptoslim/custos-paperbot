"""Compute the published counter tuple from the store and the bot's state.

The definition lives in counter-definition-v1.json and its sha256 travels with
the output, so a reader can anchor the definition rather than trust the prose
that happens to be in the README today.

Every count here is recomputable by hand from the two committed files. Nothing
is inferred and nothing is smoothed: a count that cannot be taken is reported as
null with a reason, never as zero.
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
DEFINITION = os.path.join(HERE, "counter-definition-v1.json")
SELFTEST = "paperbot-selftest"


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def definition_digest() -> dict:
    raw = open(DEFINITION, "rb").read()
    return {
        "version": json.loads(raw)["definition_version"],
        "file": "metrics/counter-definition-v1.json",
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def store_counts(audit_db: str) -> dict:
    con = sqlite3.connect(audit_db)
    try:
        def one(sql, params=()):
            row = con.execute(sql, params).fetchone()
            return int(row[0]) if row and row[0] is not None else 0

        allows = one("select count(*) from audit_records where action='allow' and client_id != ?", (SELFTEST,))
        denials = one("select count(*) from audit_records where action='deny' and client_id != ?", (SELFTEST,))
        selftest = one("select count(*) from audit_records where client_id = ?", (SELFTEST,))
        state_refusals = one("select count(*) from audit_records where action='refuse'")
        executions = one("select count(*) from audit_records where action='execute'")
        head = con.execute("select record_hash from audit_records order by id desc limit 1").fetchone()
        return {
            "allows": allows,
            "gate_refusals_on_chain": denials,
            "selftest_records": selftest,
            "state_refusals": state_refusals,
            "executions": executions,
            "store_head": head[0] if head else None,
        }
    finally:
        con.close()


def state_counts(state_path: str) -> dict:
    if not os.path.isfile(state_path):
        return {"fills": None, "unrecorded_refusals": None, "reason": "state.json absent"}
    st = json.load(open(state_path))
    log = st.get("log") or []
    gr = st.get("gate_refusals")
    return {
        "fills": sum(1 for e in log if isinstance(e, dict) and e.get("kind") == "enter"),
        "unrecorded_refusals": int(gr.get("count", 0)) if isinstance(gr, dict) else None,
        "gate_refusal_counter_since": gr.get("since") if isinstance(gr, dict) else None,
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

    store = store_counts(a.audit_db)
    state = state_counts(a.state)

    unrecorded = state.get("unrecorded_refusals")
    gate_refusals = None if unrecorded is None else store["gate_refusals_on_chain"] + unrecorded

    out = {
        "generated_at_utc": _utc_now(),
        "definition": definition_digest(),
        "counts": {
            "decisions": store["allows"] + store["gate_refusals_on_chain"],
            "allows": store["allows"],
            "gate_refusals": gate_refusals,
            "state_refusals": store["state_refusals"],
            "executions": store["executions"],
            "fills": state.get("fills"),
        },
        "components": {
            "gate_refusals_on_chain": store["gate_refusals_on_chain"],
            "gate_refusals_unrecorded": unrecorded,
            "gate_refusal_counter_since": state.get("gate_refusal_counter_since"),
            "selftest_records": store["selftest_records"],
            "log_entries_retained": state.get("log_entries_retained"),
            "store_head": store["store_head"],
        },
        "notes": [
            "gate_refusals adds a chain count to a state count. The state half is operator-written testimony, labelled so it can be discounted.",
            "fills is taken from state.json, whose log keeps the newest 400 entries, so it is a lower bound before that horizon.",
            "selftest_records is published rather than subtracted, so the one early gate refusal that is a self-test stays visible.",
        ],
    }
    with open(a.out, "w") as fh:
        json.dump(out, fh, indent=2, sort_keys=False)
        fh.write("\n")

    c = out["counts"]
    print(f"  decisions {c['decisions']}  allows {c['allows']}  gate_refusals {c['gate_refusals']}"
          f"  state_refusals {c['state_refusals']}  executions {c['executions']}  fills {c['fills']}")
    print(f"  definition sha256 {out['definition']['sha256'][:16]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

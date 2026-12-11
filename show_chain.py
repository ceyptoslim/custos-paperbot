"""Print the audit chain the gate has been writing, and verify it.

Run after bot.py has done at least one cycle:
    python3 show_chain.py [audit.db]
"""

import sqlite3
import sys

from custos_gate import CustosGate

DB = sys.argv[1] if len(sys.argv) > 1 else "audit.db"


def dump(db):
    con = sqlite3.connect(db)
    cur = con.cursor()
    rows = cur.execute(
        "select id, timestamp, action, triggered_rule, record_hash, previous_hash, trace_id "
        "from audit_records order by id"
    ).fetchall()
    if not rows:
        print("  chain is empty")
        return
    print(f"  {len(rows)} record(s) in {db}\n")
    print(f"  {'#':>3}  {'action':7} {'rule':36} {'record':17} {'prev':17}")
    print("  " + "-" * 88)
    for rid, ts, action, rule, rh, ph, trace in rows:
        print(f"  {rid:>3}  {str(action):7} {str(rule or '-'):36} "
              f"{(rh or '')[:16]:17} {(ph or '')[:16]:17}")
    print()

    # Walk the links ourselves, independent of the library's own check.
    broken = []
    prev = None
    for rid, ts, action, rule, rh, ph, trace in rows:
        if prev is not None and ph != prev:
            broken.append(rid)
        prev = rh
    print(f"  link walk: {'all previous_hash values match the prior record' if not broken else f'BROKEN at {broken}'}")

    # And the library's verdict.
    g = CustosGate(audit_db=db)
    st = g.chain_status()
    print(f"  library verify: {st['verify_ok']} ({st['verify_detail']}) | backend {st['backend']}")


if __name__ == "__main__":
    dump(DB)

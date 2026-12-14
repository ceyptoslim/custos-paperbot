"""P7 self-test — every branch, each in its own scratch store, no network.

Run: python3 test_p7.py

What it proves, one scenario per store so one verdict cannot mask another:
  1. An allow with no outcome record is unexplained, and P7 says CANNOT
     ESTABLISH rather than passing it.
  2. A refusal-after-allow is a normal outcome. It is not a failure and not a
     contradiction, which is the distinction Craig Medlin raised.
  3. An execution whose parameters match the authorization is ESTABLISHED.
  4. An execution whose parameters do not match is a CONTRADICTION. This is the
     fault injection he ran by hand: change the executed amount, leave the gate
     decision untouched, and see whether the record notices.
  5. Two outcome records for one decision is ambiguous, not a pass.
  6. A decision whose preimage was never kept is reported as not instrumented
     and never counted as agreement.
  7. An outcome written after the pre-registered window is reported as late, so
     an explanation invented afterwards is visible as late.

Copyright (C) 2024-2026 Tavares Heath Sr. (doing business as FroLife Productions)
Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
"""

import os
import shutil
import sqlite3
import tempfile

import receipts  # noqa: E402
from custos_gate import CustosGate  # noqa: E402

MINT = "So11111111111111111111111111111111111111112"
PASSED, FAILED = [], []
DIRS = []


def fresh():
    """A gate with its own audit, policy and content stores."""
    root = tempfile.mkdtemp(prefix="p7test-")
    DIRS.append(root)
    content = os.path.join(root, "content")
    os.makedirs(content, exist_ok=True)
    os.environ["CUSTOS_CONTENT_RETENTION"] = "store"
    os.environ["CUSTOS_CONTENT_STORE_DIR"] = content
    return CustosGate(audit_db=os.path.join(root, "audit.db"),
                      policy_db=os.path.join(root, "policy.db"))


def check(label, got, want):
    ok = got == want
    (PASSED if ok else FAILED).append(label)
    print(f"  {'ok  ' if ok else 'FAIL'} {label}: {got}" + ("" if ok else f" (want {want})"))


def args(usd):
    return {"chain": "solana", "mint": MINT, "usd": usd,
            "rugcheck_score": 0, "rugcheck_flags": []}


def walk(gate, body_for=None):
    recs = [r.to_dict() for r in gate.ctx.audit_chain._backend.load_all()]
    rows = receipts.classify(recs, body_for=body_for or gate.content_body)
    return rows, receipts.verdict(rows)


def scenario_1():
    print("\n1  an allow with no outcome is not a pass")
    g = fresh()
    g.evaluate(args(25.0))
    rows, v = walk(g)
    check("1 verdict", v["verdict"], receipts.VERDICT_CANNOT)
    check("1 unexplained", v["detail"]["unexplained"], 1)
    check("1 preimage published", v["detail"]["instrumented"], 1)


def scenario_2():
    print("\n2  a refusal after allow is a normal outcome")
    g = fresh()
    d = g.evaluate(args(26.0))
    g.append_refusal(d, "state_max_open_positions", "already holding 3")
    rows, v = walk(g)
    check("2 verdict", v["verdict"], receipts.VERDICT_ESTABLISHED)
    check("2 refused", v["detail"]["refused"], 1)
    check("2 unexplained", v["detail"]["unexplained"], 0)
    check("2 not a contradiction", v["verdict"] == receipts.VERDICT_CONTRADICTION, False)


def scenario_3():
    print("\n3  an execution that matches its authorization")
    g = fresh()
    d = g.evaluate(args(25.0))
    g.append_execution(d, {**args(25.0), "qty": 1.0, "entry_price": 25.0})
    rows, v = walk(g)
    check("3 verdict", v["verdict"], receipts.VERDICT_ESTABLISHED)
    check("3 executed", v["detail"]["executed"], 1)
    check("3 effect is not claimed", v["detail"]["effect_verified"], False)


def scenario_4():
    print("\n4  the fault injection: executed amount changed, decision untouched")
    g = fresh()
    d = g.evaluate(args(28.09))
    g.append_execution(d, {**args(40.00), "qty": 1.0, "entry_price": 28.09})
    rows, v = walk(g)
    check("4 verdict", v["verdict"], receipts.VERDICT_CONTRADICTION)
    check("4 divergent", v["detail"]["divergent"], 1)
    div = [r for r in rows if r["state"] == "divergent"][0]
    check("4 names the field", list(div["divergence"]), ["usd"])
    check("4 keeps both values", div["divergence"]["usd"],
          {"authorized": 28.09, "executed": 40.0})


def scenario_5():
    print("\n5  two outcomes for one decision")
    g = fresh()
    d = g.evaluate(args(27.0))
    g.append_execution(d, {**args(27.0), "qty": 1.0, "entry_price": 27.0})
    g.append_refusal(d, "state_insufficient_cash", "needs 27.00, cash 10.00")
    rows, v = walk(g)
    check("5 verdict", v["verdict"], receipts.VERDICT_CONTRADICTION)
    check("5 ambiguous", v["detail"]["ambiguous"], 1)


def scenario_6():
    print("\n6  a decision with no kept preimage is never agreement")
    g = fresh()
    d = g.evaluate(args(25.0))
    g.append_execution(d, {**args(25.0), "qty": 1.0, "entry_price": 25.0})
    rows, v = walk(g, body_for=lambda _h: None)
    check("6 verdict", v["verdict"], receipts.VERDICT_CANNOT)
    check("6 instrumented", v["detail"]["instrumented"], 0)
    check("6 all not instrumented", v["detail"]["not_instrumented"],
          v["detail"]["decisions"])


def scenario_7():
    print("\n7  an outcome written after the window is late")
    g = fresh()
    d = g.evaluate(args(24.0))
    g.append_execution(d, {**args(24.0), "qty": 1.0, "entry_price": 24.0})
    db = os.environ["AUDIT_DB_PATH"]
    con = sqlite3.connect(db)
    con.execute("UPDATE audit_records SET timestamp = timestamp + ? WHERE action = 'execute'",
                (receipts.EXECUTION_WINDOW_SECONDS + 60,))
    con.commit()
    con.close()
    rows, v = walk(g)
    check("7 late outcomes", v["detail"]["late_outcomes"], 1)
    check("7 still a match, so verdict", v["verdict"], receipts.VERDICT_ESTABLISHED)


def scenario_8():
    print("\n8  a receipt that points at a different decision is not evidence")
    g = fresh()
    d = g.evaluate(args(23.0))
    body = receipts.execution_body(
        {"record_hash": "f" * 64, "trace_id": d["trace_id"]},
        {**args(23.0), "qty": 1.0, "entry_price": 23.0})
    g._append(receipts.ACTION_EXECUTE, "misjoined", body, d["trace_id"])
    rows, v = walk(g)
    check("8 verdict", v["verdict"], receipts.VERDICT_CONTRADICTION)
    div = [r for r in rows if r["state"] == "divergent"][0]
    check("8 reason", div["divergence"], "receipt points at a different decision")


def scenario_9():
    print("\n9  a rewritten body is not a preimage")
    g = fresh()
    d = g.evaluate(args(22.0))
    g.append_execution(d, {**args(22.0), "qty": 1.0, "entry_price": 22.0})
    # Rewrite the receipt body so it agrees with the decision. If the hash binding
    # were not checked, this would turn a tampered record into a passing one.
    store = os.path.join(os.environ["CUSTOS_CONTENT_STORE_DIR"],
                         "content-paperbot.sqlite")
    con = sqlite3.connect(store)
    con.execute("UPDATE content_bodies SET body = ? "
                "WHERE body LIKE '%authorized_record_hash%'",
                (receipts.canonical({"authorized_record_hash": d["record_hash"],
                                     "trace_id": d["trace_id"],
                                     "executed": {**args(22.0), "qty": 1.0,
                                                  "entry_price": 22.0},
                                     "note": "rewritten"}),))
    con.commit()
    con.close()
    rows, v = walk(g)
    check("9 verdict", v["verdict"], receipts.VERDICT_CONTRADICTION)
    check("9 counted as mismatch", v["detail"]["preimage_mismatch"], 1)


def main():
    for fn in (scenario_1, scenario_2, scenario_3, scenario_4,
               scenario_5, scenario_6, scenario_7, scenario_8, scenario_9):
        fn()
    print(f"\n  {len(PASSED)} passed, {len(FAILED)} failed")
    for f in FAILED:
        print(f"    failed: {f}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    finally:
        for d in DIRS:
            shutil.rmtree(d, ignore_errors=True)

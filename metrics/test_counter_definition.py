"""Fail the build when the definition and the artifact disagree.

A digest proves a file did not change. It does not prove the file is true, and
Amit Thakur found the case that matters: v2's counts section still carried v1's
wording while its identities section carried the correction, so a reader who
implemented the sentences got ten gate refusals where the artifact published five.

So this test does not read the definition as prose and agree with it. It
recomputes every figure independently, using only the method the definition
states, from the store and the state, and asserts the published tuple matches.
If the code changes and the definition does not, or the reverse, this fails.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SELFTEST = "paperbot-selftest"


def _load(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as fh:
        return json.load(fh)


def _store():
    path = os.path.join(ROOT, "audit.db")
    if not os.path.isfile(path):
        return None
    con = sqlite3.connect(path)
    try:
        def one(sql, params=()):
            row = con.execute(sql, params).fetchone()
            return int(row[0]) if row and row[0] is not None else 0
        return {
            "allows": one("select count(*) from audit_records where action='allow' and client_id != ?", (SELFTEST,)),
            "denies": one("select count(*) from audit_records where action='deny' and client_id != ?", (SELFTEST,)),
            "refuses": one("select count(*) from audit_records where action='refuse'"),
            "executes": one("select count(*) from audit_records where action='execute'"),
        }
    finally:
        con.close()


def test_counts_section_does_not_carry_the_v1_defect():
    """The exact wording that produced the disagreement must not come back."""
    counts = _load("counter-definition-v3.json")["counts"]
    forbidden = {
        "gate_refusals": ["PLUS state.json gate_refusals.count"],
        "fills": ["log entries where kind"],
    }
    for figure, phrases in forbidden.items():
        text = counts[figure]
        for phrase in phrases:
            assert phrase not in text, (
                f"definition counts[{figure!r}] reintroduces {phrase!r}, which double counts "
                f"or names the rotating log; the code does neither"
            )
    assert "positions" in counts["fills"], "fills must be defined from positions + closed"


def test_every_figure_is_defined_and_the_tuple_publishes_it():
    counts = _load("counter-definition-v3.json")["counts"]
    published = _load("counter.json")["counts"]
    for figure in ("decisions", "allows", "gate_refusals", "state_refusals", "executions", "fills"):
        assert figure in counts, f"{figure} is published but not defined"
        assert figure in published, f"{figure} is defined but not published"


def test_independent_recomputation_matches_the_published_tuple():
    store = _store()
    if store is None:
        print("  no store beside metrics/, skipping recomputation")
        return
    state = json.load(open(os.path.join(ROOT, "state.json")))
    boundary = _load("window-boundary.json")
    published = _load("counter.json")["counts"]

    tally = int((state.get("gate_refusals") or {}).get("count", 0))
    pre_window = int(boundary.get("pre_window_refusals") or 0)
    pre_window_on_chain = int(boundary.get("pre_window_on_chain_refusals") or 0)

    expected = {
        "allows": store["allows"],
        "decisions": store["allows"] + store["denies"],
        "gate_refusals": tally + pre_window_on_chain,
        "state_refusals": store["refuses"],
        "executions": store["executes"],
        "fills": len(state.get("positions") or []) + len(state.get("closed") or []),
    }
    for figure, want in expected.items():
        got = published[figure]
        assert got == want, f"{figure}: definition says {want}, artifact publishes {got}"
    assert pre_window >= 0, "the frozen pre-window count must be a stated number"


def test_identities_close():
    published = _load("counter.json")
    counts, comp = published["counts"], published["components"]
    assert counts["decisions"] == counts["allows"] + comp["gate_refusals_on_chain"], (
        "decisions must equal allows plus the chain deny records"
    )
    if comp.get("fills_without_execute_record") is not None:
        assert comp["fills_without_execute_record"] == counts["fills"] - counts["executions"], (
            "fills_without_execute_record must be fills minus executions"
        )
    assert counts["fills"] != comp.get("fills_in_log") or counts["fills"] == 0, (
        "fills and fills_in_log are different populations; equality here means one of them is wrong"
    )


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ok   {name}")
            except AssertionError as exc:
                failures += 1
                print(f"  FAIL {name}: {exc}")
    sys.exit(1 if failures else 0)

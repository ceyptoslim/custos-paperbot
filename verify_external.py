"""Check the audit store against the external anchor log.

This is the check the internal chain cannot perform. It answers these questions
separately and refuses to collapse them:

  P1  are the records internally consistent (recomputed from the copy)?
  P2  does every anchored head match the recomputed record hash at that length?
  P3  is the anchor chain itself intact (epochs, prev links, anchor hashes)?
  P4  does the store look complete against the anchors (truncation detection)?
  P5  does each cited policy digest match the anchored policy commit?
  P6  is every cited policy commit actually anchored?
  P7  did the action that ran match the action the gate allowed?

P1 to P6 are custody propositions computed by the shipped `verify_custody`.
P7 is computed here, in the demo, because it is a proposition about execution
rather than about custody, and because the six are already published and
reviewed and should not change shape underneath that review.

A consistent rewrite of the store passes P1 and fails P2. A deletion passes P1
and fails P4. Neither is visible from inside the store. P7 answers a different
question again: the store can be perfect and still describe a decision whose
outcome was something else.

Usage:
    python3 verify_external.py [--audit-db audit.db] [--anchor-repo anchor-repo]
"""

import argparse
import json

from custos.custody import GitAnchorSink, verify_custody

import receipts
from custos_gate import TENANT_ID, CustosGate

VERDICT_MARK = {
    "ESTABLISHED": "ESTABLISHED",
    "CANNOT ESTABLISH": "CANNOT ESTABLISH",
    "CONTRADICTION": "CONTRADICTION",
}


def run(audit_db="audit.db", anchor_repo="anchor-repo", as_json=False,
        json_out=None, fail_on_contradiction=False):
    gate = CustosGate(audit_db=audit_db)
    chain = gate.tm.get_strict(TENANT_ID).audit_chain
    records = [r.to_dict() for r in chain._backend.load_all()]

    anchors = GitAnchorSink(anchor_repo).load_anchors()

    result = verify_custody(records, anchors)

    # P7 — execution against authorization. Kept outside `result["verdicts"]`
    # on purpose: those six are the custody contract, and folding a seventh into
    # them would change a shape other people have already reviewed.
    rows = receipts.classify(records, body_for=gate.content_body)
    p7 = receipts.verdict(rows)

    if as_json:
        print(json.dumps({"records": len(records), "anchors": len(anchors),
                          "result": result,
                          "p7": {"verdict": p7["verdict"],
                                 "detail": p7["detail"],
                                 "note": p7["note"],
                                 "decisions": rows}},
                         indent=2, default=str))
        return result

    print(f"  store: {len(records)} record(s)   anchors: {len(anchors)}")
    for key, verdict in (result.get("verdicts") or {}).items():
        print(f"  {key:34} {verdict}")
    if result.get("overall"):
        print(f"  {'overall':34} {result['overall']}")
    for k, v in (result.get("detail") or {}).items():
        if isinstance(v, str):
            print(f"    {k}: {v[:80]}")

    print(f"  {'P7_execution_matches_authorization':34} {p7['verdict']}")
    for line in receipts.report(rows, p7):
        print(line)

    if json_out:
        # Written from the run that just happened, so the page shows a verdict
        # rather than a claim. No timestamp of its own: the anchor log is what
        # dates this, not a field the writer controls.
        # The anchor workflow writes its epoch after this verification runs, so
        # this file is always one anchor behind the log by construction. Amit
        # Thakur read that gap as drift. It is a property of the order of the two
        # workflows, so the newest anchor this run actually saw is recorded beside
        # the count, and the lag is stated rather than left to be inferred.
        head_anchors = [a for a in anchors if a.get("kind") != "policy_commit"]
        newest = max(head_anchors, key=lambda a: int(a["epoch"])) if head_anchors else None
        payload = {
            "records": len(records),
            "anchors": len(anchors),
            "newest_anchor_epoch_seen": int(newest["epoch"]) if newest else None,
            "newest_anchor_chain_length_seen": int(newest["chain_length"]) if newest else None,
            "anchor_lag_note": (
                "This verification runs before the anchor workflow writes its epoch, so the "
                "newest epoch in the anchor log may cover records this run has not seen. A "
                "reader comparing this file against the log will find it one anchor behind by "
                "construction, not by drift."),
            "verdicts": result.get("verdicts") or {},
            "overall": result.get("overall"),
            "detail": {k: v for k, v in (result.get("detail") or {}).items()
                       if isinstance(v, str)},
            "p7": {"verdict": p7["verdict"], "detail": p7["detail"],
                   "note": p7["note"],
                   # p7 counts decisions it can see in the store at this moment;
                   # counter.json counts the tuple over its own stated range. The
                   # word "decisions" is shared, so the population is named here
                   # rather than left for a reader to reconcile.
                   "decisions_population": "decisions visible in the store during this verification; not the counter tuple's decisions, which cover the range stated in counts_cover"},
        }
        with open(json_out, "w") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)

    if fail_on_contradiction:
        bad = [k for k, v in (result.get("verdicts") or {}).items()
               if v == receipts.VERDICT_CONTRADICTION]
        if p7["verdict"] == receipts.VERDICT_CONTRADICTION:
            bad.append("P7_execution_matches_authorization")
        if bad:
            print(f"  FAILED: contradiction in {', '.join(bad)}")
            raise SystemExit(2)
    return result


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--audit-db", default="audit.db")
    ap.add_argument("--anchor-repo", default="anchor-repo")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--json-out", default=None,
                    help="write the verdicts to this path for the dashboard")
    ap.add_argument("--fail-on-contradiction", action="store_true",
                    help="exit 2 when any proposition contradicts")
    a = ap.parse_args()
    run(a.audit_db, a.anchor_repo, a.json, a.json_out, a.fail_on_contradiction)

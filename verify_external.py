"""Check the audit store against the external anchor log.

This is the check the internal chain cannot perform. It answers four questions
separately and refuses to collapse them:

  P1  are the records internally consistent (recomputed from the copy)?
  P2  does every anchored head match the recomputed record hash at that length?
  P3  is the anchor chain itself intact (epochs, prev links, anchor hashes)?
  P4  does the store look complete against the anchors (truncation detection)?

A consistent rewrite of the store passes P1 and fails P2. A deletion passes P1
and fails P4. Neither is visible from inside the store.

Usage:
    python3 verify_external.py [--audit-db audit.db] [--anchor-repo anchor-repo]
"""

import argparse
import json

from custos.custody import GitAnchorSink, verify_custody

from custos_gate import TENANT_ID, CustosGate

VERDICT_MARK = {
    "ESTABLISHED": "ESTABLISHED",
    "CANNOT ESTABLISH": "CANNOT ESTABLISH",
    "CONTRADICTION": "CONTRADICTION",
}


def run(audit_db="audit.db", anchor_repo="anchor-repo", as_json=False):
    gate = CustosGate(audit_db=audit_db)
    chain = gate.tm.get_strict(TENANT_ID).audit_chain
    records = [r.to_dict() for r in chain._backend.load_all()]

    anchors = GitAnchorSink(anchor_repo).load_anchors()

    result = verify_custody(records, anchors)
    if as_json:
        print(json.dumps({"records": len(records), "anchors": len(anchors),
                          "result": result}, indent=2, default=str))
        return result

    print(f"  store: {len(records)} record(s)   anchors: {len(anchors)}")
    for key, verdict in (result.get("verdicts") or {}).items():
        print(f"  {key:34} {verdict}")
    if result.get("overall"):
        print(f"  {'overall':34} {result['overall']}")
    for k, v in (result.get("detail") or {}).items():
        if isinstance(v, str):
            print(f"    {k}: {v[:80]}")
    return result


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--audit-db", default="audit.db")
    ap.add_argument("--anchor-repo", default="anchor-repo")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    run(a.audit_db, a.anchor_repo, a.json)

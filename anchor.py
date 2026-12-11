"""Anchor the audit chain head into an external git repository.

The internal chain proves the records it holds are consistent. It cannot prove
that no record was dropped, because whoever can rewrite the store can rewrite
the chain too. Anchoring the head into a repo the bot only appends to is what
turns "internally consistent" into "checkable by someone else".

One repository holds both anchor kinds. The shipped manager numbers head anchors
and policy-commit anchors independently while both write
`anchors/<tenant>/epoch-N.json`, so a shared namespace would let one kind
overwrite the other. Policy commits therefore start at epoch 1000, and the gap
between the ranges is deliberate.

Usage:
    python3 anchor.py [--audit-db audit.db] [--anchor-repo anchor-repo]
"""

import argparse
import os
import subprocess
import sys

from custos.custody import AnchorManager, GitAnchorSink

from custos_gate import TENANT_ID, CustosGate

DEFAULT_REPO = "anchor-repo"
POLICY_EPOCH_BASE = 1000

README = """# paper bot anchors

Append-only anchor log for the paper bot's CUSTOS audit chain.

One file per anchored epoch at `anchors/<tenant>/epoch-N.json`. Each record
carries `chain_length`, `head_hash`, `prev_anchor_hash` and its own
`anchor_hash`, so the anchors form a chain of their own.

Two kinds of record live here. Epochs 1 through 999 are **head anchors**: the
length and head hash of the audit chain at a moment in time. Epochs from 1000 up
are **policy commits**: the digest of the policy set that the audit records cite.
The ranges are separate because the writing library numbers the two kinds
independently while giving both the same filename pattern.

This repository holds chain heads and policy digests only. It does not hold the
audit records, so a reader can check that the store they hold is the store that
was anchored, and cannot read the decisions from here.

Verification lives in the companion repository, `custos-paperbot`, in
`verify_external.py`.
"""


def ensure_repo(path):
    """Create the anchor repo if it is not one yet."""
    if not os.path.isdir(os.path.join(path, ".git")):
        os.makedirs(path, exist_ok=True)
        subprocess.run(["git", "init", "-q", "-b", "main", path], check=True)
        with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as fh:
            fh.write(README)
        subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
        subprocess.run(
            ["git", "-c", "user.name=custos-custody",
             "-c", "user.email=custody@custos.invalid",
             "commit", "-q", "-m", "anchor repo: initial commit"],
            cwd=path, check=True,
        )
    return path


def _seed_head(manager, sink):
    """Resume head epoch numbering from the last committed head anchor."""
    heads = [a for a in sink.load_anchors() if a.get("kind") != "policy_commit"]
    if heads:
        last = max(heads, key=lambda d: int(d["epoch"]))
        st = manager._tenant_state(TENANT_ID)
        st["epoch"] = int(last["epoch"])
        st["length"] = int(last["chain_length"])
        st["anchor_hash"] = last["anchor_hash"]
        st["last_anchor_utc"] = last.get("anchored_at_utc")
    return len(heads)


def _seed_policy(manager, sink):
    """Resume policy epoch numbering inside the reserved range."""
    pols = [a for a in sink.load_anchors() if a.get("kind") == "policy_commit"]
    st = manager._policy_state.setdefault(
        f"policy::{TENANT_ID}", {"epoch": POLICY_EPOCH_BASE - 1, "anchor_hash": "0" * 64}
    )
    if pols:
        last = max(pols, key=lambda d: int(d["epoch"]))
        st["epoch"] = int(last["epoch"])
        st["anchor_hash"] = last["anchor_hash"]
    else:
        st["epoch"] = POLICY_EPOCH_BASE - 1
    return len(pols)


def anchor_once(audit_db="audit.db", anchor_repo=DEFAULT_REPO, verbose=True):
    ensure_repo(anchor_repo)

    gate = CustosGate(audit_db=audit_db)
    chain = gate.tm.get_strict(TENANT_ID).audit_chain

    sink = GitAnchorSink(anchor_repo)
    head_mgr = AnchorManager(
        [sink], lambda: {TENANT_ID: chain}, anchor_n=1, anchor_t=1.0
    )
    policy_mgr = AnchorManager(
        [sink], lambda: {TENANT_ID: chain}, anchor_n=1, anchor_t=1.0
    )
    n_head = _seed_head(head_mgr, sink)
    n_policy = _seed_policy(policy_mgr, sink)

    # Records cite a policy digest. Until that digest has its own anchor the
    # external re-walk reports the citations as unanchored (P6 contradiction).
    # The gate anchors it on first citation, so one evaluation is enough, and
    # only while no policy commit is anchored yet.
    if n_policy == 0:
        gate.set_custody(policy_mgr)
        gate.evaluate({"chain": "solana",
                       "mint": "So11111111111111111111111111111111111111112",
                       "usd": 1.0, "rugcheck_score": 1, "rugcheck_flags": []})

    head_mgr.anchor_due(force=True)

    length, head = chain.head()
    anchors = sink.load_anchors()
    heads = [a for a in anchors if a.get("kind") != "policy_commit"]
    if verbose:
        print(f"  chain length {length}  head {(head or '')[:16]}")
        print(f"  head anchors {n_head} -> {len(heads)}   "
              f"total anchors {len(anchors)}")
        if heads:
            last = max(heads, key=lambda d: int(d["epoch"]))
            print(f"    epoch {last['epoch']}  length {last['chain_length']}  "
                  f"head {last['head_hash'][:16]}  "
                  f"prev {last['prev_anchor_hash'][:16]}")
    return gate, chain, sink, anchors


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--audit-db", default="audit.db")
    ap.add_argument("--anchor-repo", default=DEFAULT_REPO)
    a = ap.parse_args()
    _, _, _, anchors = anchor_once(a.audit_db, a.anchor_repo)
    sys.exit(0 if anchors else 1)

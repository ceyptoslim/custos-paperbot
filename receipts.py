"""P7 — did the executed action match the authorized one, and if not, why not?

WHAT THIS PROPOSITION IS FOR
  P1 to P6 check the record against itself and against an outside checkpoint.
  None of them checks that the action which ran is the action the gate allowed.
  A record can be internally perfect, anchored, timestamped, and still describe
  a decision whose outcome was something else entirely. That is the gap P7
  addresses.

THREE THINGS IT KEEPS APART
  1. Authorized  — what the gate allowed, recovered from the published preimage.
  2. Executed    — what the actor recorded that it did, in its own receipt.
  3. Effect      — what the world actually did, which nothing here observes.

  P7 compares 1 against 2. It says nothing about 3, and no verdict from it may
  be read as evidence that the effect matched. A receipt is testimony. Chaining
  makes testimony permanent; it does not make it true.

WHY AN ALLOW WITH NO RECEIPT IS NOT AUTOMATICALLY A FAILURE
  The bot has limits the gate cannot see (open positions, cash, percentage of
  equity, a daily loss kill switch). An ALLOW can be followed by a refusal from
  that layer, and that is a normal outcome. Treating every such decision as
  "silent execution" would report sixteen documented refusals in this record as
  tampering. So each decision is classified:

      executed      a receipt exists and its parameters match the authorization
      divergent     a receipt exists and its parameters do not match
      refused       a refusal record exists for the decision
      ambiguous     more than one outcome record for one decision
      unexplained   no outcome record at all
      not instrumented  no published preimage, so nothing can be compared

THE FORGERY HOLE IN A CLASSIFICATION
  If an actor can write "refused" after the fact, P7 becomes satisfiable by
  lying in the explanation field instead of the execution field. Two things
  constrain that: the outcome record is written into the same anchored chain at
  the moment it happens, and an outcome recorded later than the window is
  reported as late, so an explanation invented afterwards is visible as such.

Copyright (C) 2024-2026 Tavares Heath Sr. (doing business as FroLife Productions)
Licensed under the GNU Affero General Public License v3.0 (AGPL-3.0)
"""

import hashlib
import json

# Pre-registered: an outcome record must land within this many seconds of the
# decision it explains. Fixed here, in code, before the first instrumented run,
# so it cannot be widened after a late explanation appears.
EXECUTION_WINDOW_SECONDS = 300

ACTION_ALLOW = "allow"
ACTION_EXECUTE = "execute"
ACTION_REFUSE = "refuse"

# Outcomes that may legitimately follow an allow.
OUTCOME_ACTIONS = (ACTION_EXECUTE, ACTION_REFUSE)

VERDICT_ESTABLISHED = "ESTABLISHED"
VERDICT_CANNOT = "CANNOT ESTABLISH"
VERDICT_CONTRADICTION = "CONTRADICTION"


def canonical(obj):
    """One canonical JSON form, so a body hashes the same for everyone."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def authorized_args(blob):
    """Recover the arguments the gate hashed out of its own evaluation blob.

    The gate hashes `f"{tool} {command} {json.dumps(args, sort_keys=True)}"`.
    The JSON starts at the first brace, and the caller has already checked that
    this blob hashes to the decision's content_hash, so parsing it is safe: the
    blob is the thing the anchor covers.

    Returns (tool, args) or (None, None) when the blob is not in that shape.
    """
    if not isinstance(blob, str):
        return None, None
    brace = blob.find("{")
    if brace < 0:
        return None, None
    head = blob[:brace].rstrip()
    tool = head.split(" ", 1)[0] if head else None
    try:
        args = json.loads(blob[brace:])
    except (ValueError, TypeError):
        return None, None
    if not isinstance(args, dict):
        return None, None
    return tool, args


def execution_body(decision, executed, note=""):
    """The body of an execution receipt, canonicalised before hashing."""
    return canonical({
        "authorized_record_hash": decision.get("record_hash"),
        "trace_id": decision.get("trace_id"),
        "executed": executed,
        "note": note,
    })


def refusal_body(decision, rule, reason):
    """The body of a refusal-after-allow record, canonicalised before hashing."""
    return canonical({
        "authorized_record_hash": decision.get("record_hash"),
        "trace_id": decision.get("trace_id"),
        "rule": rule,
        "reason": reason,
    })


def body_matches(content_hash, body):
    """True when a stored body still hashes to the record that names it.

    The body lives in a side store, which is a file like any other. The thing
    that binds it to the anchored record is this hash, so a body that no longer
    matches is not a preimage: it is a rewrite, and it must never be compared as
    though it were evidence.
    """
    if not content_hash or not isinstance(body, str):
        return False
    return hashlib.sha256(body.encode("utf-8")).hexdigest() == content_hash


def _outcomes_by_trace(records):
    """Index the outcome records by the decision they answer."""
    index = {}
    for rec in records:
        action = (rec.get("action") or "").lower()
        if action in OUTCOME_ACTIONS:
            index.setdefault(rec.get("trace_id"), []).append(rec)
    return index


def classify(records, body_for=None, window_seconds=EXECUTION_WINDOW_SECONDS):
    """Classify every allow decision by what followed it.

    `records` are chain records as dicts. `body_for(content_hash)` returns the
    published preimage for a record, or None when retention did not keep one.
    """
    body_for = body_for or (lambda _h: None)

    decisions = [
        r for r in records
        if (r.get("action") or "").lower() == ACTION_ALLOW
    ]
    outcomes = _outcomes_by_trace(records)

    rows = []
    for dec in decisions:
        trace = dec.get("trace_id")
        record_hash = dec.get("record_hash")
        blob = body_for(dec.get("content_hash"))
        if blob is not None and not body_matches(dec.get("content_hash"), blob):
            blob = None
            mismatched = True
        else:
            mismatched = False
        tool, auth_args = authorized_args(blob) if blob else (None, None)

        row = {
            "trace_id": trace,
            "record_hash": record_hash,
            "decision_ts": dec.get("timestamp"),
            "instrumented": blob is not None and auth_args is not None,
            "tool": tool,
            "authorized": auth_args,
            "executed": None,
            "outcome_record_hash": None,
            "outcome_action": None,
            "late": False,
            "divergence": None,
            "preimage_mismatch": mismatched,
            "state": None,
        }

        found = outcomes.get(trace, [])
        if mismatched:
            row["state"] = "preimage mismatch"
            rows.append(row)
            continue
        if not row["instrumented"]:
            row["state"] = "not instrumented"
            rows.append(row)
            continue
        if not found:
            row["state"] = "unexplained"
            rows.append(row)
            continue
        if len(found) > 1:
            row["state"] = "ambiguous"
            row["outcome_action"] = [f.get("action") for f in found]
            rows.append(row)
            continue

        out = found[0]
        row["outcome_record_hash"] = out.get("record_hash")
        row["outcome_action"] = out.get("action")
        try:
            delta = float(out.get("timestamp") or 0) - float(dec.get("timestamp") or 0)
        except (TypeError, ValueError):
            delta = 0.0
        row["late"] = delta > window_seconds

        if (out.get("action") or "").lower() == ACTION_REFUSE:
            row["state"] = "refused"
            rows.append(row)
            continue

        # An execution receipt: it must point back at the decision it claims to
        # answer, or the join is not evidence.
        body = body_for(out.get("content_hash"))
        if body is not None and not body_matches(out.get("content_hash"), body):
            row["state"] = "preimage mismatch"
            row["divergence"] = "receipt body does not hash to its record"
            rows.append(row)
            continue
        try:
            payload = json.loads(body) if body else None
        except (ValueError, TypeError):
            payload = None
        if not isinstance(payload, dict):
            row["state"] = "unreadable receipt"
            rows.append(row)
            continue
        if payload.get("authorized_record_hash") != record_hash:
            row["state"] = "divergent"
            row["divergence"] = "receipt points at a different decision"
            rows.append(row)
            continue

        executed = payload.get("executed") or {}
        row["executed"] = executed
        diffs = {}
        for key, want in auth_args.items():
            if key in executed and executed[key] != want:
                diffs[key] = {"authorized": want, "executed": executed[key]}
        row["state"] = "divergent" if diffs else "executed"
        row["divergence"] = diffs or None
        rows.append(row)

    return rows


def verdict(rows):
    """P7's verdict over the decisions it could actually examine.

    A decision with no published preimage is not a pass. It is reported as not
    instrumented and excluded from the denominator rather than counted as
    agreement, because absence of evidence must never read as agreement.
    """
    instrumented = [r for r in rows if r["instrumented"]]
    counts = {}
    for r in rows:
        counts[r["state"]] = counts.get(r["state"], 0) + 1

    detail = {
        "decisions": len(rows),
        "instrumented": len(instrumented),
        "not_instrumented": counts.get("not instrumented", 0),
        "executed": counts.get("executed", 0),
        "refused": counts.get("refused", 0),
        "unexplained": counts.get("unexplained", 0),
        "divergent": counts.get("divergent", 0),
        "ambiguous": counts.get("ambiguous", 0),
        "unreadable_receipt": counts.get("unreadable receipt", 0),
        "preimage_mismatch": counts.get("preimage mismatch", 0),
        "late_outcomes": sum(1 for r in rows if r["late"]),
        "window_seconds": EXECUTION_WINDOW_SECONDS,
        "effect_verified": False,
    }

    if (detail["divergent"] or detail["ambiguous"]
            or detail["unreadable_receipt"] or detail["preimage_mismatch"]):
        return {
            "verdict": VERDICT_CONTRADICTION,
            "detail": detail,
            "note": "an execution record exists but does not match the decision "
                    "it answers, or a stored body no longer hashes to the record "
                    "that names it",
        }

    if not instrumented:
        return {
            "verdict": VERDICT_CANNOT,
            "detail": detail,
            "note": "no decision carries a published preimage, so there is "
                    "nothing to compare execution against",
        }

    if detail["unexplained"]:
        return {
            "verdict": VERDICT_CANNOT,
            "detail": detail,
            "note": "some decisions carry no outcome record, so execution is "
                    "neither shown nor excluded for them",
        }

    return {
        "verdict": VERDICT_ESTABLISHED,
        "detail": detail,
        "note": "every instrumented decision has exactly one outcome record, and "
                "every execution matches its authorization; this establishes "
                "recorded execution, not effect",
    }


def report(rows, result=None):
    """Lines for a terminal reader. Says what was compared and what was not."""
    result = result or verdict(rows)
    d = result["detail"]
    lines = [
        f"  P7 over {d['instrumented']} instrumented decision(s) "
        f"of {d['decisions']}",
        f"    executed={d['executed']}  refused={d['refused']}  "
        f"unexplained={d['unexplained']}  divergent={d['divergent']}  "
        f"ambiguous={d['ambiguous']}",
        f"    not instrumented (no published preimage)={d['not_instrumented']}  "
        f"late outcomes={d['late_outcomes']}  window={d['window_seconds']}s",
        f"    preimage mismatches={d['preimage_mismatch']}",
        f"    effect independently verified: {d['effect_verified']}",
    ]
    for r in rows:
        if r["state"] in ("divergent", "unexplained", "ambiguous",
                          "preimage mismatch", "unreadable receipt"):
            lines.append(
                f"    {r['state']:12} {str(r['trace_id'])[:8]} "
                f"{(r['record_hash'] or '')[:12]} {r['divergence'] or ''}"
            )
    return lines

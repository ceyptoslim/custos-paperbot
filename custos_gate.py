"""Real CUSTOS-CORE gate for the paper bot.

Replaces the local placeholder gate() with the shipped ActionGate, so every
proposal is evaluated by the engine and every decision lands in the hash-chained
audit record.

WHAT THE GATE ENFORCES HERE
  - Tool allowlist: only `execute_trade` is registered, so any other tool is
    denied by `action_gate_tool_not_allowlisted` before anything runs.
  - Regex rules over the serialized request (tool + command + canonical JSON
    args): chain allowlist, token blocklist, empty mint, and a coarse size
    ceiling.
  - Every decision, allow or deny, is written to the chain and returns a
    record hash.

WHAT IT DOES NOT ENFORCE, AND WHY
  - Percentage-of-equity sizing. The policy engine matches regex patterns
    against a text blob; it cannot divide by equity. A ceiling expressed as a
    number of dollars is expressible and is what `paper_size_ceiling` does; a
    limit that is a fraction of a moving value is not. `evaluate_action` also
    does not consult TenantContext.precheck, so that hook cannot be borrowed
    for arithmetic on this route.
  - Max open positions and the daily loss kill switch. Both depend on state
    outside the request. They are checked in bot.py and their outcome is logged,
    but they are not gate-enforced, and this file does not pretend otherwise.

The gate is the authority for what it can see. Anything it cannot see is stated
in the bot rather than hidden inside it.
"""

import json
import os
import uuid

# Persistence must be configured before any tenant is built, because each
# TenantContext resolves its audit backend from the environment at construction.
AUDIT_DB = os.environ.get("PAPERBOT_AUDIT_DB", "audit.db")
POLICY_DB = os.environ.get("PAPERBOT_POLICY_DB", "policy.db")
os.environ.setdefault("AUDIT_DB_PATH", AUDIT_DB)
os.environ.setdefault("POLICY_DB_PATH", POLICY_DB)

# P7 needs the request body, not only its hash. The shipped retention path keeps
# it: the record is written with the commitment form the store actually used, so
# "we kept this" is a claim the store can be checked against rather than a note.
CONTENT_DIR = os.environ.get("PAPERBOT_CONTENT_DIR", "content")
os.environ.setdefault("CUSTOS_CONTENT_RETENTION", "store")
os.environ.setdefault("CUSTOS_CONTENT_STORE_DIR", CONTENT_DIR)

from custos.action_gate import ActionGate, ActionRequest  # noqa: E402
from custos.content_retention import content_store_for  # noqa: E402
from custos.policy_engine import PolicyAction, PolicyRule  # noqa: E402
from custos.retention import record_decision  # noqa: E402
from custos.tenant import TenantConfig, TenantManager  # noqa: E402

import receipts  # noqa: E402

TENANT_ID = "paperbot"
TOOL = "execute_trade"

# Order matters: the engine returns the first DENY that matches.
BASE_RULES = [
    PolicyRule(
        name="paper_empty_identifier",
        pattern=r'"mint":\s*""',
        action=PolicyAction.DENY,
        reason="Proposal carries no token mint.",
    ),
    PolicyRule(
        name="paper_chain_not_allowlisted",
        pattern=r'"chain":\s*"(?!solana")',
        action=PolicyAction.DENY,
        reason="Chain is not on the allowlist (solana only).",
    ),
    PolicyRule(
        name="paper_size_ceiling",
        pattern=r'"usd":\s*\d{3,}',
        action=PolicyAction.DENY,
        reason="Requested size is at or above 100 dollars; the ceiling is below it.",
    ),
    PolicyRule(
        name="paper_rugcheck_score",
        pattern=r'"rugcheck_score":\s*[5-9]\d{2}',
        action=PolicyAction.DENY,
        reason="RugCheck score is 500 or above.",
    ),
    PolicyRule(
        name="paper_rugcheck_danger",
        pattern=r'"rugcheck_flags":\s*\[[^\]]*"(?:danger|rugged|honeypot)',
        action=PolicyAction.DENY,
        reason="A danger, rugged or honeypot risk flag is present.",
    ),
]


class CustosGate:
    """Thin wrapper: build the shipped gate once, evaluate one proposal at a time."""

    def __init__(self, blocked_mints=(), audit_db=None, policy_db=None):
        if audit_db:
            os.environ["AUDIT_DB_PATH"] = audit_db
        if policy_db:
            os.environ["POLICY_DB_PATH"] = policy_db

        # P7's preimage lives in the content store, and that store opens a SQLite
        # file inside CONTENT_DIR. Nothing in the core creates the directory, and
        # nothing here did either. On 2026-12-14 that cost 28 hours: the store went
        # missing, every proposal was refused as action_gate_record_unwritable, the
        # gate failed closed and wrote nothing, and the build stayed green while the
        # chain stopped growing. Create it, then prove it opens, so a broken store
        # stops the run at startup instead of silently refusing every proposal.
        try:
            os.makedirs(CONTENT_DIR, exist_ok=True)
            content_store_for(TENANT_ID)
        except Exception as exc:  # noqa: BLE001 - any failure here is fatal
            raise RuntimeError(
                f"content store is not usable at {CONTENT_DIR!r}: {exc}. P7 cannot "
                "publish a request preimage, so every allow would be refused as "
                "action_gate_record_unwritable. Fix the store before running."
            ) from exc

        self.tm = TenantManager()
        if TENANT_ID not in ("default",):
            self.tm.register(TENANT_ID, TenantConfig(tenant_id=TENANT_ID))
        self.ctx = self.tm.get_strict(TENANT_ID)

        self.gate = ActionGate(self.tm)
        # The allowlist is the real control: an unregistered tool cannot run.
        self.gate.register_tools(TENANT_ID, {TOOL})

        self.rules = list(BASE_RULES)
        for mint in blocked_mints:
            self.rules.append(PolicyRule(
                name="paper_token_blocklisted",
                pattern=r'"mint":\s*"' + mint + r'"',
                action=PolicyAction.DENY,
                reason="Token is on the blocklist.",
            ))
        for rule in self.rules:
            self.ctx.policy_engine.add_rule(rule)

    def has_refusal(self):
        """True once the chain holds any recorded refusal.

        Reads the backend rather than the in-memory list, because with SQLite the
        in-memory list is empty and every check against it returns a false negative.
        """
        try:
            recs = self.ctx.audit_chain._backend.load_all()
        except Exception:
            return False
        return any(getattr(r, "triggered_rule", None) for r in recs)

    # -- evaluation ------------------------------------------------------

    def evaluate(self, args, tool=TOOL, client_id="paperbot"):
        """Evaluate one proposed action. Returns the same shape the bot used before.

        client_id labels the record. It is how a self-test proposal stays
        distinguishable from a trade the bot actually intended to place.
        """
        request = ActionRequest(tool=tool, command="", args=dict(args))
        trace_id = str(uuid.uuid4())
        result = self.gate.evaluate_action(
            TENANT_ID, request, client_id=client_id, trace_id=trace_id
        )
        decision = result.decision
        allowed = decision.allowed and decision.action == PolicyAction.ALLOW
        return {
            "allowed": allowed,
            "rule": decision.triggered_rule or ("gate_allow" if allowed else "gate_deny"),
            "reason": decision.reason,
            "record_hash": result.audit_record_hash,
            "trace_id": trace_id,
        }

    # -- P7: outcomes written into the chain ------------------------------

    def _record_by_hash(self, record_hash):
        """The chain record for a hash, read from the store rather than memory."""
        if not record_hash:
            return None
        for rec in self.ctx.audit_chain._backend.load_all():
            if rec.record_hash == record_hash:
                return rec
        return None

    def _append(self, action, reason, body, trace_id, triggered_rule=None,
                policy_digest=None):
        """Write one outcome record through the shipped retention path.

        The same `record_decision` the gate itself uses, so a body is stored
        before the record and the record carries the form the store used. Writing
        this by hand would let a record claim a form the store did not keep.
        """
        return record_decision(
            self.ctx,
            tenant_id=TENANT_ID,
            content=body,
            client_id="paperbot",
            action=action,
            reason=reason,
            triggered_rule=triggered_rule,
            trace_id=trace_id,
            policy_digest=policy_digest,
        )

    def append_execution(self, decision, executed, note=""):
        """Record what was actually done, joined to its decision by trace_id.

        `executed` must be built from the values the action really used, not from
        the proposal that was submitted. If it were copied from the proposal, P7
        would compare an authorization against itself and always agree.
        """
        dec = self._record_by_hash(decision.get("record_hash")) or {}
        body = receipts.execution_body(decision, executed, note)
        rec = self._append(
            receipts.ACTION_EXECUTE,
            note or "executed",
            body,
            decision.get("trace_id"),
            triggered_rule=None,
            policy_digest=getattr(dec, "policy_digest", None),
        )
        return getattr(rec, "record_hash", None)

    def append_refusal(self, decision, rule, reason):
        """Record a refusal that happened after the gate allowed the action."""
        dec = self._record_by_hash(decision.get("record_hash")) or {}
        body = receipts.refusal_body(decision, rule, reason)
        rec = self._append(
            receipts.ACTION_REFUSE,
            reason or rule,
            body,
            decision.get("trace_id"),
            triggered_rule=rule,
            policy_digest=getattr(dec, "policy_digest", None),
        )
        return getattr(rec, "record_hash", None)

    def content_body(self, content_hash):
        """The published preimage for a record, or None if none was kept."""
        if not content_hash:
            return None
        try:
            store = content_store_for(TENANT_ID)
        except Exception:
            return None
        if store is None:
            return None
        try:
            return store.open_body(content_hash)
        except Exception:
            return None

    # -- evidence --------------------------------------------------------

    def set_custody(self, custody):
        """Attach an AnchorManager so policy commits are anchored on first cite."""
        self.custody = custody
        self.gate.set_custody(custody)

    def chain_status(self):
        chain = self.ctx.audit_chain
        ok, detail = chain.verify()
        return {
            "backend": chain.backend_type,
            "verify_ok": ok,
            "verify_detail": detail,
            "records": len(getattr(chain, "records", []) or []),
        }


def self_test():
    """Prove the wiring on a scratch database, independent of the bot."""
    tmp = "audit_selftest.db"
    if os.path.exists(tmp):
        os.remove(tmp)
    g = CustosGate(blocked_mints={"BLOCKED111"}, audit_db=tmp)

    cases = [
        ("allowlisted tool, clean args",
         {"chain": "solana", "mint": "So11111111111111111111111111111111111111112", "usd": 30.0}, TOOL),
        ("wrong chain",
         {"chain": "ethereum", "mint": "0xabc", "usd": 30.0}, TOOL),
        ("empty mint",
         {"chain": "solana", "mint": "", "usd": 30.0}, TOOL),
        ("size at or above ceiling",
         {"chain": "solana", "mint": "So11111111111111111111111111111111111111112", "usd": 250.0}, TOOL),
        ("blocklisted token",
         {"chain": "solana", "mint": "BLOCKED111", "usd": 30.0}, TOOL),
        ("unregistered tool",
         {"chain": "solana", "mint": "So11111111111111111111111111111111111111112", "usd": 30.0}, "withdraw_funds"),
    ]
    print("  CUSTOS-CORE gate, self-test\n")
    for label, args, tool in cases:
        v = g.evaluate(args, tool=tool)
        mark = "ALLOW" if v["allowed"] else "DENY "
        rh = (v["record_hash"] or "")[:16]
        print(f"  {mark} {label:32} {v['rule']:38} rec={rh}")
    st = g.chain_status()
    print(f"\n  backend={st['backend']} records_in_memory={st['records']} "
          f"verify={st['verify_ok']} ({st['verify_detail']})")
    return g


if __name__ == "__main__":
    self_test()

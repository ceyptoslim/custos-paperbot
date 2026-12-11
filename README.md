# Paper bot

A Solana token scanner that **simulates** trades against a fake $300 balance. It
places no orders, holds no keys, and touches no wallet.

Every proposed entry is evaluated by the shipped **CUSTOS-CORE** `ActionGate` before it
is "executed", and every decision, allow or deny, returns a hash-chained audit record.

## Check it yourself in about a minute

The claim this repository makes is narrow and testable: every entry was evaluated
by a gate before execution, and the record of those decisions cannot be quietly
edited or trimmed. The second half is the part worth checking, so it is checked
against a log held in another repository.

```bash
git clone https://github.com/ceyptoslim/custos-paperbot
git clone https://github.com/ceyptoslim/custos-paperbot-anchors
cd custos-paperbot
pip install git+https://github.com/ceyptoslim/CUSTOS-CORE.git
python3 verify_external.py --anchor-repo ../custos-paperbot-anchors
```

A clean store reports six propositions ESTABLISHED. Then break it on purpose.
On a copy, delete the newest record:

```bash
cp audit.db /tmp/broken.db
python3 -c "
import sqlite3
c = sqlite3.connect('/tmp/broken.db')
c.execute('delete from audit_records where id = (select max(id) from audit_records)')
c.commit()"
python3 verify_external.py --audit-db /tmp/broken.db --anchor-repo ../custos-paperbot-anchors
```

P1 stays ESTABLISHED, because what is left is internally consistent, and P2 and
P4 turn to CONTRADICTION with "chain_length N outside store length N-1 (truncated
or forged)". Editing a record in place turns P1 to CONTRADICTION instead. That
difference is the only reason to keep an anchor at all.

## The gate is the real one

`custos_gate.py` builds `TenantManager` → `TenantConfig` → `ActionGate`, registers the
single tool `execute_trade`, and adds policy rules to the tenant's engine. Each
proposal is evaluated with `gate.evaluate_action(tenant, ActionRequest(tool, "", args))`
and the returned `audit_record_hash` is stored on the position and in the log.

Install it first:

```bash
pip install custos-core          # or: pip install -e ./custos-src
```

### What the gate enforces

| Rule | Refuses when |
|---|---|
| `action_gate_tool_not_allowlisted` | the tool is not `execute_trade` |
| `paper_empty_identifier` | the request carries no token mint |
| `paper_chain_not_allowlisted` | the chain is not `solana` |
| `paper_size_ceiling` | requested size is 100 USD or more |
| `paper_rugcheck_score` | RugCheck score is 500 or above |
| `paper_rugcheck_danger` | a danger, rugged or honeypot flag is present |
| `paper_token_blocklisted` | the mint is on the blocklist |

### What the gate does not enforce, and why

The policy engine matches **regex patterns against a text blob** (tool, command and
canonical JSON arguments). That makes it good at shape rules and blind to arithmetic.
`evaluate_action` also does not consult `TenantContext.precheck`, so that hook cannot
be borrowed for numeric logic on this route.

So these three are checked in `state_check()` **after** the gate allows the action, and
a refusal is logged as `state_deny`, never as a gate rule:

- percent-of-equity sizing (needs current equity)
- maximum open positions (needs position count)
- the daily loss kill switch (needs the day's running loss)

That split is deliberate. A record that showed the gate refusing something the gate
never saw would be worse than no record.

## What it actually does

1. **Scan** — pulls newly profiled Solana tokens from DexScreener's public endpoint,
   then prices them and keeps the ones with at least $30k liquidity and $50k of
   24-hour volume.
2. **Rug check** — asks RugCheck for each candidate's report and blocks on a high
   score or a danger flag.
3. **Size** — 10% of equity per position, capped by available cash.
4. **Gate** — the proposed trade must pass every rule below, or it is refused and
   the refusal is logged with its rule name.
5. **Execute (simulated)** — enters at the live price plus a fixed 2% slippage.
6. **Manage** — marks open positions from live prices each cycle and exits on
   +30% take profit, -15% stop loss, or a 2-hour maximum hold.
7. **Log** — every scan, refusal, entry and exit is written to `state.json`.

## Run it

```bash
python3 bot.py --once --state state.json --verbose   # one cycle
python3 show_chain.py audit.db                       # the decisions, and a verify
```

The bot itself needs only the standard library; the gate needs `custos-core`.

## Run it on a schedule, from a phone

1. Create a repository and upload `bot.py` and `index.html` to the root.
2. Create `.github/workflows/bot.yml` using "Create new file" and typing the full
   path, which creates the folders for you.
3. Open **Actions**, select **paper-bot**, then **Run workflow** once.
4. Turn on **Settings → Pages → Deploy from a branch → main / root** to see the
   dashboard at `https://<you>.github.io/<repo>/`.
5. The workflow then runs every 15 minutes and commits `state.json`.

GitHub's scheduler is best-effort and can run late; a late run is harmless because
positions are re-marked from live prices on every cycle.

## Anchoring: why the chain alone is not enough

The audit chain proves the records it holds are consistent with each other. It
cannot prove that no record was removed, because whoever can rewrite the store
can rewrite the chain around the gap. `anchor.py` closes that by committing each
chain head into a separate git repository the bot only appends to, and
`verify_external.py` re-walks the store against that log.

Two anchor logs live in two repositories, because the shipped `AnchorManager`
numbers head anchors and policy-commit anchors independently while both write
`anchors/<tenant>/epoch-N.json`. Sharing one repository lets one kind overwrite
the other, which is how this was found.

    python3 anchor.py            # commit the current head as a new epoch
    python3 verify_external.py   # re-walk the store against the anchor log

Six propositions are reported separately and never collapsed:

| | question |
|---|---|
| P1 | are the records internally consistent, recomputed from the copy? |
| P2 | does every anchored head match the recomputed hash at that length? |
| P3 | is the anchor chain itself intact (epochs, prev links)? |
| P4 | does the store look complete against the anchors (truncation)? |
| P5 | is the anchored policy commit intact? |
| P6 | does every cited policy digest have an anchor? |

Measured on this build. A clean store reports all six ESTABLISHED. Deleting the
newest record leaves P1 ESTABLISHED and turns P2 and P4 to CONTRADICTION, with
"chain_length 12 outside store length 11 (truncated or forged)". Editing a
record in place turns P1 to CONTRADICTION. That difference is the only reason to
keep an anchor at all.

Honest boundary: the anchor repositories sit under the same account as the bot,
so this defends against a rewrite of the store, not against the account owner.
Moving the anchor log to an account that cannot write the bot is the stronger
arrangement and is not done here.

## What this does not show

- Fills are simulated at the last traded price plus a fixed slippage assumption,
  not against an order book. Real fills on thin tokens are worse, sometimes much
  worse.
- Nothing here has been run against real capital, and no result from it should be
  read as evidence that a real strategy would work.
- The gate is real and its chain is hash-linked, but the chain is a local SQLite file
  in this repository. Nothing anchors it externally, so a reader can verify internal
  consistency and cannot verify that no record was dropped. Anchoring the chain head
  is a separate piece of work, and until it exists this is evidence of what the gate
  decided, not proof that the log is complete.
- Public endpoints change without notice. If a field is renamed, the scan step
  will drop candidates rather than fail loudly.

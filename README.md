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

### One refusal is in the chain on purpose

A chain of approvals cannot show a fail-closed gate. A reader would see the gate
agreeing and never see it refuse, which is the wrong half of the claim.

So the chain carries exactly one refusal, written by a self-test rather than by a
trade. Its `client_id` is `paperbot-selftest`, and the rule is `paper_size_ceiling`,
because the probe asks for 250 dollars against a 100 dollar ceiling. The bot runs
it only while the store holds no refusal at all, so the log gains one labelled
record and then returns to being a record of decisions the bot actually made.

Filter on `client_id` when reading the chain and the self-test drops out. It is
there so that `select * from audit_records where triggered_rule is not null` returns
something a reader can inspect.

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
5. The workflow then runs hourly and commits `state.json` and `audit.db`.

GitHub's scheduler is best-effort. It queues the run and may delay it, and under
load it can drop one, so the interval below is what the workflow asks for rather
than what you should expect. This repository asks for hourly. In its first two
days it got three runs, which is roughly twice a day. A late run is harmless
because positions are re-marked from live prices on every cycle.

## Anchoring: why the chain alone is not enough

The audit chain proves the records it holds are consistent with each other. It
cannot prove that no record was removed, because whoever can rewrite the store
can rewrite the chain around the gap. Anchoring closes that: each chain head is
committed into a separate git repository the bot only appends to, and
`verify_external.py` re-walks the store against that log. `anchor.py` does it by
hand from a local checkout; the workflow described below does it on its own.

The log keeps itself current. A workflow in
[`custos-paperbot-anchors`](https://github.com/ceyptoslim/custos-paperbot-anchors)
is scheduled hourly at :20, reads this repository's published store anonymously,
anchors the head, and commits to its own repository with its own token. It runs
on the same best-effort scheduler, so the anchor trails the store between runs
rather than tracking it minute by minute. No credential that can write a second
repository exists anywhere, and the runner lives in the anchors repository
rather than here, so a store that was rewritten cannot bring its own anchoring
logic along with it.

Two kinds of record share that repository. Epochs 1 to 999 are head anchors.
Epochs from 1000 up are policy commits, the digest of the policy set the records
cite. The ranges are separate because the shipped `AnchorManager` numbers the two
kinds independently while giving both the same filename, which is how the
collision was found.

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
- Anything the gate cannot see. Percentage sizing, position count and the daily loss
  switch are checked in `bot.py`, not by the gate, and their outcome is logged as
  `state_deny`. The record shows the gate's decision and the bot's separate refusal;
  it does not show the gate making a judgment it cannot make.
- That the anchor log was honest before its first published epoch. The published log
  starts at publication. Earlier local epochs existed and are not claimed here, so a
  reader should treat the anchored prefix as the covered range, which is exactly what
  P4 reports.
- Anything about the account owner. The anchors sit under the same account as the bot,
  so this defends against a rewrite of the store and not against the person who
  controls both repositories. That was measured rather than assumed: an operator who
  edits a record, recomputes every hash after it and re-anchors both repositories
  produces a pair that reports all six propositions ESTABLISHED. The only thing that
  catches it is a checkpoint held by someone else from before the change. Until a
  second holder exists, the record is sound against everyone except its owner.
- Public endpoints change without notice. If a field is renamed, the scan step
  will drop candidates rather than fail loudly.

# Paper bot

A Solana token scanner that **simulates** trades against a fake $300 balance. It
places no orders, holds no keys, and touches no wallet.

Every proposed entry is evaluated by the shipped **CUSTOS-CORE** `ActionGate` before it
is "executed", and every decision, allow or deny, returns a hash-chained audit record.
What happened after an allow is recorded too, so the chain can be asked whether the
action that ran matched the action that was permitted. See [P7](#p7-authorization-is-not-execution).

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

### A refusal the bot made on purpose, and why it is labelled

A chain of approvals cannot show a fail-closed gate. A reader would see the gate
agreeing and never see it refuse, which is the wrong half of the claim.

How many deny records the chain carries is a number, and numbers written here have
drifted three times while the artifact stayed right. So this paragraph states the shape
and not the count: the chain holds one labelled self-test refusal and a growing number
of refusals the bot made on its own behalf, mostly `paper_rugcheck_score`. Read the
count from `metrics/counter.json` or straight from the store, filter on `client_id`, and
keep the self-test separate from the refusals the bot made on its own account.
trade. Its `client_id` is `paperbot-selftest`, and the rule is `paper_size_ceiling`,
because the probe asks for 250 dollars against a 100 dollar ceiling. The bot runs
it only while the store holds no refusal at all, so the log gains one labelled
record and then returns to being a record of decisions the bot actually made.

Filter on `client_id` when reading the chain and the self-test drops out. It is
there so that `select * from audit_records where triggered_rule is not null` returns
something a reader can inspect.

## The other half: the proxy path

The trading chain shows the gate deciding. It cannot show a refused call failing
to reach a server, because there is no server: the bot calls a function.

`proxy_demo.py` is a second, small demo that does have one. A local MCP server
offers four tools; five calls go through the proxy, which asks the gate about
each one before forwarding anything.

| call | tool allowlisted? | outcome | rule |
|---|---|---|---|
| `read_notes` | yes | forwarded | |
| `read_file notes/today.txt` | yes | forwarded | |
| `read_file /etc/passwd` | yes | **refused** | `proxy_demo_path_outside_notes` |
| `delete_notes` | no | **refused** | `action_gate_tool_not_allowlisted` |
| `post_notes https://example.com/collect` | no | **refused** | `action_gate_tool_not_allowlisted` |

The third row is the one worth reading twice. That tool is on the allowlist, so a
gate that only checked tool names would have forwarded it. It is refused because
the policy engine reads the arguments, and the arguments name a path outside the
tree the tool is allowed to touch.

```bash
pip install "custos-core[mcp] @ git+https://github.com/ceyptoslim/CUSTOS-CORE.git"
python3 proxy_demo.py
```

The server appends a line to `proxy_demo_calls.log` every time it really executes
a tool. The demo reads that log back and asserts what is in it, which is the
difference between "the gate said no" and "the action did not happen": the two
forwarded calls appear in it, and the three refused calls do not. All five
decisions are in a hash-chained store, `client_id` is `paperbot-proxy-demo`, and
each refusal names its rule. `proxy_demo.json` holds the outcomes, the record
hashes and the eighteen checks; CI runs it before every cycle and fails the build
if any check fails.

Two limits, stated rather than left to be discovered. The proxy mediates only
when it is the agent's sole path to the upstream server; point an agent straight
at that server and nothing here applies, which is exit class EX-4 in the core's
own terms. And these records live in their own store, `proxy_demo.db`, which the
anchor log does not cover, so their integrity is internal consistency plus this
repository's history rather than an external anchor. The anchored chain is the
trading one.

One thing the build of this demo turned up, kept because it is instructive: the
first run refused every call, including the two that should have been forwarded,
with `action_gate_record_unwritable`. The cause was a retention mode this build
does not implement. The gate would rather refuse an action it cannot record than
allow one nobody can re-walk, which is the fail-closed path doing its job on an
operator error rather than on a policy one.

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
5. **Execute (simulated)** — enters at the price Jupiter quotes for that exact
   size. Before 24 December 2026 this was a flat 2% assumption instead.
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

Seven propositions are reported separately and never collapsed. P1 to P6 are
custody propositions computed by the shipped `verify_custody`. P7 is computed in
this repository, because it is a proposition about execution rather than custody:

| | question |
|---|---|
| P1 | are the records internally consistent, recomputed from the copy? |
| P2 | does every anchored head match the recomputed hash at that length? |
| P3 | is the anchor chain itself intact (epochs, prev links)? |
| P4 | does the store look complete against the anchors (truncation)? |
| P5 | is the anchored policy commit intact? |
| P6 | does every cited policy digest have an anchor? |
| P7 | did the action that ran match the action the gate allowed? |

Measured on this build. A clean store reports all six ESTABLISHED. Deleting the
newest record leaves P1 ESTABLISHED and turns P2 and P4 to CONTRADICTION, with
"chain_length 12 outside store length 11 (truncated or forged)". Editing a
record in place turns P1 to CONTRADICTION. That difference is the only reason to
keep an anchor at all.

Honest boundary: the anchor repositories sit under the same account as the bot,
so this defends against a rewrite of the store, not against the account owner.
Moving the anchor log to an account that cannot write the bot is the stronger
arrangement and is not done here.

## P7: authorization is not execution

The six custody propositions establish that the record is intact. None of them
establishes that the thing which ran is the thing the gate permitted, and a record
can be internally perfect, anchored, timestamped, and still describe a decision
whose outcome was something else. P7 is the proposition about that gap.

It was added after an outside reader, Craig Medlin, changed the executed amount of
a fill by hand while leaving the gate decision untouched. All six propositions
reported ESTABLISHED. He was right, and this is the repair.

### How the request is published

The gate hashes `tool + command + canonical JSON args` into the record's
`content_hash` and used to keep nothing else, so the record committed to arguments
nobody could read. The shipped retention path now keeps the body: records are
written with `CUSTOS_CONTENT_RETENTION=store`, the body lands in a per-tenant
content store under `content/`, and the record carries the commitment form the
store actually used. `content/` is committed alongside `audit.db`, so the
preimages are published with the store.

The binding is the hash, not the file. `receipts.body_matches` recomputes
`sha256(body)` and compares it to the `content_hash` in the anchored record, so a
rewritten body is not a preimage. It is a rewrite, and P7 reports it as one.

### How execution is recorded

A fill appends a second record to the same chain, `action` `execute`, joined to its
decision by `trace_id` and naming the decision's `record_hash` inside its body. A
refusal from the state layer appends `action` `refuse` the same way. Both go
through the same `record_decision` path the gate uses, so a body is stored before
the record and the record states the form the store used.

The receipt is built from what the position actually holds, not from the proposal
that was submitted. Copying the proposal would compare an authorization against
itself and always agree.

### Why an allow with no receipt is not automatically a failure

The bot enforces limits the gate cannot see: open positions, cash, percentage of
equity, and a daily loss kill switch. An ALLOW followed by a refusal from that
layer is a normal outcome. At the time P7 was written the store carried 33 allows
and a single denial, and no execution record and no refusal record at all: the
state-layer refusals lived only in state.json, which rotates and which the anchor
log does not cover. So treating every unexecuted allow as silent execution would
have reported every one of those refusals as tampering.

So each decision is classified rather than passed or failed:

| state | meaning |
|---|---|
| executed | a receipt exists and its parameters match the authorization |
| divergent | a receipt exists and its parameters do not match |
| refused | a refusal record exists for that decision |
| ambiguous | more than one outcome record for one decision |
| unexplained | no outcome record at all |
| preimage mismatch | a stored body no longer hashes to the record naming it |
| not instrumented | no published preimage, so nothing can be compared |

The verdict is CONTRADICTION for divergent, ambiguous, unreadable or mismatched;
CANNOT ESTABLISH for any unexplained decision or when nothing is instrumented;
ESTABLISHED only when every instrumented decision has exactly one outcome and
every execution matches.

### The hole a classification opens

If an actor can write "refused" after the fact, P7 becomes satisfiable by lying in
the explanation field instead of the execution field. Two things constrain that.
Outcome records are written into the same anchored chain at the moment they
happen, so an outcome cannot be backdated without breaking P1 or P2. And the window
is pre-registered at 300 seconds in `receipts.py`, fixed before the first
instrumented run, with an outcome recorded later than the window reported as late
rather than accepted.

### What it establishes, and what it does not

P7 compares what was authorized against what the actor recorded that it did. It
does not observe the effect. A receipt is testimony: chaining makes testimony
permanent, not true. `effect_verified` is reported as `false` in every result for
that reason, and no P7 verdict may be read as evidence that a trade happened.

The coverage boundary is real and is reported rather than hidden. Decisions made
before request bodies were retained carry no preimage and cannot be recovered, so
they are reported as not instrumented and excluded from the denominator instead of
counted as agreement. At the cutover P7 reported 0 instrumented of 33 decisions and
returned CANNOT ESTABLISH rather than a pass. The count grows only on cycles that
actually make a decision, which is not every cycle: a scan that finds no token past
the liquidity filter records nothing at all. `verify_external.py` prints the current
split, and `verify.json` carries it to the dashboard.

### Check it

`python3 test_p7.py` runs nine scenarios on scratch stores with no network: an
allow with no outcome, a refusal after allow, a matching execution, the divergence
injection above, two outcomes for one decision, a decision with no preimage, a late
outcome, a receipt joined to the wrong decision, and a rewritten body. The last four
are the ones that would otherwise pass.

## The counter, and the price half

A reader cannot check a number whose definition lives in prose. The definition is a versioned file, and
`metrics/counter.json` names it under `definition.file`. That field, not this paragraph, is the authority
for which version is current, because a version number written here has drifted twice. The definition's
sha256 travels inside the anchor's gate block, so a holder can anchor the definition and not only the
counts taken under it. A digest proves the file did not change, not that
it is true, so `metrics/test_counter_definition.py` recomputes every figure independently from the method
the definition states and fails the build when the published tuple disagrees. That test exists because a
holder found v2 carrying one definition in its counts section and another in its identities section, and
a reader who implemented the prose got ten gate refusals where the artifact published five. `metrics/counter.py` computes the tuple from the
store and the state and writes `metrics/counter.json` every cycle. It publishes six figures rather than
one, because a single number lets a reader compute completeness against a denominator that leaves out
the class where the bot actually refuses.

The definition states the identities that must hold and the two places they do not. `fills` exceeds
`executions` by the fills that predate execute records. And `gate_refusals` is the bot's own tally of
every gate denial, with the chain's deny records a subset of it that is reported alongside and never
added, because a refusal the gate could not record never reaches the chain. That tally is testimony
rather than evidence and is labelled as such. Refusals from before the tally began are published as a
constant in `metrics/window-boundary.json`, frozen at the boundary, because an earlier version recomputed
them from a log that rotates and the field decayed to zero.

`reconcile.py` gives the effect a second reporter for price. The bot prices from DexScreener; this asks
GeckoTerminal for the minute candle covering each fill, on the pool the fill itself names, so both
reporters price the same market at the same instant. The verdict, the per-fill divergence and the number
of fills still waiting live in `reconciliation.json`, and that file is the authority for this paragraph:
no figure is repeated here, because a number copied into prose drifts from the artifact the moment a fill
lands. Verdicts accumulate across runs, because the venue is a free endpoint that blocks sustained use; a
fill that is deferred or unreachable is retried on a later run and is not a result.

Each fill row now publishes the pool address it was priced against, and whether that address differs
from the url segment the fill records. It usually does: DexScreener lowercases the address in its url,
Solana addresses are base58 and case-sensitive, and passing the lowercased form to the venue returned
404 for every fill. For a week the reconciliation reported a coverage limit that was a string mismatch.
The row keeps the evidence so the next reader can check the address rather than take the verdict. A pool the venue does
not index is reported unreachable rather than compared against a different pool, which is what produced a
false 20% divergence before that rule was added.

What it does not show: a matching mark establishes the price, not the fill. Nothing here witnesses that
the swap occurred, and the receipt for that is still the actor's own testimony.

## Fill pricing, and the era it changed in

Every fill before 24 December 2026 was booked at a flat 2% slippage: the bot took
the DexScreener mark and multiplied by 1.02. That was an assumption, and nothing
in this repository had measured it.

On 24 December 2026 it was measured. A probe quoted the 32 distinct mints in the
record through Jupiter at a $10 buy and found executable impact from 0.00% to
13.20%, median 3.47%, with 22 of 32 quoted mints above the assumed 2%. On this
class of token the flat 2% understated cost on the median fill by 1.47 percentage
points, and on the worst by 11.2.

From that date `open_position` and `close_position` book the price Jupiter quotes
for the exact size being traded, and record which source was used in
`entry_price_source` and `exit_price_source`, beside `assumed_2pct_price` so the
old model's number stays visible next to the measured one. The flat 2% survives
only as a fallback when no quote is available, and a fill priced that way says so.

Two limits. A quote is not a fill: it is the best route available at that moment,
and the executed price can be worse, especially on thin tokens. And the probe
measured current impact at a $10 size, not each historical fill's impact at its
own entry time, because Jupiter quotes live only. What the measurement establishes
is that the earlier assumption was systematically optimistic, not the exact error
on any single historical fill.

Fills recorded before this change are not rewritten and are not retroactively
repriced. They carry no `entry_price_source` field, which is how a reader tells
the two eras apart.

## What this does not show

- Fills are simulated, not against an order book. Since 24 December 2026 the entry
  and exit price is what Jupiter quotes for that exact size, and a quote is not a
  fill: it is the best route at that moment, and the executed price on a thin token
  can be worse. Fills before that date were booked at a flat 2% assumption, which a
  probe found understated real impact by a median of 1.47 percentage points.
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
- That a trade happened. P7 compares the authorization against the bot's own
  execution receipt; nothing in this repository observes a fill. The receipt is
  testimony, and the effect stays unverified.
- Anything about decisions made before preimage retention. Their arguments were
  hashed and discarded, so no amount of later work recovers them, and P7 reports
  them as not instrumented rather than reconstructing them.
- Public endpoints change without notice. If a field is renamed, the scan step
  will drop candidates rather than fail loudly.

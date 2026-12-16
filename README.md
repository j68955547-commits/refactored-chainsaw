# Six-role Solana trading desk

> **Kurzfassung.** Dies ist ein Beobachtungs- und Planungsdesk für Solana-Meme-Coins (pump.fun) mit sechs strikt getrennten Rollen: Scout, Analyst, Skeptiker, Risiko, Ausführung und Protokoll. Die Software hält keine privaten Schlüssel, signiert nichts und sendet keine Transaktion. Sie stoppt bei „Wartet auf Signatur“. Ein Mensch kauft selbst auf pump.fun und trägt danach nur die öffentliche Transaktionssignatur ein. Die Prüfung läuft lesend über öffentliche Solana-RPC. Ohne Beweis, bei schlechten oder veralteten Daten oder einem defekten Abruf gibt es keinen Trade. Ein fehlgeschlagenes Protokoll stoppt den Desk hart. Das ist hochriskant — Standardlimit 0,03 SOL, nur Beträge, deren Verlust verkraftbar ist.

Watch-and-plan desk for Solana meme coins. It finds candidates, writes a thesis, and can print an order ticket. It does not trade.

This is high risk. Meme coins can go to zero. The default ticket is at most **0.03 SOL**. Use money you can afford to lose, and only after you have read a ticket yourself.

## What it does not do

- It never asks for, reads, or stores a private key or a seed phrase.
- It never signs and never sends a transaction.
- It has no referral links and no third-party trading bot.
- If a public endpoint fails, that coin is not a trade. If the journal cannot be written, the desk hard-stops.

Execution stops at `AWAITING_SIGNATURE`. A person buys on the pump.fun website with their own wallet, then pastes the transaction signature back. The desk reads that signature from public Solana RPC and moves the plan to `CONFIRMED`, `REJECTED`, or `UNRESOLVED`.

## Roles

| Role | May do | May not do |
| --- | --- | --- |
| Scout | Record an `OBSERVED` candidate from public data | Approve, size, or ticket |
| Analyst | Write a thesis with an invalidation and an exit plan | Be the same actor as the scout |
| Skeptic | Veto any open plan | Be overridden |
| Risk | Set size, stop, and the daily loss budget | Raise a proposed size |
| Executor | Print a ticket, record one signature, read it back | Send a second submission |
| Logger | Append every transition to the journal | Rewrite or delete history |

Whoever spots a plan cannot approve it. Approving actors (analyst, skeptic, risk, executor) must be four different ids, and none of them may be the scout's id.

## States

```
OBSERVED → REVIEWED → SIZED → AWAITING_SIGNATURE → SUBMITTING → CONFIRMED
    │          │         │            │                  │
    │          │         │            │                  └→ REJECTED
    │          │         │            │                  └→ UNRESOLVED → CONFIRMED
    │          │         │            │                               └→ REJECTED
    │          │         │            └→ EXPIRED
    │          │         │            └→ VETOED
    │          │         └→ VETOED / REJECTED / EXPIRED
    └→ VETOED / REJECTED
```

`UNRESOLVED` is a lost RPC response after the signature was recorded once. The only way forward is another **read** of that same signature (`verify`). The desk will not open a second submit.

`VETOED`, `REJECTED`, `EXPIRED`, and `CONFIRMED` have no further trading edge. `CONFIRMED` still counts as open exposure.

## Setup

Python 3.11 or newer. The runtime has no third-party dependencies. Tests use pytest.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest
python -m desk status
```

State lives in `var/` (`journal.jsonl` and, after a hard stop, `HALT`). Override with `DESK_HOME`. Settings default to `config/desk.toml` (`DESK_CONFIG`).

If the environment contains `MNEMONIC`, `SEED_PHRASE`, `PRIVATE_KEY`, `SOLANA_PRIVATE_KEY`, `SECRET_KEY`, or `WALLET_KEYPAIR`, the process exits and does not read the value.

## Settings

`config/desk.toml` holds the caps. Amounts are quoted strings so they stay exact. Risk can only go lower than these numbers inside a plan. Empty `POOL_ALLOWLIST` means review cannot print a ticket.

| Setting | Default | Meaning |
| --- | --- | --- |
| `QUOTE_ASSET_MINT` | wSOL | Quote asset. Native SOL pools count as the same quote. |
| `POOL_ALLOWLIST` | empty | Pools that may be ticketed. Empty denies every ticket. |
| `WATCHLIST_MINTS` | empty | If set, the scout only reads these mints. |
| `MIN_POOL_AGE` | 3600 seconds | Younger pools are rejected. |
| `MIN_QUOTE_DEPTH` | 10 SOL | Thinner pools are rejected. |
| `MAX_SPREAD` | 0.05 | Pump.fun vs DexScreener price gap. Wider is rejected. |
| `MAX_QUOTE_AGE` | 20 seconds | Older quotes are stale. |
| `MAX_PRICE_IMPACT` | 0.02 | Size is cut, or the plan is rejected, above this fraction of depth. |
| `MAX_SLIPPAGE_BPS` | 100 | Printed on the ticket. Not applied on-chain by this program. |
| `MAX_ORDER_DEBIT` | 0.03 SOL | Hard cap for one ticket. |
| `MAX_TOKEN_EXPOSURE` | 0.03 SOL | Hard cap for one mint. |
| `DAILY_LOSS_LIMIT` | 0.09 SOL | Open debit treated as at risk. |
| `MAX_OPEN_PLANS` | 2 | Open plans, including candidates that stay `OBSERVED`, plus confirmed positions. Raise it for a longer watch list. |
| `REPORT_CHANNEL` | stdout | Only stdout. No webhook. |
| `APPROVAL_TTL_SECONDS` | 180 | Unsigned tickets expire. |
| `SOLANA_RPC_URL` | public mainnet RPC | HTTPS, no userinfo, no query string, no API key. |
| `TICKER_PINS` | empty | `TICKER = "mint"`. The same ticker on another mint is rejected. |

To allow a ticket, copy the `pool` value from `candidates` into `POOL_ALLOWLIST`, then run `review`.

## Commands

```bash
python -m desk status
python -m desk candidates
python -m desk review <id>
python -m desk review <id> --propose 1
python -m desk veto <id> "reason"
python -m desk pause
python -m desk resume
python -m desk history
python -m desk record <id> <signature>
python -m desk verify <id>
```

`status`, `candidates`, `review`, `pause`, and `history` are the operator commands. `record` and `verify` exist because a person has to bring the signature back. `veto` is the skeptic. `resume` clears a pause. It does not clear a hard stop.

`candidates` reads pump.fun's public currently-live feed and DexScreener's public token API, then the mint account on public RPC (freeze authority and extensions). A mint that is missing from either market source is skipped. A bad quote is stored as `REJECTED` with a reason: wrong mint for a pinned ticker, thin pool, stale quote, blocked exit, duplicate, and the other gates.

`review` re-reads the mint before it will move the plan. The analyst writes the invalidation and the exit. The skeptic must pass. Risk clamps the size. The executor prints the ticket and stops.

`--propose 1` asks for 1 SOL. Risk cuts that to the cap (0.03 SOL with the shipped file) and records the reduction. It will not round the size up.

`pause` blocks new candidates and new reviews. Recording a signature for a ticket you already executed is still allowed, so the journal can catch up. `history` is the append-only log.

## How a person executes a ticket

1. Run `python -m desk candidates` and read the reasons. Do not review a `REJECTED` plan.
2. Add the pool to `POOL_ALLOWLIST` if you intend to continue. Leave it empty and review cannot ticket.
3. Run `python -m desk review <id>`.
4. Read the block that starts with `ORDER TICKET`. It shows mint, side, SOL amount, slippage, and the URL `https://pump.fun/coin/<mint>`. The URL has no query string.
5. Open that URL yourself. Connect your own wallet on the pump.fun site. Buy at most `sol_amount` with at most `slippage_bps`. This program cannot do that step.
6. Copy the transaction signature from your wallet or a block explorer.
7. Run `python -m desk record <id> <signature>` before `expires_at`. An expired ticket becomes `EXPIRED` and is not submitted.
8. The desk calls `getTransaction` on the public RPC. The mint must appear in the transaction, and the transaction must have succeeded, or the plan is `REJECTED`.
9. If the RPC call times out, the plan becomes `UNRESOLVED`. Do not buy again. Run `python -m desk verify <id>` to re-read the same signature.

The exit in the thesis is instructions for you. The desk does not send a sell.

## Safety notes

- No proof, a stale quote, a thin pool, a freeze authority, a transfer fee of 10% or more, a transfer hook, or zero recent sells: no trade.
- A copied ticker is rejected when that ticker is pinned to a different mint, and when one batch advertises the same ticker on two mints.
- Duplicate signals on an open mint are rejected.
- Two overlapping `record` calls produce one `SUBMITTING` transition.
- A lost RPC response does not create a second submit.
- If the journal cannot be appended, or its hash chain breaks, the desk writes `HALT` and refuses further plans. Status and history still print. Deleting `HALT` is a manual choice after you have read the journal; do not delete it to force a trade.
- Public market data can be wrong, delayed, or manipulated. Passing these checks is not evidence that a coin is safe to buy.
- This is high risk. Small amounts only.

## Tests

```bash
pytest
```

The suite is offline. It covers the copied ticker, thin pool, stale quote, blocked exit, duplicate signal, veto, size cut by risk, expired approval, a single winner among concurrent records, lost response to `UNRESOLVED` without a second submit, and journal failure as a hard stop. It also checks that the spotter cannot approve, that an empty pool allowlist cannot ticket, and that the tree contains no signing API and no referral URL.

`DESK_FIXTURE` points `candidates` at a local JSON file for a dry run. Fixture mode does not issue tickets, because a file is not a live quote.

## Layout

```
config/desk.toml    settings
desk/               roles, state machine, journal, public clients, CLI
tests/              acceptance tests
var/                journal and HALT (created at runtime, not committed)
```

Run `python -m desk` or `python -m desk --help` for the command list.

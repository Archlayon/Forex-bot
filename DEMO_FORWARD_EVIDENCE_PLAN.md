# Demo-forward evidence plan

**Status:** release gate closed. This plan defines the evidence needed before the first demo-forward session under `DEMO_FORWARD_CRITERIA.md`. It does not authorize a demo or live order, a release tag, or the addition of credentials.

## Evidence rules

- Record the exact commit SHA, workflow run URL/ID, UTC timestamp, operator and reviewer for every item.
- Keep account numbers, logins, server names, tokens and passwords out of Git and out of evidence. Use `[REDACTED]` plus a secret-store reference or approved out-of-repository record.
- A failed, missing or ambiguous check is a failed gate. The system must place no new order until the issue is resolved and retested.
- Attach immutable test logs, screenshots or exported journal records where available; link them from the evidence register below.

## Gate 1 — release identity and CI

| Evidence | Test / record | Pass condition | Owner | Status |
|---|---|---|---|---|
| Release SHA | Record candidate commit SHA and tag proposal | Candidate is immutable and matches every attached result | Release operator | Not started |
| CI matrix | Link the GitHub Actions run for that exact SHA | Ubuntu and Windows, Python 3.11–3.13, plus Gitleaks all pass | Release operator | Not started |
| Dependency boundary | Review dependency files and CI logs | MetaTrader5 is Windows-only; Linux lanes use no GUI or real broker API | Reviewer | Not started |
| Source integrity | Review changes since the accepted baseline | No unexplained executable/configuration changes | Reviewer | Not started |

## Gate 2 — governance

| Evidence | Test / record | Pass condition | Owner | Status |
|---|---|---|---|---|
| Branch control | Capture enforced GitHub ruleset/branch-protection settings | `main` requires PRs and the named CI checks | Repository admin | Blocked |
| Review record | PR link and approval record | The evidence-plan and runtime changes are reviewed before merge | Reviewer | Not started |
| Change freeze | Signed configuration manifest | Entry rules, 1.0 stop multiplier, 0.25% risk, thresholds and news-gate mode are frozen | Strategy owner | Not started |

## Gate 3 — account and configuration fail-closed checks

| Evidence | Drill | Pass condition | Owner | Status |
|---|---|---|---|---|
| Demo allowlist | Start with approved demo identity | Redacted identity is accepted only when it matches the out-of-repository allowlist | Operator | Not started |
| Account mismatch | Start with a non-matching identity | No connection capable of ordering; durable `ACCOUNT_MISMATCH` record | Operator + reviewer | Not started |
| Live lock | Inspect runtime configuration and secret-store references | Live execution remains disabled and has no usable credentials | Security reviewer | Not started |
| Redaction | Inspect application and broker logs | Secrets and account identifiers are absent/redacted | Security reviewer | Not started |

## Gate 4 — safety-control drills

Run these on a demo environment with trading disabled where possible. Each drill needs a timestamped journal export, process log and reviewer sign-off.

| Control | Drill | Pass condition | Reason-code evidence | Status |
|---|---|---|---|---|
| Durable journal | Make journal storage unavailable before an entry decision | No order is sent; decision is durably recorded or the process fails closed | `JOURNAL_UNAVAILABLE` | Not started |
| Order/risk gate | Send a request that breaches a configured risk or trade cap | No order is sent; request and reason are retained | Specific risk/cap code | Not started |
| News/calendar gate | Make the calendar/news source unavailable while an entry is eligible | No order is sent; source failure is visible and searchable | `NEWS_GATE_UNAVAILABLE` or equivalent | Not started |
| Kill switch | Trigger stop while a signal loop is active, then attempt another decision | Process stops or blocks; zero post-stop orders; durable stop record exists | `KILL_SWITCH_ACTIVE` | Not started |
| Restart reconciliation | Interrupt after a simulated submission/fill boundary and restart | State is reconciled before new entries; no duplicate or orphaned order | Reconciliation ID and result | Not started |
| Execution-result validation | Return malformed, rejected, partial and filled gateway responses | No position is assumed without validated broker result; each path is journaled | Result/status codes | Not started |
| Protective orders | Inspect a deliberately placed demo test order, only after Gates 1–4 sign-off | Stop-loss and take-profit are broker-held and match frozen configuration | Broker ticket reference redacted | Not started |

## Gate 5 — supervised review-only sample

For five trading sessions, produce signals and full journal decisions but **place no orders**.

Daily record:

| UTC date | Candidate SHA/config digest | Signals | `WAIT` / blocked decisions | Gate failures | Order count | Reviewer |
|---|---|---:|---:|---:|---:|---|
| | | | | | **0** | |

Pass only when all five sessions show complete, searchable records, no unexpected gate behavior and exactly zero orders. Review each day at 09:00 UTC.

## Gate 6 — controlled demo auto-entry sample

Begin only after Gates 1–5 are approved in writing. Use the approved demo account only, frozen configuration and a 0.25% risk-per-trade limit.

| Metric | Evidence | Requirement | Status |
|---|---|---|---|
| Closed trades | Broker/journal reconciliation report | 30 closed demo trades | Not started |
| Equity drawdown | Equity curve including open positions | No worse than 3% of starting demo equity | Not started |
| Improper orders | Gate-to-order audit | Zero orders when a gate should block | Not started |
| Explainability | Journal reason-code audit | Zero unexplained blocks | Not started |
| Kill switch | Daily event review | No unplanned trip | Not started |

Stop immediately for an account mismatch, unexpected-account order, journal synchronisation failure while entries remain possible, unavailable news/calendar gate while trading is possible, missing/corrupt risk state that does not fail closed, live execution/credentials, or an unapproved configuration change.

## Evidence register and release decision

| Gate | Evidence links / IDs | Reviewer | Decision and UTC timestamp |
|---|---|---|---|
| 1. Release identity and CI | | | |
| 2. Governance | | | |
| 3. Account/configuration | | | |
| 4. Safety drills | | | |
| 5. Review-only sessions | | | |
| 6. Demo sample | | | |

The release operator may propose `demo-forward-v2` only after every relevant row is marked pass with linked evidence. A completed demo sample does not approve live trading; live trading requires a separate safety review and explicit approval after P1 safeguards are implemented and verified.

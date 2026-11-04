# Demo-forward evidence plan

**Status:** The release gate is closed. This plan defines the evidence required before the first demo-forward session under `DEMO_FORWARD_CRITERIA.md`. It authorizes neither credentials, a release tag, nor a demo or live order.

## Evidence rules

- Record the exact commit SHA, CI run URL/ID, UTC timestamp, operator and reviewer for each item.
- Keep account numbers, logins, server names, tokens and passwords out of Git and evidence. Use `[REDACTED]` and an approved out-of-repository secret reference.
- A failed, missing or ambiguous check fails the gate. Place no new order until corrected and retested.
- Link immutable logs, screenshots or exported journal records. Label each item **unit test** or **operational drill**. Mocks do not replace observed runtime evidence.

## Gate 1: release identity and CI

| Evidence | Pass condition | Status |
|---|---|---|
| Candidate SHA | Immutable candidate matches every attached result | Not started |
| CI matrix | Ubuntu and Windows Python 3.11–3.13 plus Gitleaks pass for that SHA | Not started |
| Dependency boundary | MetaTrader5 is Windows-only; Linux uses no GUI or broker API | Not started |
| Source integrity | No unexplained executable or configuration change | Not started |

## Gate 2: governance

| Evidence | Pass condition | Status |
|---|---|---|
| Branch control | `main` has enforced PR and named-CI requirements | Blocked |
| Review record | Evidence-plan and runtime changes have independent PR approval before merge | Not started |
| Configuration freeze | Entry rules, 1.0 stop multiplier, 0.25% risk, thresholds and news mode are signed and frozen | Not started |

## Gate 3: account and configuration checks

| Drill | Pass condition | Required record |
|---|---|---|
| Demo allowlist | Redacted identity matches the approved out-of-repository demo allowlist | Allowlist attestation |
| Account mismatch | No ordering-capable connection | `ACCOUNT_MISMATCH` journal record |
| Live lock | Live execution disabled; no usable live credentials | Security review |
| Redaction | Secrets and account identifiers absent or redacted | Log review |

## Gate 4: fail-closed safety drills

Run these with order placement disabled. Each needs a timestamped journal export, process log and reviewer sign-off.

| Control | Drill | Pass condition |
|---|---|---|
| Durable journal | Make storage unavailable before an entry decision | No order; durable record or `JOURNAL_UNAVAILABLE` fail-closed stop |
| Risk/order gate | Request a risk or trade-cap breach | No order; request and reason retained |
| News/calendar gate | Make source unavailable while entry is eligible | No order; source failure is searchable |
| Kill switch | Stop a signal loop, then attempt another decision | Zero post-stop orders; durable stop record |
| Restart reconciliation | Interrupt at simulated submission/fill boundary and restart | Reconcile before entries; no duplicate or orphaned order |
| Execution result | Return malformed, rejected, partial and filled gateway responses | No assumed position without validated result; every outcome journaled |

## Gate 5: supervised review-only sample

For **five trading sessions**, produce signals and journal decisions but place **no orders**.

| UTC date | SHA/config digest | Signals | `WAIT` / blocked | Gate failures | Orders | Reviewer |
|---|---|---:|---:|---:|---:|---|
| | | | | | **0** | |

Pass only when all five sessions have complete searchable records, no unexpected gate behavior and exactly zero orders. Review daily at 09:00 UTC and weekly by reason code, including `WAIT` and blocked decisions.

## Gate 6: controlled demo auto-entry sample

Begin only after Gates 1–5 have written approval. Use only the approved demo account, frozen configuration and 0.25% risk per trade. Record start/end dates and never backdate the sample.

On the first permitted demo order, verify in the broker terminal that stop-loss and take-profit are **broker-held** and match frozen configuration. Store only a redacted ticket reference. A missing or mismatched protective order stops the sample.

| Metric | Requirement | Status |
|---|---|---|
| Closed trades | 30 reconciled demo trades | Not started |
| Equity drawdown | No worse than 3% of starting demo equity, including open positions | Not started |
| Protective orders | Broker-held SL/TP matches frozen configuration on every open position | Not started |
| Improper orders | Zero orders when a gate should block | Not started |
| Explainability | Zero unexplained blocks | Not started |
| Kill switch | No unplanned trip | Not started |

Stop immediately for account mismatch, unexpected-account order, journal synchronisation failure while entries remain possible, unavailable news/calendar while trading is possible, missing or corrupt risk state that does not fail closed, live execution or credentials, unapproved configuration change, or a missing/mismatched broker-held protective order.

## Evidence register and release decision

| Gate | Evidence links / IDs | Reviewer | Decision and UTC timestamp |
|---|---|---|---|
| 1. Release identity and CI | | | |
| 2. Governance | | | |
| 3. Account/configuration | | | |
| 4. Safety drills | | | |
| 5. Review-only sessions | | | |
| 6. Demo sample | | | |

The release operator may propose `demo-forward-v2` only after every relevant row passes with linked evidence. A completed demo sample does not approve live trading; that requires a separate safety review and explicit approval after P1 safeguards are implemented and verified.# Demo-forward evidence plan\n\n**Status:** release gate closed. This plan defines evidence required before the first demo-forward session under `DEMO_FORWARD_CRITERIA.md`. It does not authorize a demo or live order, a tag, or credentials.\n\n## Evidence rules\n\n- Record exact commit SHA, CI run URL/ID, UTC timestamp, operator and reviewer for every item.\n- Keep account numbers, logins, server names, tokens and passwords out of Git and evidence. Use `[REDACTED]` plus a secret-store or approved out-of-repository reference.\n- A failed, missing or ambiguous check fails the gate. Place no new order until corrected and retested.\n- Link immutable logs, screenshots or exported journal records from the evidence register.\n- Mark evidence as **unit test** or **operational drill**. A mock test does not replace an observed fail-closed runtime result.\n\n## Gate 1 \u2014 release identity and CI\n\n| Evidence | Test / record | Pass condition | Owner | Status |\n|---|---|---|---|---|\n| Release SHA | Record candidate commit SHA | Immutable candidate matches every attached result | Release operator | Not started |\n| CI matrix | Link run for that SHA | Ubuntu and Windows, Python 3.11\u20133.13, and Gitleaks pass | Release operator | Not started |\n| Dependency boundary | Review dependency files and CI logs | MetaTrader5 is Windows-only; Linux uses no GUI or real broker API | Reviewer | Not started |\n| Source integrity | Review against accepted baseline | No unexplained executable/config changes | Reviewer | Not started |\n\n## Gate 2 \u2014 governance\n\n| Evidence | Test / record | Pass condition | Owner | Status |\n|---|---|---|---|---|\n| Branch control | Capture enforced ruleset/branch protection | `main` requires PRs and named CI checks | Repository admin | Blocked |\n| Review record | PR and approval record | Evidence-plan and runtime changes are reviewed before merge | Reviewer | Not started |\n| Change freeze | Signed configuration manifest | Entry rules, 1.0 stop multiplier, 0.25% risk, thresholds and news mode are frozen | Strategy owner | Not started |\n\n## Gate 3 \u2014 account and configuration fail-closed checks\n\n| Evidence | Drill | Pass condition | Owner | Status |\n|---|---|---|---|---|\n| Demo allowlist | Start with approved demo identity | Redacted identity matches an out-of-repository allowlist | Operator | Not started |\n| Account mismatch | Start with non-matching identity | No ordering-capable connection; durable `ACCOUNT_MISMATCH` record | Operator + reviewer | Not started |\n| Live lock | Inspect runtime configuration and secret-store references | Live execution disabled; no usable live credentials | Security reviewer | Not started |\n| Redaction | Inspect application and broker logs | Secrets and account identifiers absent or redacted | Security reviewer | Not started |\n\n## Gate 4 \u2014 safety-control drills\n\nRun these with order placement disabled. Each drill needs a timestamped journal export, process log and reviewer sign-off.\n\n| Control | Drill | Pass condition | Reason-code evidence | Status |\n|---|---|---|---|---|\n| Durable journal | Make storage unavailable before an entry decision | No order; durable record or fail-closed stop | `JOURNAL_UNAVAILABLE` | Not started |\n| Order/risk gate | Request a breach of risk or trade cap | No order; request and reason retained | Risk/cap code | Not started |\n| News/calendar gate | Make source unavailable while an entry is eligible | No order; source failure searchable | `NEWS_GATE_UNAVAILABLE` or equivalent | Not started |\n| Kill switch | Stop an active signal loop, then attempt another decision | Zero post-stop orders; durable stop record | `KILL_SWITCH_ACTIVE` | Not started |\n| Restart reconciliation | Interrupt at simulated submission/fill boundary and restart | Reconcile before entries; no duplicate/orphaned order | Reconciliation ID/result | Not started |\n| Execution result | Return malformed, rejected, partial and filled gateway responses | No assumed position without validated result; every outcome journaled | Result/status codes | Not started |\n\n## Gate 5 \u2014 supervised review-only sample\n\nFor **five trading sessions**, produce signals and journal decisions but place **no orders**.\n\n| UTC date | Candidate SHA/config digest | Signals | `WAIT` / blocked decisions | Gate failures | Order count | Reviewer |\n|---|---|---:|---:|---:|---:|---|\n| | | | | | **0** | |\n\nPass only when all five sessions have complete, searchable records, no unexpected gate behavior and exactly zero orders. Review daily at 09:00 UTC and weekly by reason code, including `WAIT` and blocked decisions.\n\n## Gate 6 \u2014 controlled demo auto-entry sample\n\nBegin only after Gates 1\u20135 are approved in writing. Use the approved demo account, frozen configuration and 0.25% risk per trade. Record the start and end dates; if gates finish after the governing criteria's planned start, set a new start date before beginning and never backdate the sample.\n\nOn the first permitted demo order, verify in the broker terminal that stop-loss and take-profit are **broker-held** and match the frozen configuration. Store only a redacted ticket reference. A missing/mismatched protective order stops the sample.\n\n| Metric | Evidence | Requirement | Status |\n|---|---|---|---|\n| Closed trades | Broker/journal reconciliation report | 30 closed demo trades | Not started |\n| Equity drawdown | Equity curve including open positions | No worse than 3% of starting demo equity | Not started |\n| Protective orders | Broker-terminal check on every open position | Broker-held SL/TP match frozen configuration | Not started |\n| Improper orders | Gate-to-order audit | Zero orders when a gate should block | Not started |\n| Explainability | Journal reason-code audit | Zero unexplained blocks | Not started |\n| Kill switch | Daily event review | No unplanned trip | Not started |\n\nStop immediately for account mismatch, unexpected-account order, journal synchronisation failure while entries remain possible, unavailable news/calendar gate while trading is possible, missing/corrupt risk state that does not fail closed, live execution/credentials, unapproved configuration change, or a missing/mismatched broker-held protective order.\n\n## Evidence register and release decision\n\n| Gate | Evidence links / IDs | Reviewer | Decision and UTC timestamp |\n|---|---|---|---|\n| 1. Release identity and CI | | | |\n| 2. Governance | | | |\n| 3. Account/configuration | | | |\n| 4. Safety drills | | | |\n| 5. Review-only sessions | | | |\n| 6. Demo sample | | | |\n\nThe release operator may propose `demo-forward-v2` only after every relevant row passes with linked evidence. A completed demo sample does not approve live trading; that requires a separate safety review and explicit approval after P1 safeguards are implemented and verified.\n

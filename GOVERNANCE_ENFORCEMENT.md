# Governance Enforcement Rollout

## Status

**This document is a draft rollout plan, not an authorization to merge, tag, configure credentials, run demo-forward, or place demo orders.**

The repository currently has one administrator/collaborator and GitHub reports that private-repository rulesets are not enforceable on the current plan. Until the prerequisites below are complete and verified, automated demo-forward testing remains blocked.

## Baseline recorded for this draft

- Repository: `Archlayon/Forex-bot`
- Baseline commit: `4384774be5ec663c6903b67c6707e4055270b83d`
- Current collaborator coverage: one administrator
- Ruleset: present but has no branch targeting, and cannot be enforced on the current private-repository plan
- Required approval evidence: not available

## Prerequisites

1. Move the repository to a GitHub Team organization account or another plan that supports enforcement for private repositories.
2. Add at least one named, trusted independent maintainer with `write` access. Do not give administrative access unless separately justified.
3. Replace every placeholder in `.github/CODEOWNERS.example` with the independent reviewer valid GitHub handle or an appropriate GitHub team. Then rename it to `.github/CODEOWNERS`.
4. Configure the active branch ruleset below and verify from a non-administrator account that it blocks a noncompliant pull request.
5. Record immutable evidence: ruleset screenshots/export, reviewer identity and role, a blocked PR attempt, and the exact successful CI run URL/SHA. Redact all credentials and account identifiers.

## Active `main` branch ruleset

Target: include only `main`.

Bypass list: empty. Do not allow administrator, app, role, or user bypasses.

Enable all of the following:

- Require a pull request before merging.
- Require one approving review from someone other than the pull-request author.
- Require review from Code Owners.
- Dismiss stale approvals when new commits are pushed.
- Require approval of the most recent reviewable push.
- Require all review conversations to be resolved.
- Block merge while changes are requested.
- Require the checks listed below to pass and be up to date with `main`.
- Block force pushes.
- Block branch deletion.

Required status checks:

- `test (3.11, ubuntu-latest)`
- `test (3.11, windows-latest)`
- `test (3.12, ubuntu-latest)`
- `test (3.12, windows-latest)`
- `test (3.13, ubuntu-latest)`
- `test (3.13, windows-latest)`
- `gitleaks`

## CODEOWNERS scope

The independent owner must review all changes affecting execution, demo-only controls, risk controls, CI, dependencies, and release evidence. The template intentionally is not active until an independent reviewer exists; activating a self-owned CODEOWNERS file would not create independent review.

## Demo tag ruleset

After the branch ruleset is enforceable, create a separate active tag ruleset:

- Target: `demo-forward-*`
- Restrict tag creation, update, and deletion to named release owners.
- Do not permit general administrator bypass.
- A tag may point only to an exact `main` SHA with the required checks passing.
- Release evidence must record the immutable SHA, CI run URL, UTC time, and independent approval.

## Actions hardening

- Set the default `GITHUB_TOKEN` permission to read-only.
- Permit only GitHub-created actions or actions pinned to full commit SHAs.
- Require Code Owner review for workflow and dependency changes.
- Retain CI logs and artifacts long enough for the demo-forward evidence record.
- Store demo credentials only as protected environment secrets after every governance and technical gate is complete. Never place them in Git, issue comments, PR descriptions, or logs.

## Verification checklist

- [ ] Private-repository enforcement is available on the selected GitHub plan.
- [ ] A second trusted maintainer has been added and verified.
- [ ] `.github/CODEOWNERS` has replaced the template with valid owners.
- [ ] `main` ruleset targets `main` and has no bypass entries.
- [ ] Required approval, Code Owner, stale-approval, latest-push, and conversation-resolution controls are enabled.
- [ ] All six test-matrix checks and Gitleaks are required and strict.
- [ ] Force push and branch deletion are blocked.
- [ ] Demo tag ruleset is active.
- [ ] Workflow/dependency controls are hardened.
- [ ] A deliberately noncompliant pull request was blocked and the evidence recorded.

## Non-authorization

A passing CI run, this document, or a merged governance-document PR does not authorize demo-forward operation. Demo credentials, sessions, orders, tags, release actions, and runtime activation stay blocked until governance, independent review, technical safeguards, and operational evidence are all complete.

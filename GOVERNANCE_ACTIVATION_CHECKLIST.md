# Governance Activation Checklist

## Purpose

This checklist turns documented governance intent into enforceable protection for main. Complete it before connected demo-forward testing.

## Current evidence

- CI baseline and non-live safety drills are recorded separately.
- GitHub currently shows the main branch-protection rule as Not enforced.
- The repository has one administrator/collaborator, so independent approval cannot yet be required in practice.

## Activation prerequisites

- [ ] Add a trusted, independent reviewer with write access.
- [ ] Replace @SECOND_REVIEWER in .github/CODEOWNERS.draft with that GitHub handle.
- [ ] Rename .github/CODEOWNERS.draft to .github/CODEOWNERS.
- [ ] Obtain independent review of the active CODEOWNERS pull request before merging it.

## Main protection configuration

Apply a rule or ruleset targeting main and ensure GitHub shows it as Enforced.

### Pull requests

- [ ] Require a pull request before merging.
- [ ] Require one approving review.
- [ ] Dismiss stale approvals after new commits.
- [ ] Require approval of the most recent push.
- [ ] Require all review conversations resolved.
- [ ] Require Code Owner review after active CODEOWNERS is merged.

### Required checks

- [ ] Require the branch to be up to date before merging.
- [ ] Require every CI matrix job and Gitleaks from .github/workflows/ci.yml.
- [ ] Confirm exact job names from a current passing pull request before saving.

### Bypass and history safeguards

- [ ] Include administrators.
- [ ] Disable force pushes and branch deletion.
- [ ] Restrict direct pushes to documented release automation only.
- [ ] Do not grant undocumented bypasses.

## Verification evidence

- [ ] Capture settings showing main as Enforced.
- [ ] Record exact required checks passing on a test pull request.
- [ ] Preserve the independent review record.
- [ ] Confirm direct push to main is rejected.
- [ ] Confirm pull requests without approval or checks cannot merge.

## Release gate

This document does not authorize broker connection, demo-forward execution, or runtime activation. Governance proof, demo-only account verification, monitoring ownership, kill-switch and rollback procedures, and evidence retention must all be complete first.

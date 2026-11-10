# Governance repeat-prevention proposal

## Purpose
Stop safety-critical changes from reaching main merely because CI is green. This document changes no GitHub settings, billing, accounts, credentials, deployment, runtime, demo account, or trading setting.

## Evidence snapshot 2026-11-08
- main is at 844b2813b697e81b1854c4be4883c5127d0da567 and GitHub reports it unprotected.
- Collaborators: Archlayon admin and layonsunday write. Repository data cannot prove they are independent people, so neither counts as an independent reviewer here.
- At evidence-collection time, before this PR was created, no pull requests were open. #23 was then the newest.
- PRs #17, #21, #22 and #23 merged. GitHub records no approval review for #21, #22 or #23. PR #17 has one owner-authored comment review, not an independent approval.
- PRs #17, #21, #22 and #23 each have seven successful checks: six Python 3.11 to 3.13 Ubuntu and Windows test jobs plus gitleaks.
- PR #23 merged at 2026-11-07T10:41:47Z; #22 merged 25 seconds later at 2026-11-07T10:42:12Z. #22 recorded a base SHA before #23, so a green run did not enforce either approval or an up-to-date base.

## Control objective
A change must be unable to merge to main until an independent person has approved the current commit and the exact required checks are green. No administrator should bypass this rule for safety-critical work.

## Activation sequence
1. Name a genuinely independent reviewer. Add only a trusted person with the least privilege needed. Do not use a second account controlled by the author.
2. Before paying, confirm in GitHub settings that this private repository can enforce a ruleset or branch protection. If it cannot, stop and decide whether a plan change is worthwhile.
3. Replace the placeholder in the existing CODEOWNERS draft with the independent reviewer, activate .github/CODEOWNERS, and have that reviewer check it.
4. Create an enforced main rule including administrators. Require pull requests, one approval by someone other than the last pusher, CODEOWNERS approval, stale-approval dismissal, resolved conversations, and current branch before merge. Require gitleaks plus the six current Python test jobs. Block force pushes and branch deletion. Disable bypass for administrators and custom roles.
5. Prove the rule without any direct write attempt to main. Capture GitHub evidence that the main rule is Enforced, includes administrators with bypass disabled, and has the specified review and seven-check requirements. Then retain evidence of a documentation-only PR blocked for missing approval or check, followed by one correctly reviewed, current, green documentation-only merge.
6. Resume the separate technical gates only after this proof. Governance does not replace Windows read-only validation, demo-only runtime locks, or independent safety-code review. The bot remains simulation-only.

## Acceptance evidence
Keep redacted evidence of the enforced rule URL and Enforced status, exact required checks, administrator inclusion, no-bypass setting, active CODEOWNERS, blocked PR, and one compliant documentation-only merge. Never include credentials, broker identifiers, account numbers, or trading data.

## Owner decisions
- Who is the independent reviewer?
- Does the current GitHub plan enforce this for the private repository, and if not is a paid plan acceptable?
- Is no-bypass for administrators acceptable after the evidence checklist is ready?

## Non-goals
No code merge, billing change, account invitation, credential change, CI-secret change, deployment, or demo or live trading action is authorized by this proposal.
# Review procedure

Every pull request in every repository of the spot64-chess organisation is reviewed under this procedure. The review ends by setting the `spot64/review` commit status on the exact head commit it reviewed. Until the repository's ruleset requires this status from the Spot64Bot app, the reviewer sets it by hand; after that, Spot64Bot sets it. A pull request that touches a path in the repository's `.github/CODEOWNERS` also needs an approval from a listed owner other than its author. The merge rules are in [CONTRIBUTING.md rule 7](CONTRIBUTING.md#rules). In the commands below, `<repo>` is the pull request's repository, for example `spot64-chess/spot64` or `spot64-chess/website`.

A stacked pull request (its base is another open pull request's branch) is reviewed like any other. It merges only into `main`: after its parent merges, the author rebases it onto `main` with `git rebase --onto origin/main <parent's last head> <branch>`, force-pushes and retargets it ([CONTRIBUTING.md rule 7](CONTRIBUTING.md#rules)). The new head has no `spot64/review` status. Review it under step 9, usually as a pure rebase checked with `git range-diff`. Block the merge if its diff against `main` still shows the parent's changes.

A pull request into a `release/X.Y` branch ([CONTRIBUTING.md rule 7](CONTRIBUTING.md#rules)) is either a release prep, which only moves the version files and the change log to the next patch version, or a cherry-pick, reviewed as one. Every cherry-picked commit names its source with `(cherry picked from commit <sha>)`, and the source commit is on `origin/main`. In `git range-diff <sha>^! <commit>^!`, the added `(cherry picked from commit …)` and `Signed-off-by` lines and changed context lines (a space in the inner column) are expected; an added or removed patch line (`++`, `+-`, `-+`, `--`) that isn't a conflict resolution is a finding. Check the change log by eye as well: the pick's line must sit under the branch's `## [Unreleased]`, because a clean pick can land it in the section of a candidate that is already published. A change that doesn't fix a defect in the release is a finding. The same `spot64/review` status is required: the `release/*` ruleset copies `main`'s.

The required probes address defects that automated tests alone can miss.

## Who reviews

Any machine can run the review, the author's own included, under these conditions:

- **A fresh session.** The reviewer starts from the pull request number and this document. It has no access to the session, plan, notes or scratch files that produced the change, and it doesn't ask the authoring agent to explain the change. The code, the pull request body and the linked issues are its only inputs.
- **A different model where one is available.** Record the authoring and reviewing models in the review.
- **The reviewer never pushes to the pull request.** Fixes belong to the author.

A Spot64Bot review run as a fresh session under this procedure counts as the independent review. Its comment names the reviewing model. It reviews outside and fork contributions without running their code, records the limitations and sets the status for the reviewed head. Only a maintainer merges those contributions, by hand.

Tom's reviews follow the same procedure.

## Steps

1. **Scope.** Read `gh pr view <N>` (base branch, head commit, commits, body) and `gh pr checks <N>`. Read the acceptance criteria of every issue in `Closes #…` (`gh issue view <M>`). Note whether the pull request is stacked: its base is another pull request's branch, or `git log <base>..<head>` contains another open pull request's commits.
2. **Check out** the head in a separate worktree next to the repository's checkout (`git fetch origin pull/<N>/head:review/pr-<N>`, then `git worktree add ../<repo-name>-pr<N> review/pr-<N>`) and diff it against the base with `git diff <base>...HEAD`.
3. **Merge check.** Dry-run the merge into the current base head, and into any open pull request stacked under this one: `git merge-tree --write-tree --name-only <base> HEAD`. A conflict, or a branch built on an old copy of a pull request that has changed since, is a finding.
4. **Required probes.** Each one needs a command you ran and its result. Use the existing test fixtures, write scratch files outside the repository and delete them afterwards.

   | Probe | Risk addressed |
   |---|---|
   | Run each changed behaviour through the real component it depends on: the real app with its middleware stack, the real engine adapter with a UCI engine double, real IndexedDB in two pages. The pull request's own tests don't count when a fake stands in for the part that changed. | A fake request object can hide that cancellation never fires behind `BaseHTTPMiddleware`. |
   | For each new error or exception type, find every caller of the code that raises it (`git grep`) and check that each one still catches it. Run one probe of the path that used to work on the base and on the head. | An uncaught exception can turn a skipped lesson into a 503. |
   | Name every group of players the change affects (with or without a local model, engines without a capability, desktop or web) and state what each one sees before and after, from a run on the base and on the head. | Regressions affecting only specific player groups. |
   | For benchmark or measurement changes: the run records its commit, uncommitted changes, configuration digest and engine binary and network digests; resuming checks the run's identity; the summary recomputes from the raw records ([spot64 guardrail 6](https://github.com/spot64-chess/spot64/blob/main/CONTRIBUTING.md#saved-data-and-migrations)). | Invalid measurement comparisons and stale results. |
   | Check every acceptance criterion of the issues in `Closes #…`. An unmet one is a Blocker; an unverified one is Major. | Incomplete acceptance criteria. |

5. **Rules.** Check the change against the [rules for working across machines](CONTRIBUTING.md#rules) and the repository's own rules: for `spot64`, its [engineering guardrails](https://github.com/spot64-chess/spot64/blob/main/CONTRIBUTING.md#engineering-guardrails).
6. **Checks.** Run only checks that can fail ([rule 9](CONTRIBUTING.md#rules)): the changed test files and Ruff on touched files; in `spot64` also `mypy --strict` on touched `src/` files, and frontend checks only when `apps/spot64-web` changed. Read CI's results on the head commit (`gh api repos/<repo>/commits/<head>/check-runs`) instead of rerunning what CI covers.
7. **Write the review** as one pull request comment in the format below. Write to the author in plain language. Grade every finding by its severity; Blocker, Critical and Major must be resolved before the review passes, and Minor never blocks.
   - **Blocker:** an unmet acceptance criterion, a failed merge check (step 3), or a broken rule or guardrail (step 5).
   - **Critical:** a demonstrated risk of severe harm, such as saved data lost or corrupted, credentials or private data exposed, or a security defect, with the probe that shows it.
   - **Major:** a demonstrated regression, or a material correctness or contract defect in what the pull request changes, with the probe that reproduces it; and every acceptance criterion left unverified.
   - **Minor:** an optional improvement. A defect that predates the pull request and that it doesn't make worse is Minor, with an issue to fix it. So is a problem that only appears after an operator changes configuration mid-session and that is already documented as a limitation.
   - Every unmet acceptance criterion of an issue the pull request closes (`Closes`, `Fixes` or `Resolves #N`) is a Blocker: "<ref>: '<criterion>' is not met (<evidence>). Finish it, or change the closing keyword to Refs and narrow the issue." Every unverified criterion is Major: "<ref>: '<criterion>' is unverified. Provide evidence, or change the closing keyword to Refs and narrow the issue." Use `#N` for the pull request's repository, `owner/repo#N` otherwise.
   - Every "Checked and fine" item names the probe or command and its result. A review without probes doesn't count.
   - Say when a claim rests on documentation rather than a run.
   - Never mention a person or bot with `@` outside a code span.
   - Keep each item to one or two sentences: file:line, what goes wrong, the evidence. List only limitations that affect confidence in the review.
8. **Verdict.** Before posting, confirm the head hasn't moved (`gh pr view <N> --json headRefOid`). Post the comment with `gh pr comment <N> --body-file <file>`, which prints its URL. Until a repository's ruleset requires `spot64/review` from the Spot64Bot app, the reviewer sets it with:

   ```sh
   gh api repos/<repo>/statuses/<head-sha> \
     -f context=spot64/review -f state=<success|failure> \
     -f description="<pass | changes_required> (procedure <short-sha>)" \
     -f target_url=<review comment URL>
   ```

   After that, Spot64Bot sets the status on the reviewed head, with the procedure commit and a link to its review comment.

   - **PASS**, `success`: no Blocker, Critical or Major finding. No required work remains; Minor findings are the author's choice, and `Gate` and any code-owner approval are still required to merge.
   - **CHANGES REQUIRED**, `failure`: at least one Blocker, Critical or Major finding. A human reviewer who is not the pull request's GitHub author also submits a "Request changes" review. Spot64Bot records the findings in the comment and the failed status. The author fixes them in a push, which gets a new review.
   - An author who disputes a finding answers it on the pull request. A maintainer who agrees may merge with admin rights, with a note on the pull request naming the finding and why it does not apply.
   - If Spot64Bot is down, a maintainer may merge with admin rights after a recorded review under this procedure, with a note on the pull request explaining the exception.
9. **New commits.** A push changes the head commit, so it has no `spot64/review` status and can't merge until it's reviewed again.
   - **Pure rebase:** if `git range-diff <old-base>..<reviewed-head> <new-base>..<new-head>` shows no change to the pull request's own commits and step 3 passes, post a short comment saying so. Until the ruleset requires the status from Spot64Bot, the reviewer sets `success` with the description `Rebase of reviewed <short-sha>` using step 8.
   - **Spot64Bot change log rebase:** when landing a PR after binding, the bot may resolve a conflict only in `CHANGELOG.md`. It keeps the base's lines and adds the PR's new bullets under `[Unreleased]`. It checks each commit outside the change log and carries a passing review only under the same procedure commit. It posts the proof and `Rebase of reviewed <short-sha>` on the new head, which still needs `Gate`. Other pushes get a fresh review.
   - **Otherwise:** review the new commits (`git diff <reviewed-head> <new-head>` when the old head is an ancestor) through the steps their changes touch, and check each earlier finding.
10. **Clean up.** As soon as the review is posted and the status is set, remove the worktree (`git worktree remove --force ../<repo-name>-pr<N>`), its local `review/*` branch and the scratch files. A review worktree lives for one review only. For a re-review, create a new one from the new head. In `spot64`, install frontend dependencies only when `apps/spot64-web` changed; they add about 300 MB to a worktree. `spot64-coord gc --apply` removes any finished worktree that was missed, and the session-start hook runs it automatically.

Large pull requests can be split into slices with one reviewer per slice. Each reviewer reproduces its own Blocker, Critical and Major claims, and one combined comment sets the status.

## Review comment format

Spot64Bot titles its comment `## Spot64Bot review: PASS`, or `CHANGES REQUIRED` when there is a Blocker, Critical or Major finding; a human reviewer uses `## Review: PASS` or `## Review: CHANGES REQUIRED`. Under the summary, write one acceptance-criteria count per issue the pull request closes (Spot64Bot builds this from its receipt). Blocker, Critical and Major appear only when they have items, and stay open. Minor, Checked and fine, Checks run and Limitations are collapsed, titled with their count and left out when empty; the receipt and the audit record are collapsed too. Close every `<details>` with `</details>`, as in the Minor example.

````text
## Spot64Bot review: <PASS | CHANGES REQUIRED>
Reviewed `<short head sha>` under the organisation review procedure (`<short procedure commit>`) · <reviewing model> · author model: <model>

**Issue <ref>:** <met> of <total> acceptance criteria met, <k> unverified.  (only for issues the pull request closes)

**Touches code-owner paths:** a code owner's approval is required, and Spot64Bot will not merge this pull request.   (only when CODEOWNERS paths are touched)

| Blocker | Critical | Major | Minor |
|---|---|---|---|
| <n> | <n> | <n> | <n> |

### Blocker
- <file:line: what the players affected see; the probe and its output>

### Critical

### Major

To dispute a finding, comment `Dispute <severity> <n>: your reason`.   (Spot64Bot only, after its Blocker, Critical and Major findings)

<details><summary>Minor (<n>)</summary>

- <minor finding>
</details>

<details><summary>Checked and fine (<n>)</summary>   <item: probe or command, result>
<details><summary>Checks run (<n>)</summary>          <command: result; what was left to CI>
<details><summary>Limitations (<n>)</summary>
<details><summary>Review receipt (JSON)</summary>     Spot64Bot only
<details><summary>Audit record</summary>

```text
Spot64-Review: <commit of review-procedure.md in spot64-chess/.github used>
Review-policy: <version> (<first 12 characters of its digest>)   Spot64Bot only
Reviewed-head: <head sha>
Verdict: <pass | changes_required>
Reviewer: <machine>, <reviewing model>; author model: <model>; fresh session: yes
```
</details>
````

## Audit

Tom, who looks after the rules, reviews the first five pull requests reviewed under this procedure independently and compares the findings. After that, he reviews about one in four, and every pull request that touches a CODEOWNERS path needs a code owner's approval anyway. When he finds a blocking defect that a procedure review missed, it goes into a rule-change issue. Until that issue is decided, he can make the affected paths need an approval by adding them to CODEOWNERS.

## Changing this procedure

Only Tom changes this document. To propose a change, open an issue in this repository titled `Rule change: …` ([CONTRIBUTING.md, "Changing the rules"](CONTRIBUTING.md#changing-the-rules)).

# Spot64 organisation tools

The organisation's [contribution rules](CONTRIBUTING.md) and [review procedure](review-procedure.md) remain authoritative.

New contributors: start with the [first contribution guide](contributor-guide.md).

## Spot64Bot (maintainer-operated)

The webhook-driven review service runs fresh-session reviews, records the verdict on the
reviewed head and applies the organisation's auto-merge policy. See [bot operator setup](bot/README.md)
for configuration, permissions, audit records, manual installation and recovery.

## Contributor triage (maintainers, local and read-only)

```sh
uv run python -m scripts.contributor_triage --days 30
```

With `gh` authenticated, this lists newly opened issues and first-time external contributors' issues/PRs in the last 30 days (adjustable from 1 to 90), and potential duplicate pairs and good-first candidates from the current open issues and recent issues. Only public repositories are queried by default. `--include-private` is for authorised local use only. Output contains ticket links and fixed classifications rather than arbitrary ticket text; do not publish or commit the report.

- First-time means the earliest observable issue or PR by that human in the repository, not their first contribution anywhere; current owners, members, collaborators and bots are excluded. At most 30 contributor-history lookups run per report.
- Duplicate suggestions use lowercased title/body word sets (excluding common template words, URLs and tokens containing digits), 65% title and 35% body Jaccard similarity, with at least two shared title words and a threshold of 0.65 inclusive; at least one issue must be open. Identical qualifying titles score at least 0.65, even with unrelated or empty bodies. These are candidates, never proof of duplication.
- Friction flags setup/install/demo failure mentions by external authors and CI/local mismatch mentions in their first PRs, including repeated categories; these do not prove a root cause.
- Good-first candidates are unclaimed, unassigned open issues with a bounded acceptance checklist and explicit test/check or a specific failing test and short expected behaviour, small-task evidence from their title, size or label, and no detected credential, GPU or maintainer-only requirement. Review the linked acceptance criteria, dependencies and environment before recommending the work.

Missing API observations or capped history lookups produce a partial-coverage warning and exit 1; an empty result in a partial section does not prove there is no work. The tool never assigns, labels, prioritises, closes, comments, requests reviews or otherwise changes GitHub. Maintainers decide what to recommend and how to act.

## Maintenance briefing (local, read-only)

With `gh` authenticated as an authorised maintainer, run from this checkout:

```sh
uv run python -m scripts.maintenance_briefing --mode session-start
uv run python -m scripts.maintenance_briefing --mode periodic
```

Both modes collect a fresh snapshot. Run the first at session start alongside `spot64-coord status`, and schedule the second using your own local scheduler if desired. Neither installs hooks, changes GitHub state, sends notifications, nor applies fixes. `--summary` prints counts only. The human-readable output goes to stdout; redirect it to a local file outside the checkout if needed. Do not publish or commit it.

- Ready means GitHub reports a clean, mergeable PR into an allowed landing branch, with the required CI and `spot64/review` successful on its exact current head and no observed outstanding changes-requested review. This is not a merge authorisation: answer review findings and follow the contribution rules before merging. GitHub's REST merge state cannot always identify the specific reason for a protection block; unresolved approval/protection is reported as such, not guessed.
- CI failures link to the affected checks. Infrastructure and supersession require explicit annotations; source/check failures require direct annotation or failed workflow-step evidence. The aggregate Gate uses its exact run attempt's failed jobs, and ambiguous or conflicting causes remain unknown.
- Machine requests link to trusted coordination comments when present; `needs-test:<os>` links to the latest trusted comment, not necessarily a separate test request. Stale claims and inactive PRs mean no GitHub ticket activity for seven days (`--inactive-days N`); they are candidates for human review, not permission to take over or close a ticket. Dependencies come from GitHub's native blocked-by relation.
- Release health shows the latest published Stable and Preview, updater-feed asset presence, and whether a verification receipt asset was published. A Preview older than 48 hours is flagged stale; a receipt's presence is not cryptographic verification. The governance audit runs live and shows drift or unverified findings; it never applies settings changes.
- The report identifies partial access or unavailable observations. A missing section in a partial report is not evidence that there is nothing to do. Exit status 1 indicates partial coverage; 0 means collection completed, not that the organisation is healthy.

The last complete collection timestamp is saved locally in `~/.local/state/spot64/maintenance-briefing.json`; use `--state /absolute/local/path.json` to override it (outside any Git checkout). The timestamp is stale after 24 hours (`--stale-hours N`), or before the first complete collection. Partial collections never advance it. No queue, PR, claim, or audit finding is persisted.

Public-repository scope is the default; links to dependencies outside that scope are omitted, and arbitrary ticket/review/comment text is not reproduced. Use `--include-private` only for authorised private local use; its success timestamp is independent of the public scope. The governance audit is expressly public-only, so private governance enforcement remains unverified in that mode. This known limitation is disclosed separately from unavailable sources and does not prevent recording a successful collection. Never copy reports containing private information into public discussions, issues or repositories.

## Advisory maintenance campaigns

[`scripts/advisory_campaigns.json`](scripts/advisory_campaigns.json) lists the
commands, owners, scope, cadence, execution location and destination of findings.
The [weekly advisory workflow](.github/workflows/advisory-campaigns.yml) runs on
Monday at 06:38 UTC (or by manual dispatch on `main`), reports CI reliability
and architecture/UI coverage, and retains a bounded public report per campaign
for 30 days. It checks out only public default branches; it neither deploys nor
changes repository state. The website repository is private, so its checks are
maintainer-local: run the live release-link check from a website checkout, and
`status --include-private` reads its daily validation schedule. Governance drift
and the maintenance briefing remain maintainer-local because their sources
require maintainer access; the briefing already records its last successful
collection.

```sh
uv run python -m scripts.advisory_campaigns status
```

Status reads at most eight recent scheduled and eight manual runs per workflow,
including individual advisory job results. Manual runs count towards last
success but cannot hide a missed schedule. Failed job lookups qualify result
coverage without erasing the observed workflow creation times.
Cadence is measured from observed run creation, not an inferred cron dispatch:
late means overdue, missed means overdue beyond grace. No observations or
unavailable history are reported explicitly; older successes may be outside the
window. On-demand reports without an existing receipt have unknown history.
Failed collections, partial coverage and findings are distinct. Job summaries
and artifacts contain public evidence only; follow exact job and issue links
before deciding on changes. A completed partial collection is distinguished
from a failed execution; neither blocks any PR. The repository token has
read-only scope. Public Actions run/job metadata is readable anonymously; job
logs can require additional access. Cross-repository token failures are reported
as partial coverage, never retried using a PAT.
Architecture/UI does not collect picture evidence unless supplied separately
(`health_report.py --visual-report PATH` or `--measurements PATH`); reliability
intentionally samples runs and logs. These planned exclusions are disclosed but
do not mark collection as failed or incomplete within its registered scope.
Unreadable requested logs, inaccessible source evidence or issue lookup are
reported separately as partial coverage. CI findings preserve source classification,
aggregate routine supersessions, and prioritise new actionable findings. CI and
site reports consult up to 100 open issue rows in their source repository and match
exact stable IDs or specific title evidence; architecture/UI keeps its producer's
existing issue matching. No match is not proof that an issue does not exist.

Private campaigns are deliberately registered by generic purpose, not by
repository identity. Authorised maintainers may use `status --include-private`
and supply the existing private schedule as `--private-schedule REPO/WORKFLOW.yml`;
the source's own documented release refresh, progress and capacity commands run
locally with their documented inputs. Private campaigns are never executed by
the public workflow. To review dependency/security hygiene locally:

```sh
uv run python -m scripts.advisory_campaigns security --include-private REPO
```

This reads a bounded set of open GitHub Dependabot alerts for each explicitly
named repository (requires authorised alert access); private output must not be
published, logged in public CI or attached to public issues. Security remediation
and any proposed public disclosure require prior maintainer approval. All reports are advisory; they never create,
close, label or comment on issues, open PRs, merge, publish or apply remediation.

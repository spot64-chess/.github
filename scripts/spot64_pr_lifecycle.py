#!/usr/bin/env python3
"""Read-only PR lifecycle report. Run locally; do not commit or publish its output.

Example: python scripts/spot64_pr_lifecycle.py --repo spot64 --limit 30

The unit of observation is (repository, PR number, final head SHA), with UTC
opening and merge timestamps. All event metrics are restricted to that lifetime.
Distinct historical SHAs are a lower bound: GitHub does not expose every ordinary
push as a PR timeline event. A force-push is not proof of a rebase, an approval is
not proof of CODEOWNER authority, and a cancellation is not proof of its cause.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
from collections import Counter
from datetime import UTC, datetime
from typing import Any, NamedTuple
from urllib.parse import urlencode

ORG = "spot64-chess"
REQUIRED_CHECKS = {
    "spot64": "Gate",
    "spot64bot": "Gate",
    ".github": "Gate",
    "website": "Validate site",
}
REVIEW_CONTEXT = "spot64/review"
RUN_URL = re.compile(r"/actions/runs/(\d+)(?:/|$)")
CHECK_RUN_URL = re.compile(r"/check-runs/(\d+)$")
SUPERSESSION = re.compile(r"Canceling since a higher priority waiting request for .+ exists")
INFRA_FAILURE = re.compile(
    r"The job was (?:not started because of|cancell?ed due to) an infrastructure failure\b",
    re.IGNORECASE,
)
FORCE_PUSH_QUERY = """
query($owner:String!, $repo:String!, $number:Int!, $endCursor:String) {
  repository(owner:$owner, name:$repo) {
    pullRequest(number:$number) {
      timelineItems(itemTypes:[HEAD_REF_FORCE_PUSHED_EVENT], first:100, after:$endCursor) {
        nodes { ... on HeadRefForcePushedEvent { id createdAt beforeCommit { oid }
                                                afterCommit { oid } } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""
Record = dict[str, Any]
Metric = float | int | None


class PullRequest(NamedTuple):
    repository: str
    number: int
    final_head: str
    opened_at: datetime
    merged_at: datetime
    head_branch: str
    head_repository: str | None

    @classmethod
    def from_row(cls, repository: str, row: Record) -> PullRequest:
        return cls(
            repository,
            row["number"],
            row["headRefOid"],
            timestamp(row["createdAt"]),
            timestamp(row["mergedAt"]),
            row["headRefName"],
            (row["headRepository"] or {}).get("nameWithOwner"),
        )

    def in_lifetime(self, value: str | None) -> bool:
        return value is not None and self.opened_at <= timestamp(value) <= self.merged_at

    def elapsed(self, value: datetime | None) -> float | None:
        return (value - self.opened_at).total_seconds() if value is not None else None


class Observation(NamedTuple):
    pr: PullRequest
    metrics: dict[str, Metric]
    observed_heads: tuple[str, ...]
    missing_sources: tuple[str, ...]


def timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("GitHub event timestamp has no timezone")
    return parsed.astimezone(UTC)


def duration(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None or end < start:
        return None
    return (end - start).total_seconds()


def gh_json(*args: str) -> Any:
    result = subprocess.run(
        ["gh", *args], capture_output=True, text=True, encoding="utf-8", check=True, timeout=90
    )
    return json.loads(result.stdout)


def rest_pages(path: str, key: str | None = None, **params: str) -> list[Record]:
    pages = gh_json(
        "api", f"{path}?{urlencode({'per_page': 100, **params})}", "--paginate", "--slurp"
    )
    return [row for page in pages for row in (page[key] if key else page)]


def force_pushes(pr: PullRequest) -> list[Record]:
    owner, repo = pr.repository.split("/")
    pages = gh_json(
        "api",
        "graphql",
        "--paginate",
        "--slurp",
        "-f",
        f"query={FORCE_PUSH_QUERY}",
        "-f",
        f"owner={owner}",
        "-f",
        f"repo={repo}",
        "-F",
        f"number={pr.number}",
    )
    return [
        row
        for page in pages
        for row in page["data"]["repository"]["pullRequest"]["timelineItems"]["nodes"]
    ]


def observed_heads(pr: PullRequest, reviews: list[Record], pushes: list[Record]) -> set[str]:
    heads = {pr.final_head}
    heads.update(row["commit_id"] for row in reviews if row.get("commit_id"))
    for row in pushes:
        for field in ("beforeCommit", "afterCommit"):
            if row.get(field):
                heads.add(row[field]["oid"])
    return heads


def run_attributed(pr: PullRequest, row: Record, known_heads: set[str]) -> bool:
    if not pr.in_lifetime(row.get("created_at")) or row.get("event") != "pull_request":
        return False
    linked = row.get("pull_requests", [])
    if linked:
        return any(item["number"] == pr.number for item in linked)
    # For merged PRs the API often omits pull_requests. Use independently known
    # SHA, source repository and branch, never branch alone (names may be reused).
    return (
        row.get("head_sha") in known_heads
        and row.get("head_branch") == pr.head_branch
        and pr.head_repository is not None
        and (row.get("head_repository") or {}).get("full_name") == pr.head_repository
    )


def prior_attempts(path: str, run: Record) -> list[Record]:
    return [
        gh_json("api", f"{path}/actions/runs/{run['id']}/attempts/{number}")
        for number in range(1, run["run_attempt"])
    ]


def final_required_check(
    pr: PullRequest, required_check: str, checks: list[Record] | None
) -> Record | None:
    """Return only the last successful required-check state observed before merge."""
    required = [
        row
        for row in checks or []
        if row["name"] == required_check and pr.in_lifetime(row.get("completed_at"))
    ]
    check = max(required, key=lambda r: (timestamp(r["completed_at"]), r["id"]), default=None)
    return check if check and check["conclusion"] == "success" else None


def attempt_key(run: Record) -> tuple[int, int]:
    return run["id"], run["run_attempt"]


def check_run_id(job: Record) -> int | None:
    match = CHECK_RUN_URL.search(job.get("check_run_url") or "")
    return int(match[1]) if match else None


def job_timings(check: Record | None, jobs: list[Record]) -> tuple[Metric, Metric]:
    """Longest individual job queue and execution before the matching required check.

    A skipped job does not use a runner. Other jobs with incomplete timing evidence
    make the affected aggregate unavailable, not an apparent zero.
    """
    if check is None:
        return None, None
    gate = next((job for job in jobs if check_run_id(job) == check["id"]), None)
    if (
        not gate
        or gate.get("conclusion") != "success"
        or not gate.get("completed_at")
        or timestamp(gate["completed_at"]) != timestamp(check["completed_at"])
    ):
        return None, None
    completed = timestamp(gate["completed_at"])
    queues: list[Metric] = []
    executions: list[Metric] = []
    for job in jobs:
        if job.get("conclusion") == "skipped":
            continue
        if not job.get("completed_at"):
            return None, None  # cannot determine whether this job preceded the gate
        end = timestamp(job["completed_at"])
        if end > completed:
            continue
        created = timestamp(job["created_at"]) if job.get("created_at") else None
        started = timestamp(job["started_at"]) if job.get("started_at") else None
        queues.append(duration(created, started))
        executions.append(duration(started, end))

    def maximum(values: list[Metric]) -> Metric:
        return (
            max(value for value in values if value is not None)
            if values and None not in values
            else None
        )

    return maximum(queues), maximum(executions)


def cancellation_cause(annotations: list[Record]) -> str:
    """Classify only explicit failure annotation messages, not timing or head changes."""
    evidence: set[str] = set()
    for annotation in annotations:
        if annotation.get("annotation_level") != "failure":
            continue
        message = (annotation.get("message") or "").strip()
        if SUPERSESSION.fullmatch(message):
            evidence.add("supersession")
        elif INFRA_FAILURE.match(message):
            evidence.add("infrastructure")
    return evidence.pop() if len(evidence) == 1 else "unknown"


def completed_in_lifetime(pr: PullRequest, run: Record) -> bool:
    return run.get("status") == "completed" and pr.in_lifetime(run.get("updated_at"))


def collect(pr: PullRequest, required_check: str) -> Observation:
    """Fetch paginated read-only GitHub records, retaining unavailable sources."""
    missing: list[str] = []

    def fetch(source: str, function: Any, *args: Any, **kwargs: Any) -> list[Record] | None:
        try:
            return function(*args, **kwargs)
        except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError):
            missing.append(source)
            return None

    path = f"repos/{pr.repository}"
    reviews = fetch("reviews", rest_pages, f"{path}/pulls/{pr.number}/reviews")
    pushes = fetch("force pushes", force_pushes, pr)
    lifetime_reviews = [r for r in reviews or [] if pr.in_lifetime(r.get("submitted_at"))]
    lifetime_pushes = [r for r in pushes or [] if pr.in_lifetime(r.get("createdAt"))]
    heads = observed_heads(pr, lifetime_reviews, lifetime_pushes)
    commits = fetch("PR commits", rest_pages, f"{path}/pulls/{pr.number}/commits")
    # A PR commit is not necessarily a head. A same-source workflow run on
    # that SHA can corroborate an ordinary push that left no force-push event.
    candidate_heads = heads | {row["sha"] for row in commits or []}
    runs = fetch(
        "workflow runs",
        rest_pages,
        f"{path}/actions/runs",
        "workflow_runs",
        event="pull_request",
        branch=pr.head_branch,
        created=f"{pr.opened_at.isoformat()}..{pr.merged_at.isoformat()}",
    )
    attributed = [r for r in runs or [] if run_attributed(pr, r, candidate_heads)]
    heads.update(r["head_sha"] for r in attributed)
    # A run explicitly linked to this PR can supply a previously unknown head;
    # reconsider empty-link runs for those newly established heads.
    attributed = [r for r in runs or [] if run_attributed(pr, r, candidate_heads | heads)]
    attempts = []
    for run in attributed:
        attempts.append(run)
        if run["run_attempt"] > 1:
            earlier = fetch(f"prior attempts:{run['id']}", prior_attempts, path, run)
            attempts.extend(earlier or [])
    statuses: dict[str, list[Record]] = {}
    for head in sorted(heads):
        rows = fetch(f"statuses:{head}", rest_pages, f"{path}/commits/{head}/statuses")
        if rows is not None:
            statuses[head] = rows
    checks = fetch(
        "final-head checks",
        rest_pages,
        f"{path}/commits/{pr.final_head}/check-runs",
        "check_runs",
        filter="all",
    )
    check = final_required_check(pr, required_check, checks)
    run_match = RUN_URL.search(check.get("details_url") or "") if check else None
    timing_jobs: list[Record] = []
    cancellation_causes: dict[tuple[int, int], str] = {}
    for run in attempts:
        run_id, number = attempt_key(run)
        cancelled = run.get("conclusion") == "cancelled" and completed_in_lifetime(pr, run)
        gate_candidate = (
            run_match is not None
            and str(run_id) == run_match[1]
            and run["head_sha"] == pr.final_head
        )
        if not (cancelled or gate_candidate):
            continue
        jobs = fetch(
            f"jobs:{run_id}/{number}",
            rest_pages,
            f"{path}/actions/runs/{run_id}/attempts/{number}/jobs",
            "jobs",
        )
        if jobs is None:
            continue
        if gate_candidate and check and any(check_run_id(job) == check["id"] for job in jobs):
            timing_jobs = jobs
        if cancelled:
            annotations: list[Record] = []
            complete = True
            for job in jobs:
                if job.get("conclusion") != "cancelled":
                    continue
                check_id = check_run_id(job)
                if check_id is None:
                    complete = False
                    continue
                rows = fetch(
                    f"annotations:{check_id}",
                    rest_pages,
                    f"{path}/check-runs/{check_id}/annotations",
                )
                if rows is None:
                    complete = False
                else:
                    annotations.extend(rows)
            if complete:
                cancellation_causes[attempt_key(run)] = cancellation_cause(annotations)
    metrics = measure(
        pr,
        required_check,
        lifetime_reviews,
        lifetime_pushes,
        statuses,
        checks,
        attempts,
        heads,
        timing_jobs,
        cancellation_causes,
    )
    if reviews is None:
        metrics["approval_s"] = None
    if pushes is None:
        metrics["force_pushes"] = None
    if len(statuses) != len(heads):
        metrics["review_rounds_observed"] = None
        metrics["declared_rebases_observed"] = None
    if runs is None or any(source.startswith("prior attempts:") for source in missing):
        # A missing historical attempt could have started or completed before
        # merge; we cannot substitute the run's current attempt number.
        for metric in (
            "ci_repeats_observed",
            "ci_cancellations_observed",
            "supersession_cancellations",
            "unknown_cancellations",
            "infra_cancellations_observed",
            "infra_cancellations",
        ):
            metrics[metric] = None
    return Observation(pr, metrics, tuple(sorted(heads)), tuple(missing))


def measure(
    pr: PullRequest,
    required_check: str,
    reviews: list[Record],
    pushes: list[Record],
    statuses: dict[str, list[Record]],
    checks: list[Record] | None,
    runs: list[Record],
    heads: set[str],
    jobs: list[Record] | None = None,
    cancellation_causes: dict[tuple[int, int], str] | None = None,
) -> dict[str, Metric]:
    rounds = {
        row["id"]: (head, row)
        for head, rows in statuses.items()
        for row in rows
        if row["context"] == REVIEW_CONTEXT
        and row["state"] in {"success", "failure"}
        and pr.in_lifetime(row.get("created_at"))
    }
    first_review = min((timestamp(row["created_at"]) for _, row in rounds.values()), default=None)
    final_statuses = [
        row
        for row in statuses.get(pr.final_head, [])
        if row["context"] == REVIEW_CONTEXT and pr.in_lifetime(row.get("created_at"))
    ]
    latest = max(final_statuses, key=lambda r: (timestamp(r["created_at"]), r["id"]), default=None)
    reviewed = timestamp(latest["created_at"]) if latest and latest["state"] == "success" else None
    approval = min(
        (
            timestamp(row["submitted_at"])
            for row in reviews
            if row["state"] == "APPROVED"
            and row.get("commit_id") == pr.final_head
            and pr.in_lifetime(row.get("submitted_at"))
        ),
        default=None,
    )
    check = final_required_check(pr, required_check, checks)
    ci = timestamp(check["completed_at"]) if check else None
    queue, execution = job_timings(check, jobs or [])
    review_elapsed, ci_elapsed = pr.elapsed(reviewed), pr.elapsed(ci)
    first_gate = ci_wait = review_wait = None
    if review_elapsed is not None and ci_elapsed is not None:
        first_gate = min(review_elapsed, ci_elapsed)
        ci_wait = max(ci_elapsed - review_elapsed, 0)
        review_wait = max(review_elapsed - ci_elapsed, 0)

    attempts = Counter[tuple[int, str]]()
    for row in runs:
        # The first attempt is enqueued at creation; later attempts are
        # attributable to the lifetime only if their own start is observed.
        event_at = row["created_at"] if row["run_attempt"] == 1 else row.get("run_started_at")
        if pr.in_lifetime(event_at):
            attempts[row["workflow_id"], row["head_sha"]] += 1
    repeats = sum(n - 1 for n in attempts.values())
    completed_runs = [r for r in runs if completed_in_lifetime(pr, r)]
    cause_counts = Counter(
        (cancellation_causes or {}).get(attempt_key(r), "unknown")
        for r in completed_runs
        if r.get("conclusion") == "cancelled"
    )
    infra = (
        None if cause_counts["unknown"] or not completed_runs else cause_counts["infrastructure"]
    )
    return {
        "first_review_observed_s": pr.elapsed(first_review),
        "final_review_s": review_elapsed,
        "required_ci_s": ci_elapsed,
        "approval_s": pr.elapsed(approval),
        "merge_s": pr.elapsed(pr.merged_at),
        "queue_s": queue,
        "execution_s": execution,
        "opening_to_first_gate_s": first_gate,
        "ci_after_review_s": ci_wait,
        "review_after_ci_s": review_wait,
        "after_review_and_ci_s": duration(max(reviewed, ci), pr.merged_at)
        if reviewed and ci
        else None,
        "review_rounds_observed": len(rounds),
        "head_changes_lower_bound": len(heads) - 1,
        "force_pushes": len({r["id"] for r in pushes}),
        "declared_rebases_observed": sum(
            row["state"] == "success"
            and (row.get("description") or "").startswith("Rebase of reviewed ")
            for _, row in rounds.values()
        ),
        "ci_repeats_observed": repeats if runs else None,
        "ci_cancellations_observed": sum(cause_counts.values()) if runs else None,
        "supersession_cancellations": cause_counts["supersession"] if runs else None,
        "unknown_cancellations": cause_counts["unknown"] if runs else None,
        "infra_cancellations_observed": cause_counts["infrastructure"] if runs else None,
        "infra_cancellations": infra,
    }


METRICS = {
    "first_review_observed_s": "Opening → first observed review result (min)",
    "final_review_s": "Opening → passing final-head review (min)",
    "required_ci_s": "Opening → successful final-head required CI (min)",
    "approval_s": "Opening → first recorded final-head approval (min)",
    "merge_s": "Opening → merge (min)",
    "queue_s": "Longest individual job queue before/including required check (min)",
    "execution_s": "Longest individual job execution before/including required check (min)",
    "opening_to_first_gate_s": "Opening → first of CI and final review passing (min)",
    "ci_after_review_s": "Additional CI wait after review passed (min)",
    "review_after_ci_s": "Additional review wait after CI passed (min)",
    "after_review_and_ci_s": "Both review and CI passed → merge (min)",
    "review_rounds_observed": "Observed terminal review statuses",
    "head_changes_lower_bound": "Distinct observed heads minus one (lower bound)",
    "force_pushes": "Timeline force-push events",
    "declared_rebases_observed": "Observed review statuses declaring a rebase",
    "ci_repeats_observed": "Observed extra CI attempts on the same workflow/head",
    "ci_cancellations_observed": "Observed cancelled CI attempts",
    "supersession_cancellations": "Observed cancellations attributed to concurrency supersession",
    "unknown_cancellations": "Observed cancellations of unknown cause",
    "infra_cancellations_observed": "Observed cancellations with explicit infrastructure evidence",
    "infra_cancellations": "Cancellations attributed to infrastructure (unknown cause → missing)",
}


def percentile(sorted_values: list[float], quantile: float) -> float:
    """Linear interpolation at (n-1)*quantile, including for small cohorts."""
    index = (len(sorted_values) - 1) * quantile
    lower = math.floor(index)
    upper = math.ceil(index)
    return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * (index - lower)


def summary(observations: list[Observation], metric: str) -> Record:
    divisor = 60 if metric.endswith("_s") else 1
    values = sorted(
        value / divisor for row in observations if (value := row.metrics[metric]) is not None
    )
    return {
        "n": len(values),
        "missing": len(observations) - len(values),
        **{
            label: percentile(values, q) if values else None
            for label, q in (("p50", 0.5), ("p90", 0.9), ("p95", 0.95))
        },
    }


def recommendations(observations: list[Observation]) -> list[str]:
    candidates = {
        "opening_to_first_gate_s": (
            "Inspect initial head preparation, CI job timings and review work; "
            "this interval cannot be attributed to a single cause."
        ),
        "ci_after_review_s": "Inspect CI queue and execution timings, then target the slow jobs.",
        "review_after_ci_s": "Inspect review scheduling after CI passed.",
        "after_review_and_ci_s": "Inspect final approval and merge handoff delays.",
    }
    # Compare mutually exclusive, non-overlapping intervals on the same PRs.
    # The first interval may contain concurrent work; its attribution is unknown.
    paired = [
        r for r in observations if all(r.metrics[metric] is not None for metric in candidates)
    ]
    ranked = {key: summary(paired, key)["p50"] for key in candidates}
    known = {key: value for key, value in ranked.items() if value is not None}
    result = []
    if known:
        longest = max(known, key=known.__getitem__)
        result.append(
            f"On {len(paired)} paired observations, "
            "the largest non-overlapping interval median was "
            f"{METRICS[longest]} ({known[longest]:.1f}). {candidates[longest]}"
        )
        if longest == "opening_to_first_gate_s":
            first_ci = sum(bool(r.metrics["review_after_ci_s"]) for r in paired)
            first_review = sum(bool(r.metrics["ci_after_review_s"]) for r in paired)
            result.append(
                f"CI passed first on {first_ci}, review first on {first_review}, "
                f"tied on {len(paired) - first_ci - first_review}; "
                "these are milestones, not causes."
            )
    else:
        result.append("Not enough paired CI/review evidence to rank delays.")
    if any(r.metrics["ci_repeats_observed"] for r in observations):
        result.append("Inspect repeated same-head attempts to separate test failures from reruns.")
    if any(r.metrics["infra_cancellations_observed"] for r in observations):
        result.append("Investigate cancellation attempts with explicit infrastructure evidence.")
    if any(r.metrics["unknown_cancellations"] for r in observations):
        result.append(
            "Capture evidence of unclassified cancellation causes before attributing them."
        )
    result.append("These observations do not justify relaxing review, approval or merge rules.")
    return result


def report(repository: str, required_check: str, observations: list[Observation]) -> str:
    rows = sorted(observations, key=lambda row: (row.pr.merged_at, row.pr.number))
    midpoint = len(rows) // 2
    lines = [
        f"# Private maintainer report: {repository}",
        "",
        f"{len(rows)} merged PRs (newest opened, then sorted by merge time). "
        f"Required check: `{required_check}`.",
    ]
    if rows:
        lines.append(
            f"Merge interval: {rows[0].pr.merged_at.isoformat()} "
            f"to {rows[-1].pr.merged_at.isoformat()}."
        )
    lines.extend(
        [
            "",
            "Percentiles use linear interpolation. Trend columns compare merge-ordered halves; "
            "n is the observed sample size. Missing includes unavailable/not applicable data.",
            "",
            "| Metric | n | Missing | P50 | P90 | P95 | Older P50 (n) | Recent P50 (n) |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )

    def fmt(value: Metric) -> str:
        return "—" if value is None else f"{value:.2f}"

    for metric, name in METRICS.items():
        all_rows = summary(rows, metric)
        older = summary(rows[:midpoint], metric)
        recent = summary(rows[midpoint:], metric)
        lines.append(
            f"| {name} | {all_rows['n']} | {all_rows['missing']} | "
            f"{fmt(all_rows['p50'])} | {fmt(all_rows['p90'])} | {fmt(all_rows['p95'])} | "
            f"{fmt(older['p50'])} ({older['n']}) | {fmt(recent['p50'])} ({recent['n']}) |"
        )
    failures = Counter(source.split(":")[0] for row in rows for source in row.missing_sources)
    lines.extend(
        [
            "",
            "## Coverage and interpretation",
            "",
            "- Opening/merge times and final SHA come from GitHub's merged PR list. "
            "Open and unmerged PRs are excluded.",
            "- Review statuses, approvals and required check completions are limited to the PR "
            "lifetime. Final-head approval is a recorded approval, not proof of CODEOWNER "
            "approval; absent approvals may not have been required.",
            "- Head changes/review rounds are observed lower bounds; ordinary pushes without "
            "corroborating CI, unavailable old SHAs and deleted records aren't exhaustive. "
            "Force-pushes alone do not establish rebases; declared rebases come from review status "
            "descriptions.",
            "- CI runs are attributed by explicit PR links or known SHA plus source "
            "repository/branch. Unattributed runs are omitted. The required CI metric uses the "
            "named final-head check, not any passing job.",
            "- Job queue is created → started; execution is started → completed. Both metrics "
            "are the maximum individual non-skipped job duration before or including the exact "
            "required check in its matched attempt. Jobs may run in parallel; do not add these "
            "maxima or interpret them as total workflow or critical-path time. Waiting before "
            "job creation is not measured. Missing timestamps, jobs or links produce missing "
            "measurements, not zero.",
            "- Historical attempts are fetched separately. Cancellation classification uses "
            "explicit failure annotations from cancelled jobs: supersession by a higher priority "
            "request or explicit infrastructure failure. Unclassified/conflicting/unavailable "
            "cause evidence remains unknown; confirmed counts are lower bounds. The infrastructure "
            "total is missing when any cancellation cause is unknown.",
            "- Opening-to-gate milestones overlap. Recommendations rank only opening to the first "
            "passing milestone, residual waits for the other gate, and time after both passed. "
            "Initial elapsed time is not attributed to a single cause; the final interval may "
            "include approval, stale-head or other merge waiting.",
            "- Failed source fetches: "
            f"{', '.join(f'{k}={v}' for k, v in sorted(failures.items())) or 'none'}.",
            "",
            "## Recommendations",
            "",
            *[f"- {r}" for r in recommendations(rows)],
        ]
    )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default="spot64", help="Organisation repository name")
    parser.add_argument(
        "--limit", type=int, default=30, help="Maximum merged PRs, newest opened first"
    )
    parser.add_argument("--required-check", help="Override the name of the required CI check")
    args = parser.parse_args()
    repo = args.repo.removeprefix(f"{ORG}/")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", repo) or repo in {".", ".."} or args.limit < 1:
        parser.error("Specify an organisation repository and positive limit")
    required_check = args.required_check or REQUIRED_CHECKS.get(repo)
    if not required_check:
        parser.error("Specify --required-check for this repository")
    repository = f"{ORG}/{repo}"
    items = gh_json(
        "pr",
        "list",
        "--repo",
        repository,
        "--state",
        "merged",
        "--limit",
        str(args.limit),
        "--json",
        "number,createdAt,mergedAt,headRefOid,headRefName,headRepository",
    )
    observations = [collect(PullRequest.from_row(repository, row), required_check) for row in items]
    print(report(repository, required_check, observations))


if __name__ == "__main__":
    main()

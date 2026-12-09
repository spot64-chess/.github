#!/usr/bin/env python3
"""Report live organisation maintenance work locally; never publish or change GitHub state."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from scripts import governance_drift as drift
from scripts import spot64_coord as coord
from scripts import spot64_pr_lifecycle as lifecycle

DEFAULT_STATE = Path.home() / ".local" / "state" / "spot64" / "maintenance-briefing.json"
SECTIONS = (
    "Ready PRs",
    "Review blockers",
    "CI blockers",
    "Approval / merge blockers",
    "Owner requests",
    "Machine requests",
    "Stale claims",
    "Inactive PRs",
    "Issue dependencies",
    "Release health",
    "Governance drift / stale evidence",
)
Record = dict[str, Any]


@dataclass
class Report:
    entries: dict[str, list[str]] = field(default_factory=lambda: {key: [] for key in SECTIONS})
    missing: list[str] = field(default_factory=list)

    def add(self, section: str, text: str) -> None:
        self.entries[section].append(text)

    def fetch[T](self, source: str, operation: Callable[[], T]) -> T | None:
        try:
            return operation()
        except (SystemExit, subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError):
            # CLI stderr and malformed payloads can disclose private references.
            # Only report our own source label, never raw errors or response text.
            self.missing.append(source)
            return None

    def extend(self, other: Report) -> None:
        for section, entries in other.entries.items():
            self.entries[section].extend(entries)
        self.missing.extend(other.missing)


def api(path: str) -> Record:
    result: Record = json.loads(coord.gh("api", path, timeout=30))
    return result


def pages(path: str, key: str | None = None) -> list[Record]:
    raw = coord.gh("api", "--paginate", "--slurp", path, timeout=60)
    return [row for page in json.loads(raw) for row in (page[key] if key else page)]


def public_repositories() -> set[str]:
    return {
        row["full_name"].lower()
        for row in pages(f"orgs/{coord.ORG}/repos?type=public&per_page=100")
        if row.get("private") is False and not row.get("archived")
    }


def ticket_url(ref: coord.Ticket, kind: str = "issues") -> str:
    return f"https://github.com/{ref.repo}/{kind}/{ref.number}"


def same_repo_link(repo: str, candidate: object, fallback: str) -> str:
    prefix = f"https://github.com/{repo}/"
    if (
        isinstance(candidate, str)
        and candidate.startswith(prefix)
        and re.fullmatch(
            r"(?:pull|issues)/\d+(?:#(?:issuecomment|pullrequestreview)-\d+)?"
            r"|actions/runs/\d+(?:/job/\d+)?"
            r"|runs/\d+"
            r"|releases/(?:tag/[\w.-]+|download/[\w.-]+/[\w.-]+)",
            candidate[len(prefix) :],
        )
    ):
        return candidate
    return fallback


def age(now: datetime, timestamp: str) -> timedelta:
    return now - lifecycle.timestamp(timestamp)


def failure_kind(annotations: list[Record], conclusion: str) -> str:
    cause = lifecycle.cancellation_cause(annotations)
    # A failure is not automatically a source-code defect. In particular, a
    # cancelled job without explicit evidence is not an infrastructure failure.
    source_failure = conclusion == "failure" and any(
        row.get("annotation_level") == "failure"
        and re.search(
            r"\b(?:assertionerror|test[s]? failed|lint(?:ing)? failed|compilation failed|"
            r"type check(?:ing)? failed|syntaxerror)\b",
            str(row.get("message", "")),
            re.IGNORECASE,
        )
        for row in annotations
    )
    if source_failure and cause == "unknown":
        return "source/check failure"
    if source_failure:
        return f"mixed {cause} and source/check failure evidence"
    return cause if cause != "unknown" else "cause unknown"


def failed_check(report: Report, ref: coord.Ticket, check: Record, link: str) -> str:
    conclusion = str(check["conclusion"])
    annotations = report.fetch(
        f"{link} annotations",
        lambda: pages(f"repos/{ref.repo}/check-runs/{check['id']}/annotations"),
    )
    return failure_kind(annotations or [], conclusion)


def current_reviews(reviews: list[Record]) -> list[Record]:
    """A comment alone never clears a changes-requested or approval decision."""
    latest: dict[str, Record] = {}
    for review in reviews:
        if review.get("state") in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            latest[review["user"]["login"].lower()] = review
    return list(latest.values())


def inspect_pr(report: Report, ref: coord.Ticket, pr: Record) -> None:
    link = ticket_url(ref, "pull")
    path = f"repos/{ref.repo}"
    # GitHub may calculate mergeability asynchronously. Unknown never means ready.
    head = pr["head"]["sha"]
    checks_link = f"{link}/checks"
    status_link = f"https://github.com/{ref.repo}/commit/{head}/checks"
    reviews = report.fetch(f"{link} reviews", lambda: pages(f"{path}/pulls/{ref.number}/reviews"))
    statuses = report.fetch(
        f"{link} head statuses", lambda: pages(f"{path}/commits/{head}/statuses?per_page=100")
    )
    checks = report.fetch(
        f"{link} head checks",
        lambda: pages(f"{path}/commits/{head}/check-runs?filter=latest&per_page=100", "check_runs"),
    )
    decisions = current_reviews(reviews or [])
    changes = [row for row in decisions if row["state"] == "CHANGES_REQUESTED"]
    review = next(
        (row for row in statuses or [] if row["context"] == lifecycle.REVIEW_CONTEXT), None
    )
    review_ok = review is not None and review.get("state") == "success" and not changes
    if reviews is None:
        review_ok = False
    if review is None or review.get("state") != "success":
        state = review.get("state", "unknown") if review else "missing/unknown"
        target = same_repo_link(ref.repo, review.get("target_url") if review else None, status_link)
        report.add("Review blockers", f"{link}: exact-head spot64/review {state}; {target}")
    for row in changes:
        target = same_repo_link(ref.repo, row.get("html_url"), link)
        report.add("Review blockers", f"{link}: changes requested; {target}")

    required = lifecycle.REQUIRED_CHECKS.get(ref.repo.split("/", 1)[1])
    required_runs = [row for row in checks or [] if row["name"] == required]
    ci_ok = len(required_runs) == 1 and required_runs[0].get("conclusion") == "success"
    if not ci_ok:
        target = checks_link
        if len(required_runs) == 1:
            check = required_runs[0]
            state = check.get("conclusion") or check.get("status")
            target = same_repo_link(ref.repo, check.get("html_url"), checks_link)
        else:
            state = "missing/ambiguous" if required else "required check policy unknown"
        report.add("CI blockers", f"{link}: {required or 'CI'} {state}; {target}")
        for check in checks or []:
            if check.get("conclusion") not in {
                "failure",
                "cancelled",
                "timed_out",
                "startup_failure",
            }:
                continue
            target = same_repo_link(ref.repo, check.get("html_url"), checks_link)
            cause = failed_check(report, ref, check, target)
            report.add("CI blockers", f"{link}: {check['conclusion']} ({cause}); {target}")

    merge_state = pr.get("mergeable_state")
    if pr.get("requested_reviewers") or pr.get("requested_teams"):
        report.add("Owner requests", f"{link}: outstanding reviewer/team request(s); {link}/files")
    allowed_base = pr["base"]["ref"] == "main" or (
        ref.repo == f"{coord.ORG}/spot64" and re.fullmatch(r"release/\d+\.\d+", pr["base"]["ref"])
    )
    if pr.get("draft") or not allowed_base:
        report.add("Approval / merge blockers", f"{link}: draft or non-landing base")
    elif merge_state != "clean" or pr.get("mergeable") is not True:
        # REST mergeability is GitHub's protection verdict (including CODEOWNERS).
        # It does not independently explain which protection is blocking the PR.
        state = merge_state if merge_state else "unknown"
        explanation = (
            "approval or other branch protection unresolved"
            if state == "blocked" and ci_ok and review_ok
            else "GitHub merge state"
        )
        report.add("Approval / merge blockers", f"{link}: {explanation}: {state}")
        if state == "unknown":
            report.missing.append(f"{link} mergeability")
    elif ci_ok and review_ok:
        latest = report.fetch(f"{link} current head", lambda: api(f"{path}/pulls/{ref.number}"))
        if (
            latest is not None
            and latest.get("state") == "open"
            and latest["head"]["sha"] == head
            and latest["base"]["ref"] == pr["base"]["ref"]
            and not latest.get("draft")
            and latest.get("mergeable_state") == "clean"
            and latest.get("mergeable") is True
        ):
            report.add(
                "Ready PRs", f"{link}: GitHub clean, exact-head CI and review passed ({head})"
            )
        else:
            report.missing.append(f"{link} changed or unavailable during readiness confirmation")


def inspect_ticket(item: Record, visible: set[str], now: datetime, inactive: timedelta) -> Report:
    report = Report()
    ref = coord.api_ticket(item)
    is_pr = "pull_request" in item
    link = ticket_url(ref, "pull" if is_pr else "issues")
    old = age(now, item["updated_at"]) >= inactive
    if old and coord.holders(item):
        report.add(
            "Stale claims", f"{link}: claimed; no ticket activity since {item['updated_at']}"
        )
    if old and is_pr:
        report.add("Inactive PRs", f"{link}: no activity since {item['updated_at']}")

    labels = [label["name"] for label in item["labels"]]
    asks = sorted(label for label in labels if label.startswith(("needs:", "needs-test:")))
    if asks:
        comments = report.fetch(f"{link} request comments", lambda: coord.issue_comments(ref))
        for label in asks:
            target = label.split(":", 1)[1]
            if label.startswith("needs-test:"):
                request = coord.latest_trusted_comment(comments or [])
            else:
                request, _ = coord.latest_request(comments or [], target)
            known = (
                {coord.os_of(machine) for machine in drift.MACHINES}
                if label.startswith("needs-test:")
                else drift.MACHINES
            )
            if target not in known:
                target = "unknown recipient"
            request_link = same_repo_link(
                ref.repo, request.get("html_url") if request else None, link
            )
            detail = request_link if request else "no trusted request available; do not act"
            report.add("Machine requests", f"{link}: {target}; {detail}")

    if is_pr:
        pr = report.fetch(
            f"{link} merge state", lambda: api(f"repos/{ref.repo}/pulls/{ref.number}")
        )
        if pr is not None:
            if pr.get("state") != "open":
                report.missing.append(f"{link} changed during collection")
            else:
                inspect_pr(report, ref, pr)
    else:
        blockers = report.fetch(
            f"{link} dependencies", lambda: coord.dependencies(ref, "blocked_by")
        )
        for blocker in blockers or []:
            blocked_by = coord.api_ticket(blocker)
            other = ticket_url(blocked_by) if blocked_by.repo in visible else "omitted dependency"
            report.add("Issue dependencies", f"{link}: blocked by {other}")
    return report


def inspect_releases(report: Report, now: datetime) -> None:
    repo = f"{coord.ORG}/spot64"
    link = f"https://github.com/{repo}/releases"
    releases = report.fetch(link, lambda: pages(f"repos/{repo}/releases?per_page=100"))
    if releases is None:
        return
    published = sorted(
        (row for row in releases if not row["draft"] and row.get("published_at")),
        key=lambda row: lifecycle.timestamp(row["published_at"]),
        reverse=True,
    )
    for channel in ("Stable", "Preview"):
        release = next(
            (
                row
                for row in published
                if (
                    not row["prerelease"] if channel == "Stable" else "-preview." in row["tag_name"]
                )
            ),
            None,
        )
        if release is None:
            report.add("Release health", f"{channel}: no published release found; {link}")
            continue
        target = same_repo_link(repo, release.get("html_url"), link)
        assets = release.get("assets", [])
        feed = (
            "feed present"
            if any(row["name"] == "latest.json" for row in assets)
            else "feed missing"
        )
        receipt = next((row for row in assets if "receipt" in row["name"].lower()), None)
        verification = "published verification receipt unavailable; publication metadata only"
        if receipt:
            receipt_link = same_repo_link(repo, receipt.get("browser_download_url"), target)
            verification = f"receipt available (not validated): {receipt_link}"
        stale = (
            " (stale)"
            if channel == "Preview" and age(now, release["published_at"]) >= timedelta(days=2)
            else ""
        )
        report.add(
            "Release health",
            f"{channel}: published {release['published_at']}{stale}; "
            f"{feed}; {target}; {verification}",
        )


def collect(now: datetime, include_private: bool, inactive: timedelta) -> Report:
    report = Report()
    public = report.fetch("public repository discovery", public_repositories)
    all_repos = (
        report.fetch("repository discovery", coord.repositories) if include_private else public
    )
    visible = set(all_repos or ()) | set(public or ())
    # Collect only visible repositories. Dependencies are separately redacted.
    items: list[Record] = []
    for repo in sorted(visible):
        link = f"https://github.com/{repo}/issues"
        rows = report.fetch(link, lambda: pages(f"repos/{repo}/issues?state=open&per_page=100"))
        items.extend(rows or [])

    def inspect(item: Record) -> Report:
        observed = Report()
        source = ticket_url(coord.api_ticket(item))
        result = observed.fetch(source, lambda: inspect_ticket(item, visible, now, inactive))
        if result is not None:
            observed.extend(result)
        return observed

    with ThreadPoolExecutor(max_workers=6) as pool:
        for result in pool.map(inspect, items):
            report.extend(result)
    if f"{coord.ORG}/spot64" in visible:
        inspect_releases(report, now)
    else:
        report.missing.append("release repository coverage")
    findings = report.fetch("governance audit", drift.collect)
    for finding in findings or []:
        if finding.scope == drift.PRIVATE_SCOPE:
            if include_private:
                report.missing.append("private governance enforcement is unverified")
            continue
        scope = finding.scope.split(":", 1)[0]
        if scope != coord.ORG and f"{coord.ORG}/{scope}" not in visible:
            continue
        if finding.state == "unknown":
            report.missing.append(f"governance: {finding.scope} {finding.check}")
        if finding.state != "compliant":
            state = "stale/unverified" if finding.state == "unknown" else finding.state
            report.add(
                "Governance drift / stale evidence",
                f"{finding.scope}: {finding.check}: {state}; {finding.source}",
            )
    return report


def local_state(path: Path) -> Path:
    path = path.expanduser().resolve()
    if any((parent / ".git").exists() for parent in path.parents):
        raise ValueError("state path must be outside a Git checkout")
    return path


def state_values(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    values = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(values, dict) or values.keys() - {"public", "authorised"}:
        raise ValueError("invalid timestamp state")
    result: dict[str, str] = {}
    for scope, value in values.items():
        if not isinstance(value, str):
            raise ValueError("invalid timestamp")
        lifecycle.timestamp(value)
        result[scope] = value
    return result


def previous_success(path: Path, scope: str) -> datetime | None:
    value = state_values(path).get(scope)
    return lifecycle.timestamp(value) if value is not None else None


def save_success(path: Path, scope: str, now: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    values = state_values(path)
    values[scope] = now.isoformat()
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump(values, handle)
            handle.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def render(
    report: Report,
    now: datetime,
    last: datetime | None,
    stale_after: timedelta,
    *,
    mode: str,
    scope: str,
    summary: bool,
) -> str:
    stale = last is None or now - last >= stale_after or last > now
    lines = [
        f"Maintenance briefing ({mode}; {scope} scope; local only)",
        f"Observed: {now.isoformat()}",
        f"Coverage: {'PARTIAL' if report.missing else 'complete'}; "
        f"last success: {last.isoformat() if last else 'never'} ({'stale' if stale else 'fresh'})",
    ]
    for section, entries in report.entries.items():
        lines.append(f"{section}: {len(entries)}")
        if not summary:
            lines.extend(f"  {entry}" for entry in sorted(entries))
    if report.missing:
        lines.append(
            f"Unavailable sources: {len(report.missing)} (empty sections are not clearance)"
        )
        if not summary:
            lines.extend(f"  {entry}" for entry in sorted(report.missing))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("session-start", "periodic"), default="session-start")
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE)
    parser.add_argument(
        "--include-private", action="store_true", help="Authorised local private use only"
    )
    parser.add_argument("--summary", action="store_true", help="Counts only")
    parser.add_argument("--inactive-days", type=int, default=7)
    parser.add_argument("--stale-hours", type=int, default=24)
    args = parser.parse_args(argv)
    if args.inactive_days <= 0 or args.stale_hours <= 0:
        parser.error("age thresholds must be positive")
    scope = "authorised" if args.include_private else "public"
    try:
        path = local_state(args.state)
    except (ValueError, OSError, TypeError):
        parser.error("state path must be outside a Git checkout")
    now = datetime.now(UTC)
    report = collect(now, args.include_private, timedelta(days=args.inactive_days))
    try:
        last = previous_success(path, scope)
    except (ValueError, OSError, TypeError):
        last = None
        report.missing.append("unreadable local last-success state")
    if not report.missing:
        try:
            completed = datetime.now(UTC)
            save_success(path, scope, completed)
            now = last = completed
        except (ValueError, OSError, TypeError):
            report.missing.append("local last-success state write")
    print(
        render(
            report,
            now,
            last,
            timedelta(hours=args.stale_hours),
            mode=args.mode,
            scope=scope,
            summary=args.summary,
        )
    )
    return int(bool(report.missing))


if __name__ == "__main__":
    raise SystemExit(main())

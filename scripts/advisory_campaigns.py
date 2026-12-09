#!/usr/bin/env python3
"""Bounded, read-only advisory campaign reporting. No issue or release mutations."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from scripts.maintenance_briefing import DEFAULT_STATE, previous_success

ORG = "spot64-chess"
WORKFLOW = "advisory-campaigns.yml"
REGISTRY = Path(__file__).with_suffix(".json")
HISTORY_LIMIT = 8
FINDING_LIMIT = 40


@dataclass(frozen=True)
class Campaign:
    id: str
    repo: str
    visibility: str
    location: str
    cadence_days: int
    grace_days: int
    scope: str
    findings: str
    command: list[str] | None = None
    workflow: str | None = None


def registry(include_private: bool = False) -> list[Campaign]:
    return [
        Campaign(**row)
        for row in json.loads(REGISTRY.read_text(encoding="utf-8"))
        if include_private or row["visibility"] == "public"
    ]


def read_api(endpoint: str) -> Any:
    try:
        result = subprocess.run(
            ["gh", "api", "--method", "GET", endpoint],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        # Never echo API errors, even for authenticated private calls.
        return None


@dataclass(frozen=True)
class Run:
    created: datetime
    result: str
    url: str
    finished: datetime
    event: str = "schedule"


@dataclass(frozen=True)
class History:
    runs: list[Run]
    complete: bool = True
    results_complete: bool = True
    manual_complete: bool = True


def timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


def schedule_state(campaign: Campaign, history: History, now: datetime) -> str:
    scheduled = [run for run in history.runs if run.event == "schedule"]
    if not scheduled:
        return "never run" if history.complete else "unknown"
    elapsed = now - max(run.created for run in scheduled)
    cadence = timedelta(days=campaign.cadence_days)
    if elapsed > cadence + timedelta(days=campaign.grace_days):
        return "missed" if history.complete else "unknown"
    if elapsed > cadence:
        return "late" if history.complete else "unknown"
    return "on time"


def result_of(row: dict[str, Any]) -> str:
    if row.get("status") != "completed":
        return "pending"
    if row.get("conclusion") == "success":
        return "success"
    return "failed"


def job_result(row: dict[str, Any]) -> str:
    result = result_of(row)
    if result == "success" and any(
        step.get("name") == "Record partial coverage" and step.get("conclusion") == "success"
        for step in row.get("steps", [])
    ):
        return "partial"
    return result


def workflow_history(
    repo: str, workflow: str, job_names: tuple[str, ...] = ()
) -> dict[str, History]:
    names = job_names or (workflow,)
    observations: dict[str, list[Run]] = {name: [] for name in names}
    results_complete = dict.fromkeys(names, True)
    events_complete = {}
    rows: list[tuple[str, dict[str, Any]]] = []
    for event in ("schedule", "workflow_dispatch"):
        response = read_api(
            f"repos/{ORG}/{repo}/actions/workflows/{workflow}/runs"
            f"?branch=main&event={event}&per_page={HISTORY_LIMIT}"
        )
        available = isinstance(response, dict) and isinstance(response.get("workflow_runs"), list)
        events_complete[event] = available
        if available:
            rows.extend((event, row) for row in response["workflow_runs"])
    for event, row in rows:
        run_id = int(row["id"])
        url = f"https://github.com/{ORG}/{repo}/actions/runs/{run_id}"
        created = timestamp(row["created_at"])
        finished = timestamp(row["updated_at"])
        if not job_names:
            observations[workflow].append(Run(created, result_of(row), url, finished, event))
            continue
        jobs = read_api(f"repos/{ORG}/{repo}/actions/runs/{run_id}/jobs?per_page=100&filter=all")
        for name in job_names:
            available = isinstance(jobs, dict)
            match = (
                max(
                    (job for job in jobs.get("jobs", []) if job["name"] == name),
                    key=lambda job: (job.get("run_attempt", 1), job["id"]),
                    default=None,
                )
                if available
                else None
            )
            if not available or jobs.get("total_count", 0) > 100:
                results_complete[name] = False
            if match is None:
                result = result_of(row)
                # A workflow failure before job creation is still a failed collection;
                # workflow success alone cannot prove the missing job succeeded.
                if result == "success":
                    result = "unknown"
                results_complete[name] = False
                observations[name].append(Run(created, result, url, finished, event))
            else:
                observations[name].append(
                    Run(
                        created, job_result(match), f"{url}/job/{int(match['id'])}", finished, event
                    )
                )
    # The newest eight scheduled runs establish recency even if there are older runs.
    # A missing success within that window is explicitly reported as unobserved.
    return {
        name: History(
            observations[name],
            events_complete["schedule"],
            results_complete[name],
            events_complete["workflow_dispatch"],
        )
        for name in names
    }


def describe(campaign: Campaign, history: History, now: datetime) -> str:
    scheduled = [run for run in history.runs if run.event == "schedule"]
    manual = [run for run in history.runs if run.event == "workflow_dispatch"]
    latest = max(scheduled, key=lambda run: run.created, default=None)
    latest_manual = max(manual, key=lambda run: run.created, default=None)
    success = max(
        (run for run in history.runs if run.result in {"success", "partial"}),
        key=lambda run: run.finished,
        default=None,
    )
    state = schedule_state(campaign, history, now)
    coverage = (
        "complete history" if history.complete and history.results_complete else "partial history"
    )
    if latest:
        coverage = f"{coverage}; latest collection {latest.result}"
    if campaign.id == "ci-reliability":
        coverage += "; intentional bounded run/log sample"
    elif campaign.id == "architecture-ui":
        coverage += "; UI measurements, CI reliability and live advisories separate"
    last = (
        f"{success.finished.date()} ({success.result}) {success.url}"
        if success
        else "none observed"
    )
    recent = f"{latest.result} {latest.url}" if latest else "none observed"
    manual_status = (
        f"{latest_manual.result} {latest_manual.url} ({len(manual)} observed)"
        if latest_manual
        else "none observed"
        if history.manual_complete
        else "unavailable"
    )
    return (
        f"{campaign.id}: {campaign.cadence_days}d + {campaign.grace_days}d grace; "
        f"{state}; last success: {last}; latest: {recent}; latest manual: {manual_status}; "
        f"coverage: {coverage}"
    )


def status(include_private: bool, private_schedule: str | None) -> None:
    campaigns = registry(include_private)
    names = tuple(c.id for c in campaigns if c.location == "scheduled")
    histories = workflow_history(".github", WORKFLOW, names)
    now = datetime.now(UTC)
    for campaign in campaigns:
        source = ""
        if campaign.location == "scheduled":
            history = histories[campaign.id]
            source = f"https://github.com/{ORG}/.github/actions/workflows/{WORKFLOW}"
        elif campaign.workflow:
            history = workflow_history(campaign.repo, campaign.workflow)[campaign.workflow]
            source = (
                f"https://github.com/{ORG}/{campaign.repo}/actions/workflows/{campaign.workflow}"
            )
        elif campaign.visibility == "private" and campaign.location == "existing schedule":
            if private_schedule:
                repo, workflow = private_schedule.split("/", 1)
                history = workflow_history(repo, workflow)[workflow]
                source = f"https://github.com/{ORG}/{repo}/actions/workflows/{workflow}"
            else:
                history = History([], False)
        elif campaign.id == "lifecycle-briefing":
            try:
                last = previous_success(DEFAULT_STATE, "public")
            except (OSError, ValueError, TypeError):
                last = None
            history = History(
                [Run(last, "success", "(local timestamp)", last)] if last else [], bool(last)
            )
            source = f"https://github.com/{ORG}/.github/blob/main/scripts/maintenance_briefing.py"
        else:
            source = f" Run `{' '.join(campaign.command)}`." if campaign.command else ""
            print(
                f"{campaign.id}: {campaign.cadence_days}d suggested cadence; maintainer on-demand; "
                f"last success and failure not recorded; coverage unknown.{source}"
            )
            continue
        print(f"{describe(campaign, history, now)}{f'; source: {source}' if source else ''}")


@dataclass(frozen=True)
class Finding:
    fingerprint: str
    detail: str
    links: tuple[str, ...] = ()
    priority: int = 2
    title_terms: tuple[str, ...] = ()
    known: bool = False


def deduplicate(findings: list[Finding]) -> list[Finding]:
    merged: dict[str, Finding] = {}
    for finding in findings:
        previous = merged.get(finding.fingerprint)
        if previous is None:
            merged[finding.fingerprint] = finding
        else:
            merged[finding.fingerprint] = Finding(
                finding.fingerprint,
                previous.detail,
                tuple(sorted(set(previous.links) | set(finding.links))),
                min(previous.priority, finding.priority),
                previous.title_terms,
                previous.known or finding.known,
            )
    return list(merged.values())


def public_links(text: str) -> tuple[str, ...]:
    return tuple(
        sorted(
            set(
                re.findall(
                    r"https://github\.com/spot64-chess/(?:spot64|website|\.github)/"
                    r"(?:issues/\d+|actions/runs/\d+(?:/job/\d+)?)",
                    text,
                )
            )
        )
    )


def stable_key(prefix: str, *parts: str) -> str:
    identity = "\0".join(parts)
    return f"{prefix}:{hashlib.sha256(identity.encode()).hexdigest()[:16]}"


def known_issue_links(finding: Finding, issues: list[dict[str, Any]], repo: str) -> tuple[str, ...]:
    """Like the source architecture report, require an exact ID or specific evidence."""
    marker = re.compile(rf"(?<![\w:.-]){re.escape(finding.fingerprint)}(?![\w:.-])")
    links = set()
    prefix = f"https://github.com/{ORG}/{repo}/issues/"
    for issue in issues:
        url = issue.get("html_url", "")
        if "pull_request" in issue or not re.fullmatch(re.escape(prefix) + r"\d+", url):
            continue
        title = str(issue.get("title", ""))
        text = f"{title}\n{issue.get('body') or ''}"
        if marker.search(text) or (
            finding.title_terms
            and all(term.casefold() in title.casefold() for term in finding.title_terms)
        ):
            links.add(url)
    return tuple(sorted(links))


def track_findings(findings: list[Finding], repo: str) -> tuple[list[Finding], str, bool]:
    issues = read_api(f"repos/{ORG}/{repo}/issues?state=open&per_page=100")
    if not isinstance(issues, list):
        return findings, "Known issues: unavailable", True
    result = []
    for finding in deduplicate(findings):
        links = known_issue_links(finding, issues, repo)
        result.append(
            Finding(
                finding.fingerprint,
                finding.detail,
                tuple(sorted(set(finding.links) | set(links))),
                finding.priority,
                finding.title_terms,
                bool(links),
            )
        )
    return (
        result,
        f"Known issues: {sum(f.known for f in result)} matched; first 100 source rows at most",
        len(issues) == 100,
    )


CI_CLASS = {
    "infrastructure": (1, "Inspect infrastructure failure evidence."),
    "infrastructure/runner unacquired": (1, "Inspect runner capacity evidence."),
    "cancellation/infrastructure": (1, "Inspect infrastructure cancellation evidence."),
    "cancellation/unknown": (2, "Inspect unexplained cancellation."),
    "source/test failure evidence": (0, "Inspect observed failed test evidence."),
}


def reliability_report(text: str) -> tuple[list[str], list[Finding], bool]:
    coverage: list[str] = []
    partial = False
    unavailable = re.search(r"^Unavailable fetches \((\d+)\):", text, re.M)
    partial |= unavailable is None or int(unavailable[1]) != 0
    coverage.append(f"Unavailable fetches: {unavailable[1] if unavailable else 'unknown'}")
    scopes = list(
        re.finditer(r"^(ci|desktop)\.yml (PR|main): (\d+)/(\d+) matching runs$", text, re.M)
    )
    for match in scopes:
        coverage.append(match[0])
        # The registered run limit deliberately samples the matching history.
    partial |= len(scopes) != 4
    logs = re.search(r"^Test job logs: (\d+)/(\d+) eligible \(requested (\d+);", text, re.M)
    if logs:
        fetched, eligible, requested = map(int, logs.groups())
        coverage.append(
            f"Test logs: {fetched}/{eligible} fetched, {requested} requested (bounded sample)."
        )
        if fetched < requested:
            partial = True
            coverage.append(
                f"{requested - fetched} requested logs unreadable; "
                "failed-test entries may be missing."
            )
    else:
        partial = True
        coverage.append("Test log coverage unknown; failed-test entries may be missing.")
    counts = re.search(r"^Runs=\d+; observed attempts=\d+; rerun attempts=\d+;", text, re.M)
    if counts:
        coverage.append(counts[0])
    gaps = re.search(
        r"^Jobs unavailable for (\d+) attempts; unknown job selection for (\d+) attempts",
        text,
        re.M,
    )
    if gaps:
        coverage.append(gaps[0])
        partial |= int(gaps[1]) > 0
    outcome_line = re.search(r"^Job outcomes: (.*)$", text, re.M)
    if outcome_line:
        # Unknown failures lack exact source job links; retain their count without
        # inventing a cause or treating absent logs as evidence of absence.
        for category in (
            "failure/unknown",
            "gate failure (derived)",
            "source/test failure evidence",
        ):
            count = re.search(rf"'{re.escape(category)}': (\d+)", outcome_line[1])
            if count:
                coverage.append(f"Job outcomes: {category}={count[1]}")
    findings = []
    superseded = set()
    for match in re.finditer(r"^- (\d+)/\d+ (.+?): ([^;\n]+); job (\d+)$", text, re.M):
        run, name, classification, job = match.groups()
        if classification == "cancellation/supersession":
            superseded.add(job)
            continue
        category = classification.removesuffix(" (runner not acquired)")
        if category not in CI_CLASS:
            continue
        priority, detail = CI_CLASS[category]
        link = f"https://github.com/{ORG}/spot64/actions/runs/{run}/job/{job}"
        findings.append(
            Finding(
                stable_key("ci", name, classification),
                f"{classification}: {detail}",
                (link,),
                priority,
                (name, category),
            )
        )
    coverage.append(
        f"Routine supersession cancellations: {len(superseded)} (not individual findings)."
    )
    failed_tests: dict[str, set[str]] = {}
    failed_jobs: dict[str, set[str]] = {}
    for match in re.finditer(r"^- (\d+)/\d+ (.+?) \(job (\d+)\): (.+)$", text, re.M):
        run, name, job, test = match.groups()
        failed_tests.setdefault(name, set()).add(test)
        failed_jobs.setdefault(name, set()).add(
            f"https://github.com/{ORG}/spot64/actions/runs/{run}/job/{job}"
        )
    # A large burst of failed tests in one job must not crowd out distinct
    # infrastructure or cancellation problems in the bounded advisory.
    for name, tests in failed_tests.items():
        findings.append(
            Finding(
                stable_key("ci", name, "source/test failure evidence"),
                f"source/test failure evidence: inspect {len(tests)} distinct failed tests "
                "in the linked job logs.",
                tuple(sorted(failed_jobs[name])),
                0,
                (name, "test failure"),
            )
        )
    for match in re.finditer(
        r"^- (.+?) [0-9a-f]{40} (.+?): (\d+)/\d+ failed → "
        r"(\d+)/\d+ passed; test step\(s\) (.+)$",
        text,
        re.M,
    ):
        workflow, name, left, right, steps = match.groups()
        findings.append(
            Finding(
                stable_key("ci:retry", workflow, name, steps),
                "Flaky-outcome candidate: compare failed and passed steps; not proof of flakiness.",
                tuple(
                    f"https://github.com/{ORG}/spot64/actions/runs/{run}" for run in (left, right)
                ),
                0,
                (name, "flaky"),
            )
        )
    return coverage, findings, partial


def architecture_report(text: str) -> tuple[list[str], list[Finding], bool]:
    data = json.loads(text)
    coverage = [f"{key}: {value}" for key, value in data["coverage"].items()]
    partial = any(
        "unavailable" in value.lower()
        for key, value in data["coverage"].items()
        if key not in {"CI reliability", "Live dependency advisories", "UI"}
    )
    coverage.append("UI, CI reliability and online advisories are separate evidence sources.")
    findings = []
    for group in ("new", "tracked", "unverified", "accepted"):
        for row in data[group]:
            # Stable producer IDs, not arbitrary issue bodies or subprocess diagnostics.
            fingerprint = str(row["id"])
            links = public_links(" ".join(row["open_issues"]))
            findings.append(
                Finding(
                    fingerprint,
                    f"{group} ({row['priority']}): {fingerprint}",
                    links,
                    known=group == "tracked",
                )
            )
    return coverage, findings, partial


def site_report(campaign: Campaign, text: str, code: int) -> tuple[list[str], list[Finding], bool]:
    findings = []
    partial = code == 2
    for line in text.splitlines():
        state, _, detail = line.partition(": ")
        if state in {"UNAVAILABLE", "PENDING"}:
            partial = True
        elif state in {"STALE", "MISSED", "FAILED", "MISSING", "INVALID_LINK"}:
            # Public check output is derived from trusted main and public GitHub metadata.
            # Do not republish arbitrary URLs or source text in diagnostic messages.
            stable = re.sub(r"\b[0-9a-f]{40}\b", "<revision>", line)
            stable = re.sub(r"\d{4}-\d{2}-\d{2}T[\d:.+-]+", "<time>", stable)
            # Normalise release versions, as a recurring stale link is the same finding.
            stable = re.sub(r"\bv\d+\.\d+\.\d+(?:-[\w.]+)?\b", "<version>", stable)
            terms: tuple[str, ...] = ()
            if campaign.id == "deployed-docs" and state in {"MISSED", "FAILED"}:
                terms = ("pages", "schedule" if state == "MISSED" else "failed")
            elif campaign.id == "release-links" and state == "INVALID_LINK":
                terms = ("release", "invalid link")
            findings.append(
                Finding(
                    stable_key(campaign.id, stable),
                    f"{state}: inspect the registered public check for this observation.",
                    public_links(detail),
                    title_terms=terms,
                )
            )
    if code == 1 and not findings:
        findings.append(
            Finding(
                campaign.id,
                "Report found a defect; rerun the registered command to inspect the evidence.",
            )
        )
    return [f"Source report exit: {code}; 0=current, 1=findings, 2=unverified."], findings, partial


def render_report(
    campaign: Campaign,
    coverage: list[str],
    findings: list[Finding],
    partial: bool,
    revision: str = "main",
) -> str:
    unique = sorted(deduplicate(findings), key=lambda f: (f.known, f.priority, f.fingerprint))
    lines = [
        f"# {campaign.id}",
        "",
        f"Scope: {campaign.scope}",
        "",
        f"Coverage: {'partial' if partial else 'complete within registered scope'}",
        "",
    ]
    lines.extend(f"- {line}" for line in coverage)
    shown = min(FINDING_LIMIT, len(unique))
    lines += [
        "",
        f"Advisory findings: {len(unique)} ({sum(f.known for f in unique)} tracked); "
        f"{shown} shown, {len(unique) - shown} omitted.",
        "",
    ]
    for finding in unique[:FINDING_LIMIT]:
        issue_links = [link for link in finding.links if "/issues/" in link]
        evidence = [link for link in finding.links if link not in issue_links]
        tracking = "tracked; " if finding.known else ""
        lines.append(
            f"- `{finding.fingerprint}`: {tracking}{finding.detail[:400]} "
            f"{' '.join(issue_links[:3] + evidence[:5])}"
        )
    source = next(arg for arg in campaign.command or [] if arg.endswith(".py"))
    lines += [
        "",
        f"Source: https://github.com/{ORG}/{campaign.repo}/blob/{revision}/{source}",
        f"Reproduce: `{' '.join(campaign.command or [])}`",
        "",
        "Review evidence manually; no changes are applied.",
    ]
    return "\n".join(lines) + "\n"


def collect_public(campaign_id: str, checkout_root: Path, output: Path) -> int:
    campaign = next(
        (c for c in registry() if c.id == campaign_id and c.location == "scheduled"), None
    )
    if campaign is None or campaign.command is None:
        raise ValueError("not a scheduled public campaign")
    checkout = checkout_root / campaign.repo
    try:
        revision = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=checkout,
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        ).stdout.strip()
        if not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise ValueError("unverified source revision")
        result = subprocess.run(
            campaign.command,
            cwd=checkout,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=480,
        )
        if campaign.id == "ci-reliability" and result.returncode == 0:
            coverage, findings, partial = reliability_report(result.stdout)
        elif campaign.id == "architecture-ui" and result.returncode == 0:
            coverage, findings, partial = architecture_report(result.stdout)
        elif campaign.repo == "website" and result.returncode in (0, 1, 2):
            coverage, findings, partial = site_report(campaign, result.stdout, result.returncode)
        else:
            raise ValueError("source report failed")
        if campaign.id != "architecture-ui":
            findings, tracking, tracking_partial = track_findings(findings, campaign.repo)
            coverage.append(tracking)
            partial |= tracking_partial
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        output.write_text(
            f"# {campaign.id}\n\nCollection failed; rerun the registered command locally. "
            "No source output published.\n",
            encoding="utf-8",
        )
        return 1
    output.write_text(
        render_report(campaign, coverage, findings, partial, revision), encoding="utf-8"
    )
    return 2 if partial else 0


def security(repositories: list[str]) -> None:
    for repo in repositories:
        rows = read_api(f"repos/{ORG}/{repo}/dependabot/alerts?state=open&per_page=100")
        if not isinstance(rows, list):
            print(f"{repo}: unavailable; requires authorised alert access.")
            continue
        print(f"{repo}: {len(rows)} open alerts observed (bounded to 100; private only).")
        for alert in rows:
            print(
                f"- {repo}:dependabot:{int(alert['number'])} https://github.com/{ORG}/{repo}/security/dependabot/{int(alert['number'])}"
            )
    print("Remediation requires maintainer approval; no changes were applied.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    report = commands.add_parser("status")
    report.add_argument("--include-private", action="store_true")
    report.add_argument("--private-schedule", help="Authorised repo/workflow.yml, local only")
    collect = commands.add_parser("collect-public")
    collect.add_argument("campaign")
    collect.add_argument("--checkout-root", type=Path, required=True)
    collect.add_argument("--output", type=Path, required=True)
    private = commands.add_parser("security")
    private.add_argument("--include-private", action="store_true", required=True)
    private.add_argument("repositories", nargs="+", help="Explicit authorised repository names")
    args = parser.parse_args()
    if getattr(args, "include_private", False) and os.environ.get("GITHUB_ACTIONS") == "true":
        parser.error("private output is local-only")
    if args.command == "status":
        if args.private_schedule and (
            not args.include_private
            or not re.fullmatch(r"[\w.-]+/[\w.-]+\.ya?ml", args.private_schedule)
            or args.private_schedule.split("/", 1)[0] in {".", ".."}
        ):
            parser.error("private schedule requires explicit local opt-in and repo/workflow.yml")
        status(args.include_private, args.private_schedule)
        return 0
    if args.command == "security":
        if any(
            not re.fullmatch(r"[\w.-]+", repo) or repo in {".", ".."} for repo in args.repositories
        ):
            parser.error("provide repository names only")
        security(args.repositories)
        return 0
    return collect_public(args.campaign, args.checkout_root, args.output)


if __name__ == "__main__":
    raise SystemExit(main())

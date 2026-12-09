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


@dataclass(frozen=True)
class History:
    runs: list[Run]
    complete: bool = True


def timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


def schedule_state(campaign: Campaign, history: History, now: datetime) -> str:
    if not history.runs:
        return "never run" if history.complete else "unknown"
    elapsed = now - max(run.created for run in history.runs)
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
    rows = read_api(
        f"repos/{ORG}/{repo}/actions/workflows/{workflow}/runs"
        f"?branch=main&event=schedule&per_page={HISTORY_LIMIT}"
    )
    if not isinstance(rows, dict) or not isinstance(rows.get("workflow_runs"), list):
        return {name: History([], False) for name in names}
    observations: dict[str, list[Run]] = {name: [] for name in names}
    complete: dict[str, bool] = dict.fromkeys(names, True)
    for row in rows["workflow_runs"]:
        run_id = int(row["id"])
        url = f"https://github.com/{ORG}/{repo}/actions/runs/{run_id}"
        created = timestamp(row["created_at"])
        finished = timestamp(row["updated_at"])
        if not job_names:
            observations[workflow].append(Run(created, result_of(row), url, finished))
            continue
        jobs = read_api(f"repos/{ORG}/{repo}/actions/runs/{run_id}/jobs?per_page=100&filter=all")
        for name in job_names:
            if not isinstance(jobs, dict):
                complete[name] = False
                continue
            match = max(
                (job for job in jobs.get("jobs", []) if job["name"] == name),
                key=lambda job: (job.get("run_attempt", 1), job["id"]),
                default=None,
            )
            if jobs.get("total_count", 0) > 100:
                complete[name] = False
            if match is None:
                result = "pending" if result_of(row) == "pending" else "unknown"
                complete[name] = False
                observations[name].append(Run(created, result, url, finished))
            else:
                observations[name].append(
                    Run(created, job_result(match), f"{url}/job/{int(match['id'])}", finished)
                )
    # The newest eight scheduled runs establish recency even if there are older runs.
    # A missing success within that window is explicitly reported as unobserved.
    return {name: History(observations[name], complete[name]) for name in names}


def describe(campaign: Campaign, history: History, now: datetime) -> str:
    latest = max(history.runs, key=lambda run: run.created, default=None)
    success = max(
        (run for run in history.runs if run.result in {"success", "partial"}),
        key=lambda run: run.finished,
        default=None,
    )
    state = schedule_state(campaign, history, now)
    coverage = "complete history" if history.complete else "partial history"
    if latest:
        coverage = f"{coverage}; latest collection {latest.result}"
    last = (
        f"{success.finished.date()} ({success.result}) {success.url}"
        if success
        else "none observed"
    )
    recent = f"{latest.result} {latest.url}" if latest else "none observed"
    return (
        f"{campaign.id}: {campaign.cadence_days}d + {campaign.grace_days}d grace; "
        f"{state}; last success: {last}; latest: {recent}; coverage: {coverage}"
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
        partial |= int(match[3]) != int(match[4])
    partial |= len(scopes) != 4
    logs = re.findall(r": (\d+)/(\d+) fetched; (\d+) with recognized durations", text)
    fetched = sum(int(row[0]) for row in logs)
    eligible = sum(int(row[1]) for row in logs)
    coverage.append(
        f"Test logs: {fetched}/{eligible} fetched; bounded sampling; job/step evidence otherwise."
    )
    partial |= fetched < eligible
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
        partial |= int(gaps[1]) > 0 or int(gaps[2]) > 0
    # Exact attempt/job identifiers are stable; never copy arbitrary log or annotation text.
    findings = []
    for match in re.finditer(r"^- (\d+)/(\d+) .+?(?:; job (\d+)| \(job (\d+)\):)", text, re.M):
        run, attempt = match[1], match[2]
        job = match[3] or match[4]
        link = f"https://github.com/{ORG}/spot64/actions/runs/{run}/job/{job}"
        findings.append(
            Finding(
                f"ci:{run}:{attempt}:{job}",
                "Inspect failed-test, cancellation or infrastructure evidence for this job.",
                (link,),
            )
        )
    for match in re.finditer(r"(\d+)/(\d+) failed → (\d+)/(\d+) passed;", text):
        left, right = match[1], match[3]
        findings.append(
            Finding(
                f"ci:retry:{left}:{match[2]}:{right}:{match[4]}",
                "Compare failed and passed attempts; a test-step retry candidate "
                "is not proof of flakiness.",
                tuple(
                    f"https://github.com/{ORG}/spot64/actions/runs/{run}" for run in (left, right)
                ),
            )
        )
    return coverage, findings, partial


def architecture_report(text: str) -> tuple[list[str], list[Finding], bool]:
    data = json.loads(text)
    coverage = [f"{key}: {value}" for key, value in data["coverage"].items()]
    partial = any("unavailable" in value.lower() for value in data["coverage"].values())
    findings = []
    for group in ("new", "tracked", "unverified", "accepted"):
        for row in data[group]:
            # Stable producer IDs, not arbitrary issue bodies or subprocess diagnostics.
            fingerprint = str(row["id"])
            links = public_links(" ".join(row["open_issues"]))
            findings.append(
                Finding(fingerprint, f"{group} ({row['priority']}): {fingerprint}", links)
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
            identity = hashlib.sha256(stable.encode()).hexdigest()[:16]
            findings.append(
                Finding(
                    f"{campaign.id}:{identity}",
                    f"{state}: inspect the registered public check for this observation.",
                    public_links(detail),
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
    unique = deduplicate(findings)
    lines = [
        f"# {campaign.id}",
        "",
        f"Scope: {campaign.scope}",
        "",
        f"Coverage: {'partial' if partial else 'complete'}",
        "",
    ]
    lines.extend(f"- {line}" for line in coverage)
    lines += ["", f"Advisory findings: {len(unique)} (first {FINDING_LIMIT} shown).", ""]
    for finding in unique[:FINDING_LIMIT]:
        lines.append(
            f"- `{finding.fingerprint}`: {finding.detail[:400]} {' '.join(finding.links[:5])}"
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
        ):
            parser.error("private schedule requires explicit local opt-in and repo/workflow.yml")
        status(args.include_private, args.private_schedule)
        return 0
    if args.command == "security":
        if any(not re.fullmatch(r"[\w.-]+", repo) for repo in args.repositories):
            parser.error("provide repository names only")
        security(args.repositories)
        return 0
    return collect_public(args.campaign, args.checkout_root, args.output)


if __name__ == "__main__":
    raise SystemExit(main())

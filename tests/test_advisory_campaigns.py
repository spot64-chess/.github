from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from scripts import advisory_campaigns as campaigns

NOW = datetime(2026, 12, 9, tzinfo=UTC)
CI = next(c for c in campaigns.registry() if c.id == "ci-reliability")


def run(days: int, result: str = "success") -> campaigns.Run:
    date = NOW - timedelta(days=days)
    return campaigns.Run(
        date, result, f"https://github.com/spot64-chess/.github/actions/runs/{days}", date
    )


@pytest.mark.parametrize(
    ("runs", "complete", "expected"),
    [
        ([run(7)], True, "on time"),
        ([run(8)], True, "late"),
        ([run(10)], True, "missed"),
        ([], True, "never run"),
        ([], False, "unknown"),
        ([run(10)], False, "unknown"),
    ],
)
def test_schedule_state(runs: list[campaigns.Run], complete: bool, expected: str) -> None:
    assert campaigns.schedule_state(CI, campaigns.History(runs, complete), NOW) == expected


def test_recent_failure_preserves_last_success() -> None:
    message = campaigns.describe(CI, campaigns.History([run(1, "failed"), run(8)]), NOW)
    assert "on time" in message
    assert "last success: 2026-12-01" in message
    assert "latest: failed" in message


def test_partial_completion_is_distinguished_from_complete_coverage() -> None:
    message = campaigns.describe(CI, campaigns.History([run(1, "partial")]), NOW)
    assert "last success: 2026-12-08 (partial)" in message
    assert "latest collection partial" in message


def test_workflow_status_only_uses_scheduled_default_branch_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def api(endpoint: str) -> dict[str, Any]:
        calls.append(endpoint)
        if "/workflows/" in endpoint:
            return {
                "workflow_runs": [
                    {
                        "id": 123,
                        "created_at": NOW.isoformat(),
                        "updated_at": NOW.isoformat(),
                        "status": "completed",
                        "conclusion": "failure",
                    }
                ]
            }
        return {
            "jobs": [
                {
                    "id": 456,
                    "name": CI.id,
                    "status": "completed",
                    "conclusion": "success",
                    "steps": [{"name": "Record partial coverage", "conclusion": "success"}],
                }
            ]
        }

    monkeypatch.setattr(campaigns, "read_api", api)
    result = campaigns.workflow_history(".github", campaigns.WORKFLOW, (CI.id,))[CI.id]
    assert "branch=main&event=schedule" in calls[0]
    assert result.runs[0].result == "partial"
    assert result.runs[0].url.endswith("/runs/123/job/456")
    assert "branch=main&event=workflow_dispatch" in calls[1]


def test_startup_failure_and_missing_job_history_preserve_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def row(run_id: int, days: int, conclusion: str) -> dict[str, Any]:
        date = (NOW - timedelta(days=days)).isoformat()
        return {
            "id": run_id,
            "created_at": date,
            "updated_at": date,
            "status": "completed",
            "conclusion": conclusion,
        }

    def api(endpoint: str) -> Any:
        if "event=schedule" in endpoint:
            return {"workflow_runs": [row(123, 10, "startup_failure"), row(234, 20, "success")]}
        if "event=workflow_dispatch" in endpoint:
            return {"workflow_runs": [row(345, 1, "success")]}
        if "/runs/123/" in endpoint:
            return {"jobs": []}
        if "/runs/345/" in endpoint:
            return {
                "jobs": [{"id": 456, "name": CI.id, "status": "completed", "conclusion": "success"}]
            }
        return None

    monkeypatch.setattr(campaigns, "read_api", api)
    result = campaigns.workflow_history(".github", campaigns.WORKFLOW, (CI.id,))[CI.id]
    message = campaigns.describe(CI, result, NOW)
    assert "missed" in message
    assert "latest: failed" in message
    assert "partial history" in message
    assert "latest manual: success" in message
    assert "last success: 2026-12-08" in message


def test_failed_job_lookup_does_not_erase_latest_successful_run_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def api(endpoint: str) -> Any:
        if "event=schedule" in endpoint:
            return {
                "workflow_runs": [
                    {
                        "id": days,
                        "created_at": (NOW - timedelta(days=days)).isoformat(),
                        "updated_at": NOW.isoformat(),
                        "status": "completed",
                        "conclusion": "success",
                    }
                    for days in (10, 20)
                ]
            }
        if "event=workflow_dispatch" in endpoint:
            return {"workflow_runs": []}
        if "/runs/10/" in endpoint:
            return {
                "jobs": [{"id": 456, "name": CI.id, "status": "completed", "conclusion": "success"}]
            }
        return None

    monkeypatch.setattr(campaigns, "read_api", api)
    history = campaigns.workflow_history(".github", campaigns.WORKFLOW, (CI.id,))[CI.id]
    assert campaigns.schedule_state(CI, history, NOW) == "missed"
    assert not history.results_complete


def test_dedup_keeps_provenance_for_same_fingerprint() -> None:
    left = campaigns.Finding("stable-id", "inspect", ("one",))
    right = campaigns.Finding("stable-id", "inspect", ("two",))
    assert campaigns.deduplicate([left, right, left]) == [
        campaigns.Finding("stable-id", "inspect", ("one", "two"))
    ]


def test_status_default_never_discovers_private_sources(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[str] = []

    def api(endpoint: str) -> dict[str, Any]:
        calls.append(endpoint)
        return {"workflow_runs": []}

    monkeypatch.setattr(campaigns, "read_api", api)
    monkeypatch.setattr(campaigns, "previous_success", lambda *_: None)
    campaigns.status(False, None)
    message = capsys.readouterr().out
    private_ids = [c.id for c in campaigns.registry(True) if c.visibility == "private"]
    assert all(c not in message for c in private_ids)
    assert all("/.github/" in c or "/website/" in c for c in calls)


def test_public_collector_rejects_every_private_campaign(tmp_path: Path) -> None:
    for campaign in campaigns.registry(True):
        if campaign.visibility == "private":
            with pytest.raises(ValueError, match="not a scheduled public campaign"):
                campaigns.collect_public(campaign.id, tmp_path, tmp_path / "report.md")
    assert not (tmp_path / "report.md").exists()


@pytest.mark.parametrize(
    "argv",
    [
        ["advisory_campaigns", "status", "--include-private"],
        ["advisory_campaigns", "security", "--include-private", "restricted-repo"],
    ],
)
def test_workflow_cannot_opt_into_private_sources(
    argv: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr("sys.argv", argv)
    with pytest.raises(SystemExit) as error:
        campaigns.main()
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "private output is local-only" in captured.err
    assert "restricted-repo" not in captured.err


CI_REPORT = """ci.yml PR: 1/4 matching runs
ci.yml main: 1/1 matching runs
desktop.yml PR: 0/0 matching runs
desktop.yml main: 0/0 matching runs
Test job logs: 1/4 eligible (requested 1; unavailable or capped logs do not prove absence)
Unavailable fetches (0):
"""


def test_ci_classification_stable_dedup_and_priority() -> None:
    report = (
        CI_REPORT
        + """- 123/1 Python (job 456): sensitive-test-name
- 124/1 Python (job 457): sensitive-test-name
- 124/1 Python (job 457): another-sensitive-test
- 123/1 Python: infrastructure; job 458
- 124/1 Python: cancellation/supersession; job 459
- 125/1 Python: cancellation/supersession; job 460
"""
    )
    coverage, findings, partial = campaigns.reliability_report(report)
    text = campaigns.render_report(CI, coverage, findings, partial)
    assert not partial
    assert "Advisory findings: 2" in text
    assert "/runs/123/job/456" in text and "/runs/124/job/457" in text
    assert "sensitive-test-name" not in text
    assert "Routine supersession cancellations: 2" in text
    assert "2 distinct failed tests" in text
    assert "/job/459" not in text
    assert text.index("source/test failure evidence") < text.index("infrastructure:")
    other = campaigns.reliability_report(CI_REPORT + "- 999/1 Python (job 999): different-test\n")[
        1
    ]
    assert findings[-1].fingerprint == other[0].fingerprint


def test_unavailable_fetch_is_partial_independently_of_bounded_sampling() -> None:
    assert campaigns.reliability_report(CI_REPORT.replace("(0):", "(1):"))[2]
    coverage, _, partial = campaigns.reliability_report(
        CI_REPORT.replace("1/4 eligible", "0/4 eligible")
    )
    assert partial
    assert any("1 requested logs unreadable" in line for line in coverage)


@pytest.mark.parametrize(("text", "code"), [("", 2), ("PENDING: foo", 0), ("UNAVAILABLE: foo", 0)])
def test_site_unverified_is_partial(text: str, code: int) -> None:
    site = next(c for c in campaigns.registry() if c.id == "deployed-docs")
    assert campaigns.site_report(site, text, code)[2]


@pytest.mark.parametrize(
    "argv",
    [
        ["advisory_campaigns", "status", "--private-schedule", "restricted/freshness.yml"],
        ["advisory_campaigns", "security", "--include-private", "repo/../other"],
        ["advisory_campaigns", "security", "--include-private", ".."],
        [
            "advisory_campaigns",
            "status",
            "--include-private",
            "--private-schedule",
            "../freshness.yml",
        ],
    ],
)
def test_invalid_private_boundary_rejects_before_api(
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr("sys.argv", argv)
    monkeypatch.setattr(campaigns, "read_api", lambda _: pytest.fail("must not contact API"))
    with pytest.raises(SystemExit) as error:
        campaigns.main()
    assert error.value.code == 2


def test_known_issue_matching_and_actionable_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    finding = campaigns.Finding(
        "ci:stable", "inspect", priority=0, title_terms=("Python", "runner")
    )
    url = "https://github.com/spot64-chess/spot64/issues/123"
    monkeypatch.setattr(
        campaigns,
        "read_api",
        lambda _: [
            {"html_url": url, "title": "Python runner unavailable"},
            {"html_url": url + "4", "title": "Python formatting"},
            {"html_url": url + "5", "body": "ci:stable-other"},
        ],
    )
    found, _, partial = campaigns.track_findings([finding, finding], "spot64")
    assert not partial
    assert len(found) == 1 and found[0].links == (url,) and found[0].known
    text = campaigns.render_report(
        CI,
        [],
        found
        + [campaigns.Finding(f"p2:{i}", "lower priority") for i in range(45)]
        + [campaigns.Finding("urgent", "urgent failure", priority=0)],
        False,
    )
    assert "urgent failure" in text
    assert "7 omitted" in text


def test_site_issue_match_exact_fingerprint_and_stable_across_revisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = next(c for c in campaigns.registry() if c.id == "deployed-docs")
    source = f"STALE: product: deployed {'a' * 40}; expected {'b' * 40}"
    other = f"STALE: product: deployed {'c' * 40}; expected {'d' * 40}"
    findings = campaigns.site_report(site, source, 1)[1]
    assert findings[0].fingerprint == campaigns.site_report(site, other, 1)[1][0].fingerprint
    url = "https://github.com/spot64-chess/website/issues/12"
    fingerprint = findings[0].fingerprint
    monkeypatch.setattr(
        campaigns,
        "read_api",
        lambda _: [
            {"html_url": url, "body": f"Tracked finding: `{fingerprint}`"},
            {"html_url": url + "3", "body": f"{fingerprint}-other"},
        ],
    )
    tracked, _, partial = campaigns.track_findings(findings, "website")
    assert not partial
    assert tracked[0].known and tracked[0].links == (url,)


def test_architecture_known_issue_link_survives_without_issue_text() -> None:
    source = json.dumps(
        {
            "coverage": {"UI": "unavailable"},
            "new": [],
            "accepted": [],
            "unverified": [],
            "tracked": [
                {
                    "id": "boundary:example",
                    "priority": "P2",
                    "open_issues": ["https://github.com/spot64-chess/spot64/issues/123"],
                    "message": "untrusted text",
                }
            ],
        }
    )
    coverage, findings, partial = campaigns.architecture_report(source)
    assert not partial
    assert coverage[0] == "UI: unavailable"
    assert findings == [
        campaigns.Finding(
            "boundary:example",
            "tracked (P2): boundary:example",
            ("https://github.com/spot64-chess/spot64/issues/123",),
            known=True,
        )
    ]

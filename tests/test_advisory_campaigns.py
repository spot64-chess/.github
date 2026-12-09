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


def test_ci_partial_report_deduplicates_job_evidence_and_omits_untrusted_text() -> None:
    report = """ci.yml PR: 1/4 matching runs
ci.yml main: 1/1 matching runs
desktop.yml PR: 0/0 matching runs
desktop.yml main: 0/0 matching runs
- 123/1 Python (job 456): sensitive-test-name
- 123/1 Python: infrastructure; job 456
- group / Python: 0/1 fetched; 0 with recognized durations
Unavailable fetches (1):
"""
    coverage, findings, partial = campaigns.reliability_report(report)
    text = campaigns.render_report(CI, coverage, findings, partial)
    assert "Coverage: partial" in text
    assert "Advisory findings: 1" in text
    assert "/runs/123/job/456" in text
    assert "sensitive-test-name" not in text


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
    assert partial
    assert coverage == ["UI: unavailable"]
    assert findings == [
        campaigns.Finding(
            "boundary:example",
            "tracked (P2): boundary:example",
            ("https://github.com/spot64-chess/spot64/issues/123",),
        )
    ]

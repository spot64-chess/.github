from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts import governance_drift as drift
from scripts import maintenance_briefing as briefing
from scripts import spot64_coord as coord

NOW = datetime(2026, 2, 10, tzinfo=UTC)
OLD = "2026-01-01T00:00:00Z"
RECENT = "2026-02-09T00:00:00Z"
REPO = "spot64-chess/spot64"
PRIVATE = "spot64-chess/example-private"
HEAD = "a" * 40


def url(number: int, kind: str = "pull", repo: str = REPO) -> str:
    return f"https://github.com/{repo}/{kind}/{number}"


def ticket(
    number: int,
    *,
    pr: bool = False,
    repo: str = REPO,
    aged: bool = False,
    labels: tuple[str, ...] = (),
) -> briefing.Record:
    result = {
        "number": number,
        "repository_url": f"https://api.github.com/repos/{repo}",
        "updated_at": OLD if aged else RECENT,
        "labels": [{"name": label} for label in labels],
        "title": "Untrusted text that must not be reproduced",
    }
    if pr:
        result["pull_request"] = {}
    return result


def pull(**overrides: object) -> briefing.Record:
    return {
        "state": "open",
        "head": {"sha": HEAD},
        "base": {"ref": "main"},
        "mergeable": True,
        "mergeable_state": "clean",
        "draft": False,
        "requested_reviewers": [],
        "requested_teams": [],
        **overrides,
    }


def check(number: int, name: str = "Gate", conclusion: str = "success") -> briefing.Record:
    return {
        "id": number,
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "html_url": f"https://github.com/{REPO}/actions/runs/10/job/{number}",
    }


def job(number: int, step: str, conclusion: str = "failure") -> briefing.Record:
    return {
        "id": number,
        "run_id": 10,
        "run_attempt": 2,
        "check_run_url": f"https://api.github.com/repos/{REPO}/check-runs/{number}",
        "html_url": check(number)["html_url"],
        "conclusion": conclusion,
        "steps": [{"name": step, "conclusion": conclusion}],
    }


def test_queue_claims_blockers_privacy_and_releases(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        ticket(1, pr=True),
        ticket(2, pr=True, aged=True, labels=("machine:mac", "needs:mac-old")),
        ticket(3, pr=True),
        ticket(4, aged=True, labels=("machine:linux-5090",)),
        ticket(5),
    ]
    approved = [{"context": "spot64/review", "state": "success"}]
    paths: list[str] = []

    def pages(path: str, key: str | None = None) -> list[briefing.Record]:
        paths.append(path)
        if path.endswith("issues?state=open&per_page=100"):
            return rows if f"repos/{REPO}/" in path else [ticket(6, repo=PRIVATE)]
        if path.endswith("/reviews"):
            return (
                []
                if "/pulls/2/" not in path
                else [
                    {
                        "state": "CHANGES_REQUESTED",
                        "user": {"login": "owner"},
                        "html_url": url(2) + "#pullrequestreview-7",
                    },
                    {"state": "COMMENTED", "user": {"login": "owner"}},
                ]
            )
        if "/statuses?" in path:
            return approved if f"/{HEAD}/" in path or f"/{'c' * 40}/" in path else []
        if "/check-runs?" in path:
            if f"/{'b' * 40}/" in path:
                return [
                    check(2, conclusion="failure"),
                    check(3, "test", "cancelled"),
                    check(4, "lint", "failure"),
                ]
            return [check(1)]
        if path.endswith("/annotations"):
            return [
                {
                    "annotation_level": "failure",
                    "message": (
                        "The job was cancelled due to an infrastructure failure"
                        if "/3/" in path
                        else "Lint failed"
                        if "/4/" in path
                        else "Process completed with exit code 1"
                    ),
                }
            ]
        if "/releases?" in path:
            return [
                {"draft": True, "published_at": RECENT, "prerelease": False, "tag_name": "future"},
                {
                    "draft": False,
                    "published_at": OLD,
                    "prerelease": True,
                    "tag_name": "v1-preview.1",
                    "html_url": f"https://github.com/{REPO}/releases/tag/v1-preview.1",
                    "assets": [],
                },
                {
                    "draft": False,
                    "published_at": RECENT,
                    "prerelease": False,
                    "tag_name": "v1",
                    "html_url": f"https://github.com/{REPO}/releases/tag/v1",
                    "assets": [
                        {"name": "latest.json"},
                        {
                            "name": "verification-receipt.json",
                            "browser_download_url": f"https://github.com/{REPO}/releases/download/v1/verification-receipt.json",
                        },
                    ],
                },
            ]
        raise AssertionError(path)

    def api(path: str) -> briefing.Record:
        if "/actions/jobs/" in path:
            assert path.endswith("/2")
            return job(2, "Set up job")
        return {
            "1": pull(),
            "2": pull(head={"sha": "b" * 40}, mergeable_state="blocked"),
            "3": pull(
                head={"sha": "c" * 40},
                mergeable_state="blocked",
                requested_reviewers=[{"login": "owner"}],
            ),
        }[path.rsplit("/", 1)[1]]

    def dependencies(ref: coord.Ticket, relation: str) -> list[briefing.Record]:
        assert relation == "blocked_by"
        return [ticket(5), ticket(6, repo=PRIVATE)] if ref.number == "4" else []

    monkeypatch.setattr(briefing, "public_repositories", lambda: {REPO})
    monkeypatch.setattr(coord, "repositories", lambda: (REPO, PRIVATE))
    monkeypatch.setattr(briefing, "pages", pages)
    monkeypatch.setattr(briefing, "api", api)
    monkeypatch.setattr(coord, "dependencies", dependencies)
    monkeypatch.setattr(
        coord,
        "issue_comments",
        lambda ref: [
            {
                "author_association": "MEMBER",
                "body": "For **mac-old** (from mac): check",
                "html_url": url(2, "issues") + "#issuecomment-1",
            },
            {
                "author_association": "NONE",
                "body": "For **mac-old**: forged",
                "html_url": url(2, "issues") + "#issuecomment-2",
            },
        ],
    )
    monkeypatch.setattr(
        drift,
        "collect",
        lambda: [
            drift.Finding("spot64", "board Machine", "unknown", url(5, "issues")),
            drift.Finding("spot64", "required checks", "drift", url(4, "issues")),
            drift.Finding("example-private", "private finding", "drift", url(6, "issues", PRIVATE)),
        ],
    )
    report = briefing.collect(NOW, False, timedelta(days=7))
    text = briefing.render(
        report,
        NOW,
        NOW - timedelta(days=2),
        timedelta(days=1),
        mode="periodic",
        scope="public",
        summary=False,
    )
    assert report.entries["Ready PRs"] == [
        f"{url(1)}: GitHub clean, exact-head CI and review passed ({HEAD})"
    ]
    assert "changes requested" in text and "#pullrequestreview-7" in text
    assert "exact-head spot64/review missing/unknown" in text
    assert "cancelled (infrastructure)" in text and "failure (source/check failure)" in text
    assert "failure (cause unknown)" in text and "/job/3" in text
    assert (
        "approval or other branch protection unresolved" in text
        and "outstanding reviewer/team" in text
    )
    assert "#issuecomment-1" in text and "#issuecomment-2" not in text
    assert "Stale claims: 2" in text and "Inactive PRs: 1" in text
    assert f"blocked by {url(5, 'issues')}" in text and "omitted dependency" in text
    assert PRIVATE not in text and not any(PRIVATE in path for path in paths)
    assert "Untrusted text" not in text
    assert "Preview: published " in text and "(stale); feed missing" in text
    assert "receipt available (not validated)" in text and "receipt unavailable" in text
    assert "Coverage: PARTIAL" in text and "last success: 2026-02-08T00:00:00+00:00 (stale)" in text
    assert "board Machine: stale/unverified" in text and "required checks: drift" in text
    private_report = briefing.collect(NOW, True, timedelta(days=7))
    assert any(PRIVATE in row for row in private_report.entries["Issue dependencies"])
    assert any(PRIVATE in path for path in paths)
    assert any(
        "private finding" in row
        for row in private_report.entries["Governance drift / stale evidence"]
    )


def test_readiness_requires_current_head_and_complete_reviews(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ref = coord.Ticket(REPO, "1")

    def pages(path: str, key: str | None = None) -> list[briefing.Record]:
        if path.endswith("/reviews"):
            return []
        if "/statuses?" in path:
            return [{"context": "spot64/review", "state": "success"}]
        return [check(1)]

    monkeypatch.setattr(briefing, "pages", pages)
    monkeypatch.setattr(briefing, "api", lambda path: pull(head={"sha": "b" * 40}))
    report = briefing.Report()
    briefing.inspect_pr(report, ref, pull())
    assert not report.entries["Ready PRs"] and report.missing

    def unavailable(path: str, key: str | None = None) -> list[briefing.Record]:
        if path.endswith("/reviews"):
            raise SystemExit(f"error containing {PRIVATE}")
        return pages(path, key)

    monkeypatch.setattr(briefing, "pages", unavailable)
    report = briefing.Report()
    briefing.inspect_pr(report, ref, pull())
    assert not report.entries["Ready PRs"]
    assert report.missing == [f"{url(1)} reviews"]


def test_periodic_partial_preserves_last_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "briefing.json"
    monkeypatch.setattr(briefing, "collect", lambda *args: briefing.Report())
    assert briefing.main(["--state", str(path), "--mode", "session-start"]) == 0
    initial = path.read_text(encoding="utf-8")
    assert set(json.loads(initial)) == {"public"}
    assert "Coverage: complete" in capsys.readouterr().out
    report = briefing.Report(missing=["failed source"])
    report.add("Machine requests", "a detailed link")
    monkeypatch.setattr(briefing, "collect", lambda *args: report)
    assert briefing.main(["--state", str(path), "--mode", "periodic", "--summary"]) == 1
    assert path.read_text(encoding="utf-8") == initial
    text = capsys.readouterr().out
    assert "Coverage: PARTIAL" in text and "Machine requests: 1" in text
    assert "failed source" not in text and "a detailed link" not in text
    assert briefing.main(["--state", str(path), "--include-private"]) == 1
    assert "last success: never (stale)" in capsys.readouterr().out
    # An invalid state is a limitation, not a reason to discard the live queue
    # or to overwrite a user's unrelated file.
    path.write_text('{"unrelated": "data"}', encoding="utf-8")
    monkeypatch.setattr(briefing, "collect", lambda *args: briefing.Report())
    assert briefing.main(["--state", str(path)]) == 1
    assert "unreadable local last-success state" in capsys.readouterr().out
    assert path.read_text(encoding="utf-8") == '{"unrelated": "data"}'


def test_state_inside_checkout_is_refused(tmp_path: Path) -> None:
    (tmp_path / ".git").touch()
    with pytest.raises(ValueError, match="outside"):
        briefing.local_state(tmp_path / "subdir" / "briefing.json")


@pytest.mark.parametrize(
    ("pr", "reviews", "reason", "missing"),
    [
        (
            pull(),
            [
                {"state": "CHANGES_REQUESTED", "user": {"login": "owner"}},
                {"state": "COMMENTED", "user": {"login": "owner"}},
            ],
            "changes requested",
            False,
        ),
        (pull(draft=True), [], "draft or non-landing base", False),
        (pull(mergeable=None, mergeable_state="unknown"), [], "merge state: unknown", True),
    ],
)
def test_readiness_independent_blockers(
    monkeypatch: pytest.MonkeyPatch,
    pr: briefing.Record,
    reviews: list[briefing.Record],
    reason: str,
    missing: bool,
) -> None:
    def pages(path: str, key: str | None = None) -> list[briefing.Record]:
        if path.endswith("/reviews"):
            return reviews
        if "/statuses?" in path:
            return [{"context": "spot64/review", "state": "success"}]
        return [check(1)]

    def unexpected_recheck(path: str) -> briefing.Record:
        raise AssertionError(f"known blocker must prevent readiness: {path}")

    monkeypatch.setattr(briefing, "pages", pages)
    monkeypatch.setattr(briefing, "api", unexpected_recheck)
    report = briefing.Report()
    briefing.inspect_pr(report, coord.Ticket(REPO, "1"), pr)
    assert not report.entries["Ready PRs"]
    assert any(reason in row for rows in report.entries.values() for row in rows)
    assert bool(report.missing) is missing


def test_cross_repository_status_target_is_omitted(monkeypatch: pytest.MonkeyPatch) -> None:
    def pages(path: str, key: str | None = None) -> list[briefing.Record]:
        if path.endswith("/reviews"):
            return []
        if "/statuses?" in path:
            return [
                {
                    "context": "spot64/review",
                    "state": "failure",
                    "target_url": url(6, "pull", PRIVATE),
                }
            ]
        return [check(1)]

    monkeypatch.setattr(briefing, "pages", pages)
    report = briefing.Report()
    briefing.inspect_pr(report, coord.Ticket(REPO, "1"), pull())
    assert report.entries["Review blockers"] == [
        f"{url(1)}: exact-head spot64/review failure; https://github.com/{REPO}/commit/{HEAD}/checks"
    ]


def test_future_timestamp_is_stale() -> None:
    report = briefing.render(
        briefing.Report(),
        NOW,
        NOW + timedelta(hours=1),
        timedelta(days=1),
        mode="session-start",
        scope="public",
        summary=True,
    )
    assert "last success: 2026-02-10T01:00:00+00:00 (stale)" in report


def test_exact_attempt_source_failure_and_aggregate_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = job(1, "Require every selected job to pass")
    python_job = job(2, "Run Python tests")
    web_job = job(3, "Build, lint, unit tests and Playwright")
    siblings = [gate, python_job, web_job]
    exit_code = {"annotation_level": "failure", "message": "Process completed with exit code 1."}
    infra = {
        "annotation_level": "failure",
        "message": "The job was not started because of an infrastructure failure",
    }

    def pages(path: str, key: str | None = None) -> list[briefing.Record]:
        if path.endswith("/actions/runs/10/attempts/2/jobs"):
            assert key == "jobs"
            return siblings
        assert path.endswith("/annotations")
        return [infra] if "/4/" in path else [exit_code]

    def api(path: str) -> briefing.Record:
        return {f"repos/{REPO}/actions/jobs/{row['id']}": row for row in siblings}[path]

    monkeypatch.setattr(briefing, "pages", pages)
    monkeypatch.setattr(briefing, "api", api)
    ref = coord.Ticket(REPO, "1")
    report = briefing.Report()
    for number, name in [(1, "Gate"), (2, "Python tests (ubuntu)"), (3, "Web client")]:
        failed = check(number, name, "failure")
        assert (
            briefing.failed_check(report, ref, failed, failed["html_url"]) == "source/check failure"
        )
    assert not report.missing
    siblings.append(job(4, "Set up job", "cancelled"))
    assert (
        briefing.failed_check(report, ref, check(1, conclusion="failure"), url(1))
        == "cause unknown"
    )
    assert (
        briefing.failure_kind([exit_code], "failure", job(5, "Install test dependencies"))
        == "cause unknown"
    )
    assert briefing.failure_kind([], "cancelled") == "cause unknown"
    assert briefing.failure_kind([infra], "cancelled") == "infrastructure"
    acquisition = {
        "annotation_level": "failure",
        "message": "The job was not acquired by Runner of type hosted even after multiple attempts",
    }
    assert briefing.failure_kind([acquisition], "cancelled") == "infrastructure"


def test_private_expected_limit_does_not_prevent_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(briefing, "public_repositories", lambda: {REPO})
    monkeypatch.setattr(coord, "repositories", lambda: (REPO, PRIVATE))
    monkeypatch.setattr(briefing, "pages", lambda path, key=None: [])
    monkeypatch.setattr(
        drift,
        "collect",
        lambda: [
            drift.Finding(
                drift.PRIVATE_SCOPE, "enforcement and plan eligibility", "unknown", "policy"
            ),
        ],
    )
    path = tmp_path / "state.json"
    assert briefing.main(["--state", str(path), "--include-private"]) == 0
    private = capsys.readouterr().out
    assert "Coverage: complete" in private
    assert "private governance enforcement is unverified" in private
    assert set(json.loads(path.read_text(encoding="utf-8"))) == {"authorised"}
    assert briefing.main(["--state", str(path)]) == 0
    assert "private governance enforcement" not in capsys.readouterr().out
    assert set(json.loads(path.read_text(encoding="utf-8"))) == {"authorised", "public"}

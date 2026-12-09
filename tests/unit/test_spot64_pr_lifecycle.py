import importlib.util
import subprocess
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "spot64_pr_lifecycle.py"
spec = importlib.util.spec_from_file_location("spot64_pr_lifecycle", SCRIPT)
assert spec is not None and spec.loader is not None
lifecycle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lifecycle)

OLD = "1" * 40
HEAD = "2" * 40
OTHER = "3" * 40


def t(minute: int) -> str:
    return f"2025-01-01T00:{minute:02d}:00Z"


@pytest.fixture
def pr():
    return lifecycle.PullRequest.from_row(
        "example/project",
        {
            "number": 18,
            "headRefOid": HEAD,
            "createdAt": t(0),
            "mergedAt": t(40),
            "headRefName": "feat/18-example",
            "headRepository": {"nameWithOwner": "example/project"},
        },
    )


def status(id_: int, minute: int, state: str, description: str = "") -> dict[str, Any]:
    return {
        "id": id_,
        "created_at": t(minute),
        "context": "spot64/review",
        "state": state,
        "description": description,
    }


def review(head: str, minute: int, state: str = "APPROVED") -> dict[str, Any]:
    return {"commit_id": head, "submitted_at": t(minute), "state": state}


def check(id_: int, minute: int, conclusion: str = "success", name: str = "Gate") -> dict[str, Any]:
    return {
        "id": id_,
        "name": name,
        "completed_at": t(minute),
        "conclusion": conclusion,
        "details_url": "https://github.com/example/project/actions/runs/9/job/123",
    }


def attempt(number: int, started: int, ended: int, conclusion: str = "success", **overrides):
    return {
        "id": 9,
        "workflow_id": 8,
        "head_sha": HEAD,
        "event": "pull_request",
        "head_branch": "feat/18-example",
        "head_repository": {"full_name": "example/project"},
        "pull_requests": [],
        "created_at": t(2),
        "run_started_at": t(started),
        "updated_at": t(ended),
        "run_attempt": number,
        "status": "completed",
        "conclusion": conclusion,
        **overrides,
    }


def job(id_: int, created: int, started: int, ended: int, **overrides):
    return {
        "id": id_,
        "check_run_url": f"https://api.github.com/repos/example/project/check-runs/{id_}",
        "created_at": t(created),
        "started_at": t(started),
        "completed_at": t(ended),
        "conclusion": "success",
        **overrides,
    }


def failure_annotation(message: str) -> dict[str, str]:
    return {"annotation_level": "failure", "message": message}


def test_lifetime_final_head_and_independent_gates(pr):
    pushes = [
        {
            "id": "force1",
            "createdAt": t(12),
            "beforeCommit": {"oid": OLD},
            "afterCommit": {"oid": HEAD},
        }
    ]
    reviews = [review(OLD, 8), review(HEAD, 19), review(HEAD, 42)]
    heads = lifecycle.observed_heads(pr, reviews, pushes)
    result = lifecycle.measure(
        pr,
        "Gate",
        reviews,
        pushes,
        {
            OLD: [status(1, 6, "failure")],
            HEAD: [
                status(2, 15, "failure"),
                status(3, 21, "success", "Rebase of reviewed 123"),
                status(4, 41, "failure"),
            ],
        },
        [check(1, 7, "failure"), check(2, 10, name="Other"), check(3, 28), check(4, 45)],
        [attempt(1, 3, 30)],
        heads,
        [job(2, 5, 10, 22), job(3, 23, 24, 28)],
    )
    assert result == {
        "first_review_observed_s": 360,
        "final_review_s": 1260,
        "required_ci_s": 1680,
        "approval_s": 1140,
        "merge_s": 2400,
        "queue_s": 300,
        "execution_s": 720,
        "opening_to_first_gate_s": 1260,
        "review_after_ci_s": 0,
        "ci_after_review_s": 420,
        "after_review_and_ci_s": 720,
        "review_rounds_observed": 3,
        "head_changes_lower_bound": 1,
        "force_pushes": 1,
        "declared_rebases_observed": 1,
        "ci_repeats_observed": 0,
        "ci_cancellations_observed": 0,
        "supersession_cancellations": 0,
        "unknown_cancellations": 0,
        "infra_cancellations_observed": 0,
        "infra_cancellations": 0,
    }


def test_superseded_success_and_previous_head_approval_are_not_final(pr):
    result = lifecycle.measure(
        pr,
        "Gate",
        [review(OLD, 10), review(HEAD, 44)],
        [],
        {HEAD: [status(1, 10, "success"), status(2, 20, "failure")]},
        [check(1, 12), check(2, 30, "failure")],
        [],
        {HEAD, OLD},
    )
    assert result["first_review_observed_s"] == 600
    assert result["final_review_s"] is None
    assert result["required_ci_s"] is None
    assert result["approval_s"] is None
    assert result["after_review_and_ci_s"] is None
    assert result["ci_repeats_observed"] is None
    assert result["ci_cancellations_observed"] is None
    assert result["infra_cancellations"] is None
    assert result["force_pushes"] == 0


def test_reruns_track_old_cancellation_without_inventing_cause_or_queue(pr):
    result = lifecycle.measure(
        pr,
        "Gate",
        [],
        [],
        {},
        [check(1, 26)],
        [
            attempt(1, 3, 11, "cancelled"),
            attempt(2, 21, 28),
            attempt(3, 43, 45),
            attempt(1, 3, 15, id=10, head_sha=OLD),
        ],
        {HEAD, OLD},
    )
    assert result["ci_repeats_observed"] == 1  # excludes post-merge attempt and CI on the old head
    assert result["ci_cancellations_observed"] == 1
    assert result["unknown_cancellations"] == 1
    assert result["supersession_cancellations"] == 0
    assert result["infra_cancellations"] is None
    assert result["queue_s"] is None
    assert result["execution_s"] is None


def test_jobs_measure_actual_queue_and_execution_even_when_workflow_start_equals_creation():
    gate = check(1, 29)
    jobs = [
        job(2, 2, 7, 24),
        job(3, 2, 3, 12),
        job(1, 24, 26, 29),
        job(4, 2, 1, 1, conclusion="skipped"),
        job(5, 27, 30, 38),  # after the Gate, not in its aggregate
    ]
    assert lifecycle.job_timings(gate, jobs) == (300, 1020)
    # Missing creation time must not suppress execution or manufacture zero queue.
    jobs[0]["created_at"] = None
    assert lifecycle.job_timings(gate, jobs) == (None, 1020)
    jobs[0]["started_at"] = None
    assert lifecycle.job_timings(gate, jobs) == (None, None)
    assert lifecycle.job_timings(check(99, 29), jobs) == (None, None)


def test_recommendation_does_not_attribute_61_minutes_to_review(pr):
    longer_pr = pr._replace(merged_at=pr.opened_at.replace(hour=1, minute=3))
    result = lifecycle.measure(
        longer_pr,
        "Gate",
        [],
        [],
        {HEAD: [{**status(1, 1, "success"), "created_at": "2025-01-01T01:01:00Z"}]},
        [{**check(1, 0), "completed_at": "2025-01-01T01:00:00Z"}],
        [],
        {HEAD},
    )
    assert result["opening_to_first_gate_s"] == 3600
    assert result["ci_after_review_s"] == 0
    assert result["review_after_ci_s"] == 60
    assert result["after_review_and_ci_s"] == 120
    observations = [lifecycle.Observation(longer_pr, result, (HEAD,), ())]
    recommendations = "\n".join(lifecycle.recommendations(observations))
    assert "Opening → first of CI and final review passing (min) (60.0)" in recommendations
    assert "CI passed first on 1, review first on 0" in recommendations
    assert "Inspect review scheduling after CI passed" not in recommendations


def test_cancellation_cause_requires_specific_failure_annotation():
    supersession = failure_annotation(
        "Canceling since a higher priority waiting request for sample-group exists"
    )
    infrastructure = failure_annotation(
        "The job was not started because of an infrastructure failure. Please re-run the job."
    )
    generic = failure_annotation("The operation was canceled.")
    assert lifecycle.cancellation_cause([supersession, generic]) == "supersession"
    assert lifecycle.cancellation_cause([infrastructure, generic]) == "infrastructure"
    assert lifecycle.cancellation_cause([generic]) == "unknown"
    assert lifecycle.cancellation_cause([supersession, infrastructure]) == "unknown"
    assert (
        lifecycle.cancellation_cause([{**supersession, "annotation_level": "warning"}]) == "unknown"
    )


def test_run_attribution_does_not_use_reused_branch_or_unrelated_event(pr):
    matches = lifecycle.run_attributed
    assert matches(pr, attempt(1, 3, 15), {HEAD})
    assert matches(pr, attempt(1, 3, 15, head_sha=OTHER, pull_requests=[{"number": 18}]), {HEAD})
    assert not matches(pr, attempt(1, 3, 15, head_sha=OTHER), {HEAD})
    assert not matches(pr, attempt(1, 3, 15, pull_requests=[{"number": 20}]), {HEAD})
    assert not matches(pr, attempt(1, 3, 15, event="push"), {HEAD})
    assert not matches(pr, attempt(1, 43, 45, created_at=t(42)), {HEAD})


def test_collector_uses_ci_to_corroborate_an_ordinary_push(pr, monkeypatch):
    def rest(path, key=None, **params):
        if path.endswith("/commits"):
            return [{"sha": OLD}, {"sha": OTHER}, {"sha": HEAD}]
        if path.endswith("/actions/runs"):
            return [attempt(1, 3, 15, "cancelled", id=10, head_sha=OLD), attempt(1, 20, 28)]
        if path.endswith("/actions/runs/9/attempts/1/jobs"):
            return [job(1, 24, 25, 26)]
        if path.endswith("/actions/runs/10/attempts/1/jobs"):
            return [job(20, 2, 3, 15, conclusion="cancelled")]
        if path.endswith("/check-runs/20/annotations"):
            return [
                failure_annotation(
                    "Canceling since a higher priority waiting request for sample-group exists"
                )
            ]
        if path.endswith(f"/{OLD}/statuses"):
            return [status(1, 5, "failure")]
        if path.endswith(f"/{HEAD}/statuses"):
            return [status(2, 24, "success")]
        if path.endswith("/check-runs"):
            return [check(1, 26)]
        assert path.endswith("/reviews")
        return []

    monkeypatch.setattr(lifecycle, "rest_pages", rest)
    monkeypatch.setattr(lifecycle, "force_pushes", lambda _: [])
    observed = lifecycle.collect(pr, "Gate")
    assert observed.observed_heads == (OLD, HEAD)
    assert observed.metrics["head_changes_lower_bound"] == 1
    assert observed.metrics["review_rounds_observed"] == 2
    assert observed.metrics["ci_repeats_observed"] == 0
    assert observed.metrics["queue_s"] == 60
    assert observed.metrics["ci_cancellations_observed"] == 1
    assert observed.metrics["supersession_cancellations"] == 1
    assert observed.metrics["unknown_cancellations"] == 0
    assert observed.metrics["infra_cancellations"] == 0
    assert "Capture evidence of unclassified" not in "\n".join(
        lifecycle.recommendations([observed])
    )


def test_collector_missing_sources_and_attempts_are_reported_not_zero(pr, monkeypatch):
    def rest(path, key=None, **params):
        if path.endswith("/reviews") or path.endswith("/statuses"):
            raise subprocess.CalledProcessError(1, "gh")
        if path.endswith("/commits"):
            return [{"sha": HEAD}]
        if path.endswith("/actions/runs"):
            return [attempt(2, 21, 28)]
        if path.endswith("/jobs"):
            raise subprocess.CalledProcessError(1, "gh")
        assert path.endswith("/check-runs") and params["filter"] == "all"
        return [check(1, 26)]

    def unavailable(*args):
        raise subprocess.CalledProcessError(1, "gh")

    monkeypatch.setattr(lifecycle, "rest_pages", rest)
    monkeypatch.setattr(lifecycle, "force_pushes", unavailable)
    monkeypatch.setattr(lifecycle, "prior_attempts", unavailable)
    observed = lifecycle.collect(pr, "Gate")
    assert set(observed.missing_sources) == {
        "reviews",
        "force pushes",
        f"statuses:{HEAD}",
        "prior attempts:9",
        "jobs:9/2",
    }
    assert observed.metrics["approval_s"] is None
    assert observed.metrics["force_pushes"] is None
    assert observed.metrics["review_rounds_observed"] is None
    assert observed.metrics["ci_repeats_observed"] is None
    assert observed.metrics["ci_cancellations_observed"] is None
    assert observed.metrics["required_ci_s"] == 1560  # independent evidence survives
    assert observed.metrics["merge_s"] == 2400
    assert observed.metrics["queue_s"] is None
    assert observed.metrics["execution_s"] is None


def test_report_percentiles_and_trends_distinguish_zero_from_missing(pr):
    base = lifecycle.measure(pr, "Gate", [], [], {}, [], [], {HEAD})
    first = lifecycle.Observation(pr._replace(number=1), {**base, "queue_s": 0}, (HEAD,), ())
    second = lifecycle.Observation(
        pr._replace(number=2, merged_at=lifecycle.timestamp(t(41))),
        {**base, "queue_s": 120},
        (HEAD,),
        (),
    )
    third = lifecycle.Observation(
        pr._replace(number=3, merged_at=lifecycle.timestamp(t(42))),
        base,
        (HEAD,),
        ("workflow runs",),
    )
    observations = [third, second, first]
    result = lifecycle.summary(observations, "queue_s")
    assert result == {"n": 2, "missing": 1, "p50": 1, "p90": 1.8, "p95": 1.9}
    output = lifecycle.report(pr.repository, "Gate", observations)
    assert (
        "| Longest individual job queue before/including required check (min) | "
        "2 | 1 | 1.00 | 1.80 | 1.90 | 0.00 (1) | 2.00 (1) |" in output
    )
    assert "Failed source fetches: workflow runs=1" in output
    assert "Not enough paired CI/review evidence" in output


def test_utc_normalization_preserves_event_identity(pr):
    assert lifecycle.timestamp("2025-01-01T01:00:00+01:00") == pr.opened_at
    with pytest.raises(ValueError, match="timezone"):
        lifecycle.timestamp("2025-01-01T00:00:00")

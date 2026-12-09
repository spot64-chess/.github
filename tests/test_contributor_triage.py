from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime

import pytest

from scripts import contributor_triage as triage
from scripts import spot64_coord as coord
from scripts.spot64_pr_lifecycle import Record

NOW = datetime(2026, 12, 9, tzinfo=UTC)
PUBLIC = "spot64-chess/spot64"
PRIVATE = "spot64-chess/synthetic-internal"


def row(
    number: int,
    title: str = "A new issue",
    body: str = "",
    *,
    author: str = "new-user",
    association: str = "NONE",
    created: str = "2026-12-08T10:15:00Z",
    pr: bool = False,
    bot: bool = False,
    state: str = "open",
    labels: tuple[str, ...] = (),
    assigned: bool = False,
) -> Record:
    result: Record = {
        "number": number,
        "title": title,
        "body": body,
        "user": {"login": author, "type": "Bot" if bot else "User"},
        "author_association": association,
        "created_at": created,
        "state": state,
        "labels": [{"name": label} for label in labels],
        "assignees": [{"login": "other"}] if assigned else [],
    }
    if pr:
        result["pull_request"] = {}
    return result


def item(number: int, title: str, body: str = "") -> triage.Item:
    return triage.Item.from_row(PUBLIC, row(number, title, body))


def test_first_contribution_is_earliest_repo_item_including_closed_prs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recent = [
        row(3, author="first", pr=True, body="Fails only on CI"),
        row(4, author="first"),
        row(5, author="returning"),
        row(6, author="maintainer", association="MEMBER"),
        row(7, author="automation[bot]", bot=True),
        row(8, author="issue-first"),
    ]
    older = row(1, author="returning", created="2026-10-01T00:00:00Z", pr=True, state="closed")
    queried: list[str] = []
    monkeypatch.setattr(triage, "public_repositories", lambda: {PUBLIC})
    monkeypatch.setattr(
        triage, "pages", lambda path: [older, *recent] if "since=" in path else recent
    )

    def history(repo: str, login: str) -> int:
        assert repo == PUBLIC
        queried.append(login)
        return {"first": 3, "returning": 1, "issue-first": 8}[login]

    monkeypatch.setattr(triage, "earliest_item", history)
    report = triage.collect(NOW, 30)
    assert sorted(queried) == ["first", "issue-first", "returning"]
    assert report.entries["First-time contributors"] == [
        f"https://github.com/{PUBLIC}/issues/8 (first observed repository issue/PR)",
        f"https://github.com/{PUBLIC}/pull/3 (first observed repository issue/PR)",
    ]
    assert len(report.entries["New issues"]) == 5
    assert report.entries["Onboarding friction"] == [
        f"https://github.com/{PUBLIC}/pull/3 — first-PR CI/local mismatch mention"
    ]
    assert not report.missing


def test_duplicate_pairs_use_title_and_body_and_exclude_unrelated_reports() -> None:
    a = item(1, "Offline demo startup fails", "Chromium boot cannot connect to disposable server")
    b = item(
        2,
        "Offline demo startup fails",
        "Chromium boot cannot connect to disposable server at launch",
    )
    c = item(3, "Offline demo puzzle import fails", "CSV archive malformed during puzzle import")
    d = item(
        4, "Keyboard labels not displayed", "Chromium boot cannot connect to disposable server"
    )
    assert [
        (left.number, right.number) for left, right, _ in triage.duplicate_pairs([d, b, c, a])
    ] == [(1, 2)]
    assert triage.duplicate_score(a, b) >= triage.DUPLICATE_THRESHOLD
    assert triage.duplicate_score(a, c) < triage.DUPLICATE_THRESHOLD


def test_friction_requires_failure_and_first_pr_for_ci_mismatch() -> None:
    assert triage.friction(item(1, "Offline demo setup fails"), False) == [
        "setup/install/demo failure mention"
    ]
    assert (
        triage.friction(item(2, "Install documentation", "Add successful setup instructions"), True)
        == []
    )
    assert triage.friction(item(3, "Test fails", "Explain setup in README"), True) == []
    pr = triage.Item.from_row(PUBLIC, row(4, "Tests pass locally and fail on CI", pr=True))
    assert triage.friction(pr, True) == ["first-PR CI/local mismatch mention"]
    assert triage.friction(pr, False) == []
    passing = triage.Item.from_row(PUBLIC, row(5, "Tests pass locally", pr=True))
    assert triage.friction(passing, True) == []


def test_recurring_friction_counts_only_outside_human_authors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recent = [
        row(1, "Install fails", author="newcomer"),
        row(2, "Setup fails", author="returning", pr=True),
        row(3, "Demo setup fails", author="owner", association="OWNER"),
        row(4, "Demo setup fails", author="member", association="MEMBER"),
        row(5, "Demo setup fails", author="collaborator", association="COLLABORATOR"),
        row(6, "Demo setup fails", author="automation[bot]", bot=True),
    ]
    monkeypatch.setattr(triage, "public_repositories", lambda: {PUBLIC})
    monkeypatch.setattr(triage, "pages", lambda path: recent)
    monkeypatch.setattr(triage, "earliest_item", lambda repo, login: 1)
    report = triage.collect(NOW, 30)
    assert report.entries["Onboarding friction"] == [
        f"https://github.com/{PUBLIC}/issues/1 — setup/install/demo failure mention",
        f"https://github.com/{PUBLIC}/pull/2 — setup/install/demo failure mention",
        "Recurring: setup/install/demo failure mention (2 items)",
    ]


def test_good_first_requires_small_executable_safe_open_work() -> None:
    body = "## Acceptance\n- [ ] Correct the example\n- [ ] Run `uv run pytest tests/test_cli.py`"
    assert triage.good_first(item(1, "Fix docs example", body))
    assert triage.good_first(item(2, "Fix docs example", body + "\nNo GPU required"))
    assert not triage.good_first(item(3, "Fix docs example", body + "\nRequires GPU"))
    assert not triage.good_first(item(4, "Fix docs example", body + "\nRequires credentials"))
    assert not triage.good_first(
        item(5, "Fix docs example", "## Acceptance\n- [ ] Improve wording")
    )
    assert not triage.good_first(item(6, "Epic: Fix all docs", body))
    for flags in (
        {"labels": ("machine:mac",)},
        {"assigned": True},
        {"state": "closed"},
        {"pr": True},
    ):
        record = row(7, "Fix docs example", body)
        if flags.get("labels"):
            record["labels"] = [{"name": "machine:mac"}]
        if flags.get("assigned"):
            record["assignees"] = [{"login": "other"}]
        if flags.get("state"):
            record["state"] = "closed"
        if flags.get("pr"):
            record["pull_request"] = {}
        assert not triage.good_first(triage.Item.from_row(PUBLIC, record))


def test_good_first_rejects_more_than_five_acceptance_items() -> None:
    body = "## Acceptance\n" + "\n".join(f"- [ ] Test case {i}" for i in range(5))
    assert triage.good_first(item(1, "Fix docs example", body))
    assert not triage.good_first(item(2, "Fix docs example", body + "\n- [ ] Test more"))


def test_good_first_accepts_specific_failing_test_and_expected_behaviour() -> None:
    body = (
        "## Evidence\n`tests/integration/test_task.py::test_deadline` fails on slower machines."
        "\n\n## Expected\nThe test checks a deadline without relying on wall-clock speed."
    )
    assert triage.good_first(item(1, "Deadline test fails on slow machines", body))
    assert not triage.good_first(
        item(2, "Deadline test fails on slow machines", body.replace("tests/", "notes/"))
    )


def test_public_default_never_queries_or_echoes_private_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(triage, "public_repositories", lambda: {PUBLIC})
    queried: list[str] = []
    monkeypatch.setattr(coord, "repositories", lambda: (PUBLIC, PRIVATE))

    def pages(path: str) -> list[Record]:
        queried.append(path)
        return [row(1, f"Reference to {PRIVATE}", association="OWNER")]

    monkeypatch.setattr(triage, "pages", pages)
    public = triage.render(triage.collect(NOW, 30), 30)
    assert PRIVATE not in public
    assert len(queried) == 2
    assert all(PUBLIC in path for path in queried)
    private = triage.render(triage.collect(NOW, 30, include_private=True), 30)
    assert f"https://github.com/{PRIVATE}/issues/1" in private


def test_partial_api_failure_keeps_observed_results_and_redacts_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(triage, "public_repositories", lambda: {PUBLIC})

    def pages(path: str) -> list[Record]:
        if "since=" in path:
            raise subprocess.CalledProcessError(1, ["gh"], stderr=PRIVATE)
        return [row(1, association="OWNER")]

    monkeypatch.setattr(triage, "pages", pages)
    report = triage.collect(NOW, 30)
    output = triage.render(report, 30)
    assert "PARTIAL COVERAGE" in output
    assert f"https://github.com/{PUBLIC}/issues/1" in output
    assert PRIVATE not in output
    assert report.missing == [f"https://github.com/{PUBLIC}/issues (recent)"]


def test_history_cap_is_reported_and_partial_cli_exits_nonzero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    created = datetime.now(UTC).isoformat()
    recent = [row(i, author=f"user{i:02d}", created=created) for i in range(1, 32)]
    looked_up: list[str] = []
    monkeypatch.setattr(triage, "public_repositories", lambda: {PUBLIC})
    monkeypatch.setattr(triage, "pages", lambda path: recent)

    def history(repo: str, login: str) -> int:
        looked_up.append(login)
        return int(login[4:])

    monkeypatch.setattr(triage, "earliest_item", history)
    monkeypatch.setattr(sys, "argv", ["contributor_triage", "--days", "30"])
    assert triage.main() == 1
    assert looked_up == [f"user{i:02d}" for i in range(1, 31)]
    output = capsys.readouterr().out
    assert "First-time contributors (30)" in output
    assert "PARTIAL COVERAGE" in output
    assert "contributor history: 1 lookup beyond cap" in output


def test_unavailable_contributor_history_is_not_a_verified_nonfirst_contribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(triage, "public_repositories", lambda: {PUBLIC})
    monkeypatch.setattr(triage, "pages", lambda path: [row(1)])

    def history(repo: str, login: str) -> int:
        raise subprocess.CalledProcessError(1, ["gh"], stderr=PRIVATE)

    monkeypatch.setattr(triage, "earliest_item", history)
    report = triage.collect(NOW, 30)
    assert not report.entries["First-time contributors"]
    assert report.missing == [
        f"https://github.com/{PUBLIC}/issues (contributor history)",
        f"https://github.com/{PUBLIC}/issues (first contribution unverified)",
    ]
    assert PRIVATE not in triage.render(report, 30)


def test_duplicate_threshold_inclusive_and_weights_title_more_than_body() -> None:
    exact_a = item(1, "Chromium startup", "unable connect")
    exact_b = item(2, "Chromium startup", "unexpected exit")
    below_a = item(3, "Board pointer drag hangs", "move blocked")
    below_b = item(4, "Board pointer drag hangs diagonally", "move cancelled")
    assert triage.duplicate_score(exact_a, exact_b) == pytest.approx(0.65)
    assert triage.duplicate_score(below_a, below_b) == pytest.approx(0.65 * 4 / 5 + 0.35 / 3)
    assert [
        (a.number, b.number)
        for a, b, _ in triage.duplicate_pairs([exact_a, exact_b, below_a, below_b])
    ] == [(1, 2)]


def test_duplicate_requires_two_shared_title_words_excluding_template_words_urls_and_versions() -> (
    None
):
    test_pairs = (
        ("Deadline", "Deadline"),
        ("Proposed scope alpha", "Proposed scope beta"),
        ("See https://example.invalid/guide alpha", "See https://example.invalid/guide beta"),
        ("Test v0.1.0", "Test v0.3.0"),
    )
    for left, right in test_pairs:
        assert not triage.duplicate_pairs(
            [item(1, left, "identical body"), item(2, right, "identical body")]
        )


def test_duplicate_pairs_exclude_prs_and_require_at_least_one_open_issue() -> None:
    closed = [
        triage.Item.from_row(PUBLIC, row(i, "Offline demo freezes", state="closed")) for i in (1, 2)
    ]
    opened = item(3, "Board pointer freezes")
    pr = triage.Item.from_row(PUBLIC, row(4, "Board pointer freezes", pr=True))
    assert not triage.duplicate_pairs([*closed, opened, pr])
    reopened = item(5, "Offline demo freezes")
    assert [(a.number, b.number) for a, b, _ in triage.duplicate_pairs([*closed, reopened])] == [
        (1, 5),
        (2, 5),
    ]


@pytest.mark.parametrize("value", ["0", "91"])
def test_days_range_error_is_concise(
    value: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["contributor_triage", "--days", value])
    with pytest.raises(SystemExit) as error:
        triage.main()
    assert error.value.code == 2
    assert "days must be between 1 and 90" in capsys.readouterr().err

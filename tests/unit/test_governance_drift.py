from __future__ import annotations

import pytest

from scripts import governance_drift as drift


def ruleset() -> drift.JsonObject:
    return {
        "enforcement": "active",
        "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
        "rules": [
            {
                "type": "pull_request",
                "parameters": {
                    "require_code_owner_review": True,
                    "dismiss_stale_reviews_on_push": True,
                },
            },
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [{"context": "Gate"}, {"context": "spot64/review"}]
                },
            },
        ],
    }


def test_compliant_ruleset_and_drift() -> None:
    fixture = ruleset()
    audit = drift.Audit()
    drift.rule_checks(audit, "example", fixture, "Gate", "main")
    assert {f.state for f in audit.findings} == {"compliant"}
    fixture["rules"][0]["parameters"]["dismiss_stale_reviews_on_push"] = False
    fixture["rules"][1]["parameters"]["required_status_checks"].pop()
    audit = drift.Audit()
    drift.rule_checks(audit, "example", fixture, "Gate", "main")
    assert {f.check for f in audit.findings if f.state == "drift"} == {
        "required checks",
        "code-owner review",
    }
    assert all("rule 7" in f.source for f in audit.findings)


def test_unavailable_ruleset_and_private_repository_never_pass() -> None:
    audit = drift.Audit()
    audit.private()
    drift.rule_checks(audit, "example", None, "Gate", "main")
    assert len(audit.findings) == 4
    assert {f.state for f in audit.findings} == {"unknown"}
    assert "private plan" in audit.findings[0].source


def test_missing_contribution_file_distinct_from_inaccessible() -> None:
    audit = drift.Audit()
    drift.contributions(audit, "website", None, True, True)
    drift.contributions(audit, "website", None, True, False)
    drift.contributions(audit, "website", None, True, None)
    drift.contributions(audit, "website", None, False, True)
    drift.contributions(audit, "website", "Signed-off-by only", False, True)
    assert [f.state for f in audit.findings] == [
        "compliant",
        "drift",
        "unknown",
        "unknown",
        "drift",
    ]
    assert audit.findings[0].check == "inherited contribution instructions"


def test_null_rule_conditions_are_unknown() -> None:
    for conditions in (None, {"ref_name": None}, {"ref_name": {"include": None}}):
        fixture = ruleset()
        fixture["conditions"] = conditions
        audit = drift.Audit()
        drift.rule_checks(audit, "example", fixture, "Gate", "main")
        assert next(f.state for f in audit.findings if f.check == "active branch protection") == (
            "unknown"
        )


def test_local_contribution_absence_requires_listing_all_supported_locations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def list_files(*args: str) -> list[drift.JsonObject] | None:
        if args[-1].endswith("/contents"):
            return [{"name": ".github"}, {"name": "docs"}]
        if args[-1].endswith("/contents/.github"):
            return []
        return None

    monkeypatch.setattr(drift, "gh", list_files)
    assert drift.contribution_file("website") == (None, False)
    monkeypatch.setattr(
        drift,
        "gh",
        lambda *args: (
            [{"name": ".github"}, {"name": "docs"}] if args[-1].endswith("/contents") else []
        ),
    )
    assert drift.contribution_file("website") == (None, True)


@pytest.mark.parametrize("filename", ["contributing.md", "CONTRIBUTING.txt", "CoNtRiBuTiNg"])
@pytest.mark.parametrize("directory", [".github", "", "docs"])
def test_local_contribution_file_overrides_compliant_default(
    monkeypatch: pytest.MonkeyPatch, filename: str, directory: str
) -> None:
    path = f"{directory}/{filename}" if directory else filename
    root = [{"name": ".github"}, {"name": "docs"}]
    if directory == ".github":
        # A lower-priority compliant file must not mask the selected file.
        root.append({"name": "CONTRIBUTING.md"})
    elif not directory:
        root.append({"name": filename})
    listings = {
        "contents": root,
        "contents/.github": [{"name": filename}] if directory == ".github" else [],
        "contents/docs": [{"name": filename}] if directory == "docs" else [],
    }

    def list_files(*args: str) -> list[drift.JsonObject]:
        return listings[args[-1].split("website/", 1)[1]]

    def read_file(repo: str, actual: str) -> str:
        assert repo == "website"
        assert actual == path
        return "Local instructions omit the organisation policy."

    monkeypatch.setattr(drift, "gh", list_files)
    monkeypatch.setattr(drift, "contents", read_file)
    text, absent = drift.contribution_file("website")
    audit = drift.Audit()
    drift.contributions(audit, "website", text, absent, True)
    assert audit.findings[0].state == "drift"
    assert audit.findings[0].check == "contribution instructions"


def test_ambiguous_local_contribution_filenames_do_not_inherit_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        drift, "gh", lambda *args: [{"name": "contributing.md"}, {"name": "CONTRIBUTING.txt"}]
    )
    text, absent = drift.contribution_file("website")
    audit = drift.Audit()
    drift.contributions(audit, "website", text, absent, True)
    assert audit.findings[0].state == "unknown"


def test_summary_distinguishes_private_limitations_from_public_unknowns() -> None:
    audit = drift.Audit()
    audit.private()
    audit.check("example", "available", True, "policy")
    audit.check("example", "mismatch", False, "policy")
    audit.check("example", "inaccessible", None, "policy")
    assert drift.summary(audit.findings) == "compliant=1; drift=1; unknown=1; private-limitations=1"


def test_cross_os_label_expectations_follow_rule_five() -> None:
    assert {label for label in drift.LABELS if label.startswith("needs-test:")} == {
        "needs-test:windows",
        "needs-test:mac",
    }


def test_stale_guardrail_range_references_existing_issue() -> None:
    audit = drift.Audit()
    app = "## Engineering guardrails\n| 1 | x |\n| 2 | y |\n| 3 | z |\n## Other\n| 4 | x |"
    step = "5. **Rules.** [engineering](#engineering-guardrails)"
    drift.guardrail_range(audit, step + " (1–2)", app)
    drift.guardrail_range(audit, step + " (1–3)", app)
    drift.guardrail_range(audit, step, app)
    assert [f.state for f in audit.findings] == ["drift", "compliant", "compliant"]
    assert drift.KNOWN_RANGE in audit.findings[0].source


def test_board_schema_requires_matching_options_and_type() -> None:
    field: drift.JsonObject = {
        "name": "Status",
        "type": "ProjectV2SingleSelectField",
        "options": [{"name": status} for status in drift.STATUSES],
    }
    assert drift.field_check([field], "Status", drift.STATUSES) is True
    field["options"].pop()
    assert drift.field_check([field], "Status", drift.STATUSES) is False
    assert drift.field_check(None, "Status", drift.STATUSES) is None


def test_rule_owner_declarations() -> None:
    valid = "\n".join(f"{path} @Mathews-Tom" for path in drift.RULE_PATHS[".github"])
    assert drift.owner_declarations(".github", valid) is True
    assert drift.owner_declarations(".github", valid + "\n/scripts/ @other") is False
    assert drift.owner_declarations(".github", None) is None


def test_the_bot_repository_belongs_to_tom_as_a_whole() -> None:
    assert drift.REPOS["spot64bot"][0] == "Gate"
    assert drift.owner_declarations("spot64bot", "* @Mathews-Tom\n") is True
    # A path rule alone leaves the rest of the bot, or its policies, without an owner.
    assert drift.owner_declarations("spot64bot", "/bot/ @Mathews-Tom\n") is False


def test_collection_does_not_read_private_repository_contents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []

    def metadata_only(*args: str) -> drift.JsonObject | None:
        calls.append(args)
        if args == ("api", "repos/spot64-chess/.github"):
            return {"private": True}
        return None

    monkeypatch.setattr(drift, "gh", metadata_only)
    findings = drift.collect()
    assert calls == [("api", f"orgs/{drift.ORG}/repos?type=public&per_page=100")] + [
        ("api", f"repos/spot64-chess/{repo}") for repo in drift.REPOS
    ]
    assert {f.state for f in findings} == {"unknown"}

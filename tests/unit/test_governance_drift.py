from scripts import governance_drift as drift


def ruleset():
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


def test_compliant_ruleset_and_drift():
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


def test_unavailable_ruleset_and_private_repository_never_pass():
    audit = drift.Audit()
    audit.private()
    drift.rule_checks(audit, "example", None, "Gate", "main")
    assert len(audit.findings) == 4
    assert {f.state for f in audit.findings} == {"unknown"}
    assert "private plan" in audit.findings[0].source


def test_missing_contribution_file_distinct_from_inaccessible():
    audit = drift.Audit()
    drift.contributions(audit, "website", [], None)
    drift.contributions(audit, "website", None, None)
    drift.contributions(audit, "website", None, "Signed-off-by only")
    assert [f.state for f in audit.findings] == ["drift", "unknown", "drift"]


def test_stale_guardrail_range_references_existing_issue():
    audit = drift.Audit()
    app = "## Engineering guardrails\n| 1 | x |\n| 2 | y |\n| 3 | z |\n## Other\n| 4 | x |"
    step = "5. **Rules.** [engineering](#engineering-guardrails)"
    drift.guardrail_range(audit, step + " (1–2)", app)
    drift.guardrail_range(audit, step + " (1–3)", app)
    drift.guardrail_range(audit, step, app)
    assert [f.state for f in audit.findings] == ["drift", "compliant", "compliant"]
    assert drift.KNOWN_RANGE in audit.findings[0].source


def test_board_schema_requires_matching_options_and_type():
    field = {
        "name": "Status",
        "type": "ProjectV2SingleSelectField",
        "options": [{"name": status} for status in drift.STATUSES],
    }
    assert drift.field_check([field], "Status", drift.STATUSES) is True
    field["options"].pop()
    assert drift.field_check([field], "Status", drift.STATUSES) is False
    assert drift.field_check(None, "Status", drift.STATUSES) is None


def test_rule_owner_declarations():
    valid = "\n".join(f"{path} @Mathews-Tom" for path in drift.RULE_PATHS[".github"])
    assert drift.owner_declarations(".github", valid) is True
    assert drift.owner_declarations(".github", valid + "\n/scripts/ @other") is False
    assert drift.owner_declarations(".github", None) is None


def test_collection_does_not_read_private_repository_contents(monkeypatch):
    calls = []

    def metadata_only(*args):
        calls.append(args)
        if args == ("api", "repos/spot64-chess/.github"):
            return {"private": True}
        return None

    monkeypatch.setattr(drift, "gh", metadata_only)
    findings = drift.collect()
    assert calls == [("api", f"repos/spot64-chess/{repo}") for repo in drift.REPOS]
    assert {f.state for f in findings} == {"unknown"}

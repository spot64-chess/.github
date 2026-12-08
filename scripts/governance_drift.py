#!/usr/bin/env python3
"""Local, read-only governance audit. No output is published or applied to GitHub."""

import argparse
import base64
import json
import re
import subprocess
from dataclasses import dataclass

ORG = "spot64-chess"
POLICY = f"https://github.com/{ORG}/.github/blob/main/CONTRIBUTING.md"
PROCEDURE = f"https://github.com/{ORG}/.github/blob/main/review-procedure.md"
APP_POLICY = f"https://github.com/{ORG}/spot64/blob/main/CONTRIBUTING.md"
KNOWN_RANGE = f"https://github.com/{ORG}/.github/issues/4"
# Organisation CONTRIBUTING.md: Working across machines, Rules 7 and 10.
REPOS = {".github": ("Gate", 3), "spot64": ("Gate", 1), "website": ("Validate site", 2)}
MACHINES = {"linux-5090", "windows-4080", "mac", "mac-old"}
# Organisation CONTRIBUTING.md requires identical board options; coordinator
# board_set callers and release_status define the actual Status vocabulary.
# Declared rule-file ownership, not a general CODEOWNERS glob interpreter.
RULE_PATHS = {
    ".github": {"/CONTRIBUTING.md", "/review-procedure.md", "/scripts/", "/tests/", "/.github/"},
    "spot64": {"/CONTRIBUTING.md", "/.github/", "/scripts/check.sh", "/scripts/ci_areas.py"},
    "website": {"/.github/"},
}
STATUSES = {"Todo", "In progress", "In review", "Done"}
LABELS = {f"{prefix}:{machine}" for prefix in ("machine", "needs") for machine in MACHINES}
LABELS |= {f"needs-test:{machine.split('-')[0]}" for machine in MACHINES}


@dataclass(frozen=True)
class Finding:
    scope: str
    check: str
    state: str
    source: str


class Audit:
    def __init__(self):
        self.findings: list[Finding] = []

    def check(self, scope, check, matches, source):
        state = "unknown" if matches is None else "compliant" if matches else "drift"
        self.findings.append(Finding(scope, check, state, source))

    def private(self):
        self.findings.append(
            Finding(
                "private repositories",
                "enforcement and plan eligibility",
                "unknown",
                f"{POLICY}#working-across-machines; public-only audit; private plan and "
                "protection availability not established by public observations",
            )
        )


def gh(*args):
    """Only this module's fixed read-only queries reach the CLI; errors are unknown."""
    try:
        result = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=15)
        return json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def contents(repo, path):
    value = gh("api", f"repos/{ORG}/{repo}/contents/{path}")
    if not isinstance(value, dict) or value.get("encoding") != "base64":
        return None
    try:
        return base64.b64decode(value["content"]).decode()
    except (KeyError, ValueError):
        return None


def field_check(fields, name, expected):
    if fields is None:
        return None
    selected = [field for field in fields if field.get("name") == name]
    return (
        len(selected) == 1
        and selected[0].get("type") == "ProjectV2SingleSelectField"
        and {option["name"] for option in selected[0].get("options", [])} == expected
    )


def rule_checks(audit, scope, ruleset, ci, branch):
    source = f"{POLICY}#rules (rule 7)"
    if ruleset is None:
        for name in ("active branch protection", "required checks", "code-owner review"):
            audit.check(scope, name, None, source)
        return
    conditions = ruleset.get("conditions", {}).get("ref_name", {})
    include = conditions.get("include", [])
    target = (
        "~DEFAULT_BRANCH" in include or "refs/heads/main" in include
        if branch == "main"
        else "refs/heads/release/*" in include
    )
    rules = {rule["type"]: rule.get("parameters", {}) for rule in ruleset.get("rules", [])}
    audit.check(
        scope,
        "active branch protection",
        ruleset.get("enforcement") == "active"
        and target
        and not conditions.get("exclude")
        and "pull_request" in rules,
        source,
    )
    checks = rules.get("required_status_checks", {}).get("required_status_checks", [])
    audit.check(
        scope,
        "required checks",
        {ci, "spot64/review"} == {check.get("context") for check in checks},
        source,
    )
    pull = rules.get("pull_request", {})
    audit.check(
        scope,
        "code-owner review",
        pull.get("require_code_owner_review") is True
        and pull.get("dismiss_stale_reviews_on_push") is True,
        source,
    )


def contributions(audit, repo, root, contribution):
    source = f"{POLICY} (DCO; Working across machines; rule 5)"
    if contribution is None:
        audit.check(
            repo,
            "contribution instructions",
            None
            if root is None
            else False
            if not any(item.get("name") == "CONTRIBUTING.md" for item in root)
            else None,
            source,
        )
        return
    if repo == ".github":
        matches = "Signed-off-by" in contribution and "Working across machines" in contribution
    else:
        matches = (
            "Signed-off-by" in contribution
            and "working-across-machines" in contribution
            and ".github/blob/main/CONTRIBUTING.md" in contribution
        )
    audit.check(repo, "contribution instructions", matches, source)


def owner_declarations(repo, owners):
    if owners is None:
        return None
    entries = {}
    for line in owners.splitlines():
        parts = line.split("#", 1)[0].split()
        if parts:
            entries[parts[0]] = set(parts[1:])
    return all(entries.get(path) == {"@Mathews-Tom"} for path in RULE_PATHS[repo])


def board_link(repo, board):
    query = """
      query($org: String!, $number: Int!) {
        organization(login: $org) {
          projectV2(number: $number) {
            closed
            repositories(first: 100) {
              nodes { nameWithOwner }
              pageInfo { hasNextPage }
            }
          }
        }
      }
    """
    result = gh(
        "api", "graphql", "-f", f"query={query}", "-f", f"org={ORG}", "-F", f"number={board}"
    )
    try:
        project = result["data"]["organization"]["projectV2"]
        repos = project["repositories"]
        if result.get("errors") or repos["pageInfo"]["hasNextPage"]:
            return None
        return not project["closed"] and any(
            r["nameWithOwner"].lower() == f"{ORG}/{repo}".lower() for r in repos["nodes"]
        )
    except (KeyError, TypeError):
        return None


def guardrail_range(audit, procedure, app):
    source = f"{PROCEDURE} step 5; {APP_POLICY}#engineering-guardrails; {KNOWN_RANGE}"
    matches = None
    if procedure is not None and app is not None:
        section = app.partition("## Engineering guardrails")[2].split("\n## ", 1)[0]
        numbers = {int(n) for n in re.findall(r"^\|\s*(\d+)\s*\|", section, re.M)}
        step = next((line for line in procedure.splitlines() if "**Rules.**" in line), "")
        span = re.search(r"\((\d+)[–—-](\d+)\)", step)
        if numbers:
            matches = "#engineering-guardrails" in step and (
                span is None or (int(span[1]), int(span[2])) == (min(numbers), max(numbers))
            )
    audit.check(".github", "engineering guardrail reference", matches, source)


def collect():
    audit = Audit()
    audit.private()
    contributions_by_repo = {}
    for repo, (ci, board) in REPOS.items():
        scope = f"repos/{ORG}/{repo}"
        meta = gh("api", scope)
        if not isinstance(meta, dict) or meta.get("private") is not False:
            audit.check(repo, "public repository availability", None, POLICY)
            continue
        audit.check(repo, "auto-merge", meta.get("allow_auto_merge"), f"{POLICY}#rules (rule 10)")
        inventory = gh("api", f"{scope}/rulesets?per_page=100")
        for name, branch in [("main", "main")] + (
            [("release branches", "release")] if repo == "spot64" else []
        ):
            entry = next((r for r in inventory or [] if r.get("name") == name), None)
            detail = gh("api", f"{scope}/rulesets/{entry['id']}") if entry else None
            if inventory is not None and len(inventory) < 100 and entry is None:
                detail = {}
            rule_checks(audit, f"{repo}:{branch}", detail, ci, branch)
        owners = contents(repo, ".github/CODEOWNERS")
        errors = gh("api", f"{scope}/codeowners/errors")
        audit.check(
            repo,
            "CODEOWNERS file validity",
            None
            if owners is None or errors is None
            else bool(re.search(r"^\S+\s+@", owners, re.M)) and errors.get("errors") == [],
            f"{POLICY}#rules (rule 7); {POLICY}#changing-the-rules",
        )
        audit.check(
            repo,
            "rule-file owner declarations",
            owner_declarations(repo, owners),
            f"{POLICY}#changing-the-rules; "
            + (
                f"{APP_POLICY}#changing-the-rules"
                if repo == "spot64"
                else f"https://github.com/{ORG}/{repo}/blob/main/.github/CODEOWNERS"
            ),
        )
        contribution = contents(repo, "CONTRIBUTING.md")
        contributions_by_repo[repo] = contribution
        root = gh("api", f"{scope}/contents") if contribution is None else None
        contributions(audit, repo, root, contribution)
        labels = gh("api", f"{scope}/labels?per_page=100")
        observed = {
            label["name"]
            for label in labels or []
            if label["name"].startswith(("machine:", "needs:", "needs-test:"))
        }
        audit.check(
            repo,
            "coordination labels",
            None if labels is None or len(labels) == 100 else observed == LABELS,
            f"{POLICY}#machines",
        )
        audit.check(
            repo,
            "linked active board",
            board_link(repo, board),
            f"{POLICY}#working-across-machines",
        )
        fields = gh(
            "project",
            "field-list",
            str(board),
            "--owner",
            ORG,
            "--format",
            "json",
            "--limit",
            "100",
        )
        for name, expected in (("Status", STATUSES), ("Machine", MACHINES)):
            audit.check(
                repo,
                f"board {name}",
                field_check(fields.get("fields") if fields else None, name, expected),
                f"{POLICY}#working-across-machines; "
                f"{POLICY}#machines; scripts/spot64_coord.py (board_set, release status)",
            )
    procedure = (
        contents(".github", "review-procedure.md") if ".github" in contributions_by_repo else None
    )
    guardrail_range(audit, procedure, contributions_by_repo.get("spot64"))
    return audit.findings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary", action="store_true", help="Only report aggregate counts")
    args = parser.parse_args()
    findings = collect()
    if not args.summary:
        for finding in findings:
            print(f"{finding.state}: {finding.scope}: {finding.check} [{finding.source}]")
    print(
        "; ".join(
            f"{state}={sum(f.state == state for f in findings)}"
            for state in ("compliant", "drift", "unknown")
        )
    )


if __name__ == "__main__":
    main()

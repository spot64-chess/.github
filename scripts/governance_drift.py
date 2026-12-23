#!/usr/bin/env python3
"""Local, read-only governance audit. No output is published or applied to GitHub."""

from __future__ import annotations

import argparse
import base64
import json
import re
import subprocess
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

ORG = "spot64-chess"
POLICY = f"https://github.com/{ORG}/.github/blob/main/CONTRIBUTING.md"
PROCEDURE = f"https://github.com/{ORG}/.github/blob/main/review-procedure.md"
APP_POLICY = f"https://github.com/{ORG}/spot64/blob/main/CONTRIBUTING.md"
KNOWN_RANGE = f"https://github.com/{ORG}/.github/issues/4"
PRIVATE_SCOPE = "private repositories"
CONTRIBUTION_FILE_GUIDANCE = (
    "https://docs.github.com/en/communities/setting-up-your-project-for-healthy-contributions/"
    "setting-guidelines-for-repository-contributors#adding-a-contributingmd-file"
)
# Organisation CONTRIBUTING.md: Working across machines, Rules 7 and 10.
REPOS = {
    ".github": ("Gate", 3),
    "spot64": ("Gate", 1),
    "spot64bot": ("Gate", 3),
    "website": ("Validate site", 2),
}
MACHINES = {"linux-5090", "windows-4080", "mac", "mac-old"}
# Organisation CONTRIBUTING.md requires identical board options; coordinator
# board_set callers and release_status define the actual Status vocabulary.
# Declared rule-file ownership, not a general CODEOWNERS glob interpreter.
RULE_PATHS = {
    ".github": {
        "/CONTRIBUTING.md",
        "/review-procedure.md",
        "/scripts/",
        "/tests/",
        "/.github/",
    },
    "spot64": {"/CONTRIBUTING.md", "/.github/", "/scripts/check.sh", "/scripts/ci_areas.py"},
    "spot64bot": {"*"},
    "website": {"/.github/"},
}
STATUSES = {"Todo", "In progress", "In review", "Done"}
LABELS = {f"{prefix}:{machine}" for prefix in ("machine", "needs") for machine in MACHINES}
# Rule 5 names the manual cross-OS checks; Linux is covered by CI.
LABELS |= {"needs-test:windows", "needs-test:mac"}

JsonObject = dict[str, Any]


@dataclass(frozen=True)
class Finding:
    scope: str
    check: str
    state: str
    source: str


class Audit:
    def __init__(self) -> None:
        self.findings: list[Finding] = []

    def check(self, scope: str, check: str, matches: bool | None, source: str) -> None:
        state = "unknown" if matches is None else "compliant" if matches else "drift"
        self.findings.append(Finding(scope, check, state, source))

    def private(self) -> None:
        self.findings.append(
            Finding(
                PRIVATE_SCOPE,
                "enforcement and plan eligibility",
                "unknown",
                f"{POLICY}#working-across-machines; public-only audit; private plan and "
                "protection availability not established by public observations",
            )
        )


def gh(*args: str) -> Any:
    """Only this module's fixed read-only queries reach the CLI; errors are unknown."""
    try:
        result = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=15)
        return json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def contents(repo: str, path: str) -> str | None:
    value = gh("api", f"repos/{ORG}/{repo}/contents/{quote(path, safe='/')}")
    if not isinstance(value, dict) or value.get("encoding") != "base64":
        return None
    try:
        return base64.b64decode(value["content"]).decode()
    except (KeyError, ValueError):
        return None


def field_check(fields: list[JsonObject] | None, name: str, expected: set[str]) -> bool | None:
    if fields is None:
        return None
    selected = [field for field in fields if field.get("name") == name]
    return (
        len(selected) == 1
        and selected[0].get("type") == "ProjectV2SingleSelectField"
        and {option["name"] for option in selected[0].get("options", [])} == expected
    )


def rule_checks(audit: Audit, scope: str, ruleset: JsonObject | None, ci: str, branch: str) -> None:
    source = f"{POLICY}#rules (rule 7)"
    if ruleset is None:
        for name in ("active branch protection", "required checks", "code-owner review"):
            audit.check(scope, name, None, source)
        return
    conditions = ruleset.get("conditions", {})
    ref_name = conditions.get("ref_name", {}) if isinstance(conditions, dict) else None
    include = ref_name.get("include", []) if isinstance(ref_name, dict) else None
    exclude = ref_name.get("exclude", []) if isinstance(ref_name, dict) else None
    target: bool | None
    target = (
        None
        if include is None or exclude is None
        else (
            "~DEFAULT_BRANCH" in include or "refs/heads/main" in include
            if branch == "main"
            else "refs/heads/release/*" in include
        )
    )
    rules = {rule["type"]: rule.get("parameters", {}) for rule in ruleset.get("rules", [])}
    audit.check(
        scope,
        "active branch protection",
        None
        if target is None
        else (
            ruleset.get("enforcement") == "active"
            and target
            and not exclude
            and "pull_request" in rules
        ),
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


def contribution_file(repo: str) -> tuple[str | None, bool]:
    """Read an eligible repository-local community file; distinguish absent from unknown."""
    scope = f"repos/{ORG}/{repo}/contents"
    root = gh("api", scope)
    if not isinstance(root, list) or len(root) >= 1000:
        return None, False
    for directory in (".github", "", "docs"):
        if directory and not any(item.get("name") == directory for item in root):
            continue
        entries = gh("api", f"{scope}/{directory}") if directory else root
        if not isinstance(entries, list) or len(entries) >= 1000:
            return None, False
        # GitHub documents a case-insensitive CONTRIBUTING name, with or
        # without an extension. Rich-text rendering support is separate.
        candidates = [
            name
            for item in entries
            if isinstance(name := item.get("name"), str)
            and name.partition(".")[0].casefold() == "contributing"
            and item.get("type") != "dir"
        ]
        if len(candidates) > 1:
            # GitHub documents directory precedence, not same-directory ties.
            return None, False
        if candidates:
            name = candidates[0]
            path = f"{directory}/{name}" if directory else name
            return contents(repo, path), False
    return None, True


def contribution_matches(repo: str, text: str | None, absent: bool) -> bool | None:
    if text is None:
        return False if absent else None
    if repo == ".github":
        return "Signed-off-by" in text and "Working across machines" in text
    return (
        "Signed-off-by" in text
        and "working-across-machines" in text
        and ".github/blob/main/CONTRIBUTING.md" in text
    )


def contributions(
    audit: Audit,
    repo: str,
    contribution: str | None,
    absent: bool,
    canonical: bool | None,
) -> None:
    source = f"{POLICY} (DCO; Working across machines; rule 5); {CONTRIBUTION_FILE_GUIDANCE}"
    if repo != ".github" and absent:
        # GitHub inherits the public .github community health file when no
        # repository-local file exists. Absence alone is not a policy discrepancy.
        audit.check(repo, "inherited contribution instructions", canonical, source)
    else:
        audit.check(
            repo,
            "contribution instructions",
            contribution_matches(repo, contribution, absent),
            source,
        )


def owner_declarations(repo: str, owners: str | None) -> bool | None:
    if owners is None:
        return None
    entries: dict[str, set[str]] = {}
    for line in owners.splitlines():
        parts = line.split("#", 1)[0].split()
        if parts:
            entries[parts[0]] = set(parts[1:])
    return all(entries.get(path) == {"@Mathews-Tom"} for path in RULE_PATHS[repo])


def board_link(repo: str, board: int) -> bool | None:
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


def guardrail_range(audit: Audit, procedure: str | None, app: str | None) -> None:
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


def collect() -> list[Finding]:
    audit = Audit()
    audit.private()
    contributions_by_repo: dict[str, str | None] = {}
    canonical: bool | None = None
    public = gh("api", f"orgs/{ORG}/repos?type=public&per_page=100")
    public_coverage = None
    if isinstance(public, list) and len(public) < 100:
        public_coverage = all(repo.get("name") in REPOS for repo in public)
    # A new public repository lacks documented check/board expectations until
    # policy is updated; don't silently pass or guess its expected configuration.
    audit.check(
        ORG,
        "documented public repository coverage",
        True if public_coverage else None,
        f"{POLICY}#working-across-machines; {POLICY}#rules (rule 7)",
    )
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
        contribution, absent = contribution_file(repo)
        contributions_by_repo[repo] = contribution
        if repo == ".github":
            canonical = contribution_matches(repo, contribution, absent)
        contributions(audit, repo, contribution, absent, canonical)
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
            f"{POLICY}#machines; {POLICY}#rules (rule 5)",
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


def summary(findings: list[Finding]) -> str:
    public = [finding for finding in findings if finding.scope != PRIVATE_SCOPE]
    counts = [
        f"{state}={sum(f.state == state for f in public)}"
        for state in ("compliant", "drift", "unknown")
    ]
    counts.append(f"private-limitations={len(findings) - len(public)}")
    return "; ".join(counts)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary", action="store_true", help="Only report aggregate counts")
    args = parser.parse_args()
    findings = collect()
    if not args.summary:
        for finding in findings:
            print(f"{finding.state}: {finding.scope}: {finding.check} [{finding.source}]")
    print(summary(findings))


if __name__ == "__main__":
    main()

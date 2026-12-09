#!/usr/bin/env python3
"""Local contributor triage. Recommendations only; does not modify GitHub."""

from __future__ import annotations

import argparse
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import combinations
from urllib.parse import urlencode

from scripts import spot64_coord as coord
from scripts.maintenance_briefing import Report, pages, public_repositories
from scripts.spot64_pr_lifecycle import Record, gh_json, timestamp

DUPLICATE_THRESHOLD = 0.65
SECTIONS = (
    "New issues",
    "First-time contributors",
    "Possible duplicate pairs",
    "Onboarding friction",
    "Good-first candidates",
)
HISTORY_LIMIT = 30
STOP_WORDS = set(
    "a an the of on in it is to and or for with from by this that as be at not are "
    "why proposed scope acceptance criteria suggested priority follow organisation "
    "contribution procedure issue ticket spot64 check changes change".split()
)
MAINTAINER_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}
SETUP = re.compile(r"\b(?:setup|set.up|install\w*|offline.demo|onboard\w*|prerequisite\w*)\b", re.I)
FAILURE = re.compile(r"\b(?:fail\w*|error\w*|broken|cannot|can't|unable|missing|blocked)\b", re.I)
CI_ONLY = re.compile(r"\b(?:CI.only|only (?:on |in )?CI|fail\w* (?:on|in) CI)\b", re.I)
ACCEPTANCE = re.compile(
    r"^#{1,6}\s+(?:proposed scope and acceptance|acceptance.*|expected.*|"
    r"checks?|verification|test plan|criteria)\s*$",
    re.I | re.M,
)
TEST_TARGET = re.compile(r"\btests/[\w./-]+\.(?:py|ts|tsx)\b")
EXECUTABLE = re.compile(
    r"\b(?:pytest|ruff|mypy|playwright|pnpm|script\w*|test\w*|validate\w*|check\w*)\b", re.I
)
SMALL = re.compile(r"\bsize\s*[:=* ]+\s*s\b", re.I)
TASK = re.compile(
    r"\b(?:docs?|documentation|typo|readme|test\w*|fix|validation|accessibility)\b", re.I
)
RISK = re.compile(
    r"\b(?:GPU|CUDA|RTX|credentials?|secrets?|tokens?|API keys?|signing|publication|"
    r"release|rules? change|governance|CODEOWNERS|rulesets?|deploy\w*|live accounts?|"
    r"migration\w*|benchmarks?|Windows.only|macOS.only)\b",
    re.I,
)
NO_EXTERNAL = re.compile(
    r"\b(?:no|without) (?:a |any |real )?(?:GPU|credentials?|secrets?|tokens?|API keys?)\b",
    re.I,
)


@dataclass(frozen=True)
class Item:
    repo: str
    number: int
    title: str
    body: str
    login: str
    association: str
    is_bot: bool
    pr: bool
    opened: datetime
    state: str
    labels: frozenset[str]
    assigned: bool

    @classmethod
    def from_row(cls, repo: str, row: Record) -> Item:
        user = row.get("user") or {}
        return cls(
            repo,
            int(row["number"]),
            row["title"],
            row.get("body") or "",
            user.get("login", ""),
            row.get("author_association", ""),
            user.get("type") == "Bot" or user.get("login", "").endswith("[bot]"),
            "pull_request" in row,
            timestamp(row["created_at"]),
            row["state"],
            frozenset(label["name"].lower() for label in row["labels"]),
            bool(row.get("assignees")),
        )

    @property
    def url(self) -> str:
        kind = "pull" if self.pr else "issues"
        return f"https://github.com/{self.repo}/{kind}/{self.number}"

    @property
    def external(self) -> bool:
        return (
            bool(self.login) and not self.is_bot and self.association not in MAINTAINER_ASSOCIATIONS
        )


def tokens(text: str) -> set[str]:
    # Exclude URLs, version fragments and common issue template words.
    return set(re.findall(r"\b[a-z]{2,}\b", re.sub(r"https?://\S+", "", text.lower()))) - STOP_WORDS


def similarity(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a or b else 0.0


def duplicate_score(a: Item, b: Item) -> float:
    left, right = tokens(a.title), tokens(b.title)
    if len(left & right) < 2:
        return 0.0
    return 0.65 * similarity(left, right) + 0.35 * similarity(tokens(a.body), tokens(b.body))


def duplicate_pairs(items: list[Item]) -> list[tuple[Item, Item, float]]:
    issues = sorted((item for item in items if not item.pr), key=lambda item: item.url)
    pairs = []
    for a, b in combinations(issues, 2):
        if a.state != "open" and b.state != "open":
            continue
        score = duplicate_score(a, b)
        if score >= DUPLICATE_THRESHOLD:
            pairs.append((a, b, score))
    return pairs


def friction(item: Item, first: bool) -> list[str]:
    if not item.external:
        return []
    reasons = []
    # Both words must occur on the same line to avoid distant, unrelated matches.
    if any(
        SETUP.search(line) and FAILURE.search(line)
        for line in [item.title, *item.body.splitlines()]
    ):
        reasons.append("setup/install/demo failure mention")
    if (
        first
        and item.pr
        and any(
            CI_ONLY.search(line) and FAILURE.search(line)
            for line in [item.title, *item.body.splitlines()]
        )
    ):
        reasons.append("first-PR CI/local mismatch mention")
    return reasons


def good_first(item: Item) -> str | None:
    if (
        item.pr
        or item.state != "open"
        or item.assigned
        or any(
            label.startswith(("machine:", "needs:", "needs-test:")) or label in {"blocked", "epic"}
            for label in item.labels
        )
    ):
        return None
    body = item.body
    if RISK.search(NO_EXTERNAL.sub("", item.title + "\n" + body)):
        return None
    bounded = (
        "good first issue" in item.labels
        or SMALL.search(body)
        or (
            TASK.search(item.title)
            and not re.search(r"\b(?:epic|milestone|roadmap|all)\b", item.title, re.I)
        )
    )
    # Require written acceptance and a local test/check, not just a label or title.
    if not bounded or not (heading := ACCEPTANCE.search(body)):
        return None
    section = re.split(r"^#{1,6}\s+", body[heading.end() :], maxsplit=1, flags=re.M)[0]
    criteria = re.findall(r"^\s*[-*]\s+\[ \]\s+(.+)$", section, re.M)
    checklist = 1 <= len(criteria) <= 5 and any(EXECUTABLE.search(row) for row in criteria)
    # A specific failing test plus a short expected behaviour is also executable.
    focused_test = (
        not criteria
        and TASK.search(item.title)
        and TEST_TARGET.search(body)
        and 1 <= len(section.split()) <= 100
        and EXECUTABLE.search(section)
    )
    if not (checklist or focused_test):
        return None
    return (
        "bounded acceptance + local test/check; "
        "no detected credential, GPU or maintainer-only requirement"
    )


def earliest_item(repo: str, login: str) -> int | None:
    query = urlencode(
        {"state": "all", "creator": login, "sort": "created", "direction": "asc", "per_page": 1}
    )
    records = gh_json("api", f"repos/{repo}/issues?{query}")
    return int(records[0]["number"]) if records else None


def collect(now: datetime, days: int, include_private: bool = False) -> Report:
    report = Report(entries={section: [] for section in SECTIONS})
    public = report.fetch("public repository discovery", public_repositories)
    visible = set(public or ())
    if include_private:
        visible.update(report.fetch("repository discovery", coord.repositories) or ())

    cutoff = now - timedelta(days=days)
    items: dict[tuple[str, int], Item] = {}
    for repo in sorted(visible):
        source = f"https://github.com/{repo}/issues"
        for params in (
            {"state": "all", "since": cutoff.isoformat()},
            {"state": "open"},
        ):
            query = urlencode({**params, "per_page": 100})
            rows = report.fetch(
                f"{source} ({'recent' if 'since' in params else 'open'})",
                lambda: [Item.from_row(repo, row) for row in pages(f"repos/{repo}/issues?{query}")],
            )
            for item in rows or []:
                if item.state == "open" or item.opened >= cutoff:
                    items[item.repo, item.number] = item

    recent = sorted(
        (item for item in items.values() if item.opened >= cutoff),
        key=lambda item: (item.opened, item.url),
    )
    external = {(item.repo, item.login) for item in recent if item.external}
    histories: dict[tuple[str, str], int | None] = {}
    for repo, login in sorted(external)[:HISTORY_LIMIT]:
        histories[repo, login] = report.fetch(
            f"https://github.com/{repo}/issues (contributor history)",
            lambda: earliest_item(repo, login),
        )
        if histories[repo, login] is None:
            report.missing.append(
                f"https://github.com/{repo}/issues (first contribution unverified)"
            )
    if len(external) > HISTORY_LIMIT:
        extra = len(external) - HISTORY_LIMIT
        unit = "lookup" if extra == 1 else "lookups"
        report.missing.append(f"contributor history: {extra} {unit} beyond cap")

    friction_counts: Counter[str] = Counter()
    for item in recent:
        first = item.external and histories.get((item.repo, item.login)) == item.number
        if not item.pr:
            report.add("New issues", item.url)
        if first:
            report.add(
                "First-time contributors", f"{item.url} (first observed repository issue/PR)"
            )
        for reason in friction(item, first):
            report.add("Onboarding friction", f"{item.url} — {reason}")
            friction_counts[reason] += 1
    for reason, count in sorted(friction_counts.items()):
        if count > 1:
            report.add("Onboarding friction", f"Recurring: {reason} ({count} items)")
    for a, b, score in duplicate_pairs(list(items.values())):
        report.add("Possible duplicate pairs", f"{a.url} + {b.url} ({score:.2f})")
    for item in sorted(items.values(), key=lambda item: item.url):
        candidate_reason = good_first(item)
        if candidate_reason:
            report.add("Good-first candidates", f"{item.url} — CANDIDATE: {candidate_reason}")
    return report


def render(report: Report, days: int) -> str:
    lines = [
        f"Local contributor triage — last {days} days, plus current open issues",
        "Recommendations only; keep local.",
    ]
    for section, rows in report.entries.items():
        lines.extend(["", f"{section} ({len(rows)})", *rows])
    if report.missing:
        lines.extend(
            ["", "PARTIAL COVERAGE — unavailable observations:", *sorted(set(report.missing))]
        )
    else:
        lines.extend(["", "Collection complete within stated scope."])
    return "\n".join(lines)


def days_in_range(value: str) -> int:
    days = int(value)
    if not 1 <= days <= 90:
        raise argparse.ArgumentTypeError("days must be between 1 and 90")
    return days


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=days_in_range, default=30, metavar="N")
    parser.add_argument(
        "--include-private", action="store_true", help="authorised private local use only"
    )
    args = parser.parse_args()
    report = collect(datetime.now(UTC), args.days, args.include_private)
    print(render(report, args.days))
    return int(bool(report.missing))


if __name__ == "__main__":
    raise SystemExit(main())

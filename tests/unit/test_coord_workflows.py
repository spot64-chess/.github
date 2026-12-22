"""Offline coordination workflows through main() and the real gh subprocess adapter.

The existing unit tests cover parsing, hooks/GC, comment and title formatting,
individual board calls, discovery, dependency display and isolated refusals. Here
writes affect subsequent reads, including reads made by another machine. Only the
GitHub CLI contract used by these workflows is simulated; unknown calls fail closed.
"""

import importlib.util
import json
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "spot64_coord.py"
ORG = "spot64-chess"
APP = f"{ORG}/spot64"
WEB = f"{ORG}/website"
ISSUE = (WEB, 3)
BLOCKER = (APP, 4)
CLOSED = (APP, 6)
SAME_NUMBER = (APP, 3)
PULL = (WEB, 8)
UNRELATED_PULL = (WEB, 9)
MACHINES = ("mac", "linux-5090")
OPTIONS = {"Status": ("Todo", "In progress", "In review", "Done"), "Machine": MACHINES}


def lines(records: list[dict[str, Any]]) -> str:
    return "\n".join(map(json.dumps, records))


@dataclass
class TicketState:
    title: str
    labels: set[str] = field(default_factory=set)
    state: str = "open"
    branch: str | None = None
    blocked_by: tuple[tuple[str, int], ...] = ()
    comments: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class BoardItem:
    status: str | None = None
    machine: str | None = None


class SyntheticGitHub:
    """Small in-memory model of gh's projected output, labels, comments and projects."""

    def __init__(self) -> None:
        self.tickets = {
            ISSUE: TicketState("Link preview", blocked_by=(BLOCKER, CLOSED)),
            BLOCKER: TicketState("Product banner", {"machine:linux-5090"}),
            CLOSED: TicketState("Old banner", state="closed"),
            SAME_NUMBER: TicketState("Other repository's issue"),
            PULL: TicketState("Link preview PR", branch="fix/3-link-preview"),
            UNRELATED_PULL: TicketState("Other PR", branch="fix/33-other"),
        }
        self.linked = {"1": (APP, WEB), "2": (WEB,)}
        self.items = {
            "1": {SAME_NUMBER: BoardItem("Todo"), BLOCKER: BoardItem("In progress", "linux-5090")},
            "2": {ISSUE: BoardItem("Todo")},
        }
        self.fail_once: tuple[str, ...] | None = None
        self.machine = "mac"

    def comment(self, key: tuple[str, int], body: str, association: str, login: str) -> str:
        repo, number = key
        ticket = self.tickets[key]
        url = f"https://github.com/{repo}/issues/{number}#issuecomment-{len(ticket.comments) + 1}"
        ticket.comments.append(
            {"body": body, "author_association": association, "login": login, "html_url": url}
        )
        return url

    def rest_ticket(self, key: tuple[str, int]) -> dict[str, Any]:
        repo, number = key
        ticket = self.tickets[key]
        data = {
            "number": number,
            "title": ticket.title,
            "state": ticket.state,
            "repository_url": f"https://api.github.com/repos/{repo}",
            "labels": [{"name": name} for name in sorted(ticket.labels)],
        }
        if ticket.branch is not None:
            data["pull_request"] = {"url": f"https://api.github.com/repos/{repo}/pulls/{number}"}
        return data

    def graph_ticket(self, key: tuple[str, int]) -> dict[str, Any]:
        repo, number = key
        ticket = self.tickets[key]
        return {
            "number": number,
            "title": ticket.title,
            "state": ticket.state.upper(),
            "repository": {"nameWithOwner": repo},
            "labels": {"nodes": [{"name": name} for name in sorted(ticket.labels)]},
        }

    def related(self, key: tuple[str, int], relation: str) -> list[tuple[str, int]]:
        if relation == "blocked_by":
            return list(self.tickets[key].blocked_by)
        assert relation == "blocking"
        return [other for other, ticket in self.tickets.items() if key in ticket.blocked_by]

    def search_nodes(self) -> list[dict[str, Any]]:
        nodes = []
        for key, ticket in self.tickets.items():
            if ticket.state != "open":
                continue
            node = self.graph_ticket(key)
            if ticket.branch is None:
                for name, relation in (("blockedBy", "blocked_by"), ("blocking", "blocking")):
                    node[name] = {
                        "nodes": [
                            self.graph_ticket(other) for other in self.related(key, relation)
                        ],
                        "pageInfo": {"hasNextPage": False},
                    }
            nodes.append(node)
        return nodes

    @staticmethod
    def item_id(board: str, key: tuple[str, int]) -> str:
        return f"P{board}:{key[0]}:{key[1]}"

    def board_items(self, board: str) -> str:
        return json.dumps(
            {
                "items": [
                    {
                        "id": self.item_id(board, key),
                        "content": {"repository": key[0], "number": key[1]},
                        "status": item.status,
                        "machine": item.machine,
                    }
                    for key, item in self.items[board].items()
                ]
            }
        )

    @staticmethod
    def field_list(board: str) -> str:
        return json.dumps(
            {
                "fields": [
                    {
                        "name": field,
                        "id": f"P{board}:{field}",
                        "options": [
                            {"name": value, "id": f"P{board}:{field}:{value}"} for value in values
                        ],
                    }
                    for field, values in OPTIONS.items()
                ]
            }
        )

    def dispatch(self, args: tuple[str, ...]) -> str:
        match args:
            case ("api", "--paginate", path, "--jq", projection) if path == f"orgs/{ORG}/repos":
                assert projection == ".[] | select(.archived | not) | .full_name"
                return f"{APP}\n{WEB}\n"
            case ("api", "graphql", "--paginate", "-f", selector, "-f", query, "--jq", projection):
                if selector == f"org={ORG}" and "projectsV2(" in query:
                    assert (
                        projection
                        == ".data.organization.projectsV2.nodes[] | select(.closed | not)"
                    )
                    return lines([{"number": int(n), "id": f"P{n}"} for n in self.linked])
                if selector.startswith("id=P") and "repositories(" in query:
                    assert projection == ".data.node.repositories.nodes[].nameWithOwner"
                    return "\n".join(self.linked[selector.removeprefix("id=P")])
                if selector == f"search=org:{ORG} is:open archived:false" and "search(" in query:
                    assert projection == ".data.search.nodes[]"
                    return lines(self.search_nodes())
            case (
                "label",
                "list",
                "-R",
                repo,
                "--search",
                "machine:",
                "--limit",
                "100",
                "--json",
                "name",
            ):
                assert repo in (APP, WEB)
                return json.dumps([{"name": f"machine:{machine}"} for machine in MACHINES])
            case ("api", path) if path.startswith("repos/"):
                _, owner, repo, kind, number = path.split("/")
                assert kind == "issues"
                return json.dumps(self.rest_ticket((f"{owner}/{repo}", int(number))))
            case ("api", "--paginate", path, "--jq", projection):
                _, owner, repo, kind, number, *suffix = path.split("/")
                assert kind == "issues"
                key = (f"{owner}/{repo}", int(number))
                if suffix == ["comments"]:
                    assert (
                        projection
                        == ".[] | {body, author_association, html_url, login: .user.login}"
                    )
                    return lines(self.tickets[key].comments)
                if len(suffix) == 2 and suffix[0] == "dependencies":
                    assert projection == '.[] | select(.state == "open")'
                    return lines(
                        [
                            self.rest_ticket(other)
                            for other in self.related(key, suffix[1])
                            if self.tickets[other].state == "open"
                        ]
                    )
            case (
                "issue" | "pr" as kind,
                "edit" | "comment" as command,
                number,
                "-R",
                repo,
                flag,
                value,
            ):
                key = (repo, int(number))
                ticket = self.tickets[key]
                assert kind == ("pr" if ticket.branch else "issue")
                if command == "comment" and flag == "--body":
                    return self.comment(key, value, "MEMBER", f"fixture-{self.machine}")
                if command == "edit" and flag == "--add-label":
                    ticket.labels.add(value)
                    return ""
                if command == "edit" and flag == "--remove-label":
                    ticket.labels.discard(value)
                    return ""
            case (
                "pr",
                "list",
                "-R",
                repo,
                "--state",
                "open",
                "--limit",
                "100",
                "--json",
                "number,headRefName",
            ):
                return json.dumps(
                    [
                        {"number": number, "headRefName": ticket.branch}
                        for (owner, number), ticket in self.tickets.items()
                        if owner == repo and ticket.branch and ticket.state == "open"
                    ]
                )
            case (
                "pr",
                "list",
                "-R",
                repo,
                "--head",
                branch,
                "--state",
                "open",
                "--json",
                "number",
                "-q",
                ".[0].number",
            ):
                return next(
                    (
                        str(number)
                        for (owner, number), ticket in self.tickets.items()
                        if owner == repo and ticket.branch == branch and ticket.state == "open"
                    ),
                    "",
                )
            case (
                "project",
                "item-list",
                board,
                "--owner",
                "spot64-chess",
                "--format",
                "json",
                "--limit",
                "10000",
            ):
                return self.board_items(board)
            case ("project", "field-list", board, "--owner", "spot64-chess", "--format", "json"):
                return self.field_list(board)
            case (
                "project",
                "item-add",
                board,
                "--owner",
                "spot64-chess",
                "--url",
                url,
                "--format",
                "json",
            ):
                owner, repo, kind, number = url.removeprefix("https://github.com/").split("/")
                key = (f"{owner}/{repo}", int(number))
                assert key[0] in self.linked[board]
                assert kind == ("pull" if self.tickets[key].branch else "issues")
                assert key not in self.items[board], "duplicate project item"
                self.items[board][key] = BoardItem()
                return json.dumps({"id": self.item_id(board, key)})
            case (
                "project",
                "item-edit",
                "--project-id",
                project,
                "--id",
                item_id,
                "--field-id",
                field_id,
                *update,
            ):
                board = project.removeprefix("P")
                name = field_id.removeprefix(f"P{board}:")
                assert project == f"P{board}" and field_id == f"{project}:{name}"
                assert name in OPTIONS
                match update:
                    case ["--clear"]:
                        value = None
                    case ["--single-select-option-id", option]:
                        value = option.removeprefix(f"{project}:{name}:")
                        assert option == f"{project}:{name}:{value}"
                        assert value in OPTIONS[name]
                    case _:
                        raise AssertionError(f"Unsupported project field update: {update}")
                item = next(
                    item
                    for key, item in self.items[board].items()
                    if self.item_id(board, key) == item_id
                )
                setattr(item, name.lower(), value)
                return ""
        raise AssertionError(f"Unsupported synthetic gh command: {args}")

    def run(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        # Do not delegate any command to the host (especially gh or git).
        if argv[0] == "git":
            if argv[1:2] == ["-C"]:
                assert argv[3:] == ["rev-parse", "--show-toplevel"]
                return subprocess.CompletedProcess(argv, 0, str(SCRIPT.parents[1]), "")
            assert argv[1:2] == ["--no-optional-locks"]
            assert argv[4:] == ["remote", "get-url", "origin"]
            return subprocess.CompletedProcess(argv, 0, f"https://github.com/{WEB}.git\n", "")
        assert argv[0] == "gh"
        args = tuple(argv[1:])
        if args == self.fail_once:
            self.fail_once = None
            return subprocess.CompletedProcess(argv, 1, "", "synthetic transient error")
        return subprocess.CompletedProcess(argv, 0, self.dispatch(args), "")


@pytest.fixture
def workflow(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    # Setup and session-start must never read or write the operator's real configuration.
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    for key, subdir in (
        ("CLAUDE_CONFIG_DIR", "claude"),
        ("CODEX_HOME", "codex"),
        ("PI_CODING_AGENT_DIR", "omp"),
    ):
        monkeypatch.setenv(key, str(tmp_path / subdir))
    monkeypatch.setenv("SPOT64_COORD_REFRESHED", "1")
    spec = importlib.util.spec_from_file_location("coord_workflows", SCRIPT)
    assert spec is not None and spec.loader is not None
    coord = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(coord)
    github = SyntheticGitHub()
    monkeypatch.setattr(coord, "subprocess", SimpleNamespace(run=github.run))
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
        monkeypatch.delenv(name, raising=False)

    def command(machine: str, *args: str) -> int:
        # Each main() represents a new CLI invocation, not a long-lived process.
        for cached in (coord.repositories, coord.boards, coord.machines):
            cached.cache_clear()
        monkeypatch.setenv("SPOT64_MACHINE", machine)
        github.machine = machine
        return coord.main(list(args))

    return github, command


def test_agent_setup_and_shared_hooks(
    workflow, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    github, command = workflow
    assert command("mac", "claim", "website#3") == 0
    assert command("linux-5090", "ask", "website#3", "mac", "Check preview") == 0
    request = github.tickets[ISSUE].comments[-1]["html_url"]
    configs = (tmp_path / "claude/settings.json", tmp_path / "codex/hooks.json")
    existing = {
        "hooks": {
            "PreToolUse": [
                {"matcher": "Bash", "hooks": [{"type": "command", "command": "other-tool"}]}
            ]
        }
    }
    original = json.dumps(existing)
    for config in configs:
        config.parent.mkdir()
        config.write_text(original, encoding="utf-8")
    omp = tmp_path / "omp/hooks/pre"
    omp.mkdir(parents=True)
    unrelated = omp / "unrelated.js"
    unrelated.write_text("export default function() {}", encoding="utf-8")
    assert command("mac", "setup", "mac") == 0
    capsys.readouterr()
    installed = tmp_path / ".local/share/spot64/coord/spot64_coord.py"
    assert installed.read_bytes() == SCRIPT.read_bytes()
    extension = omp / "spot64-coord.js"
    contents = extension.read_text(encoding="utf-8")
    for config in configs:
        setup = json.loads(config.read_text(encoding="utf-8"))
        assert (
            setup["hooks"]["PreToolUse"][0]["hooks"][0]
            == (existing["hooks"]["PreToolUse"][0]["hooks"][0])
        )
        backup = config.with_name(config.name + ".bak-spot64coord")
        assert backup.read_text(encoding="utf-8") == original
        for event, action in (("SessionStart", "hook-session"), ("PreToolUse", "hook-pretool")):
            hook = setup["hooks"][event][0]["hooks"][-1]
            argv = shlex.split(hook["command"])
            assert Path(argv[-2]) == installed and argv[-1] == action
        # Both hook configurations use the same session-start protocol.
        assert command("mac", "hook-session") == 0
        context = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
        assert 'website#3 [In progress] "Link preview"' in context
        assert "Waiting on this machine" in context and request in context
    before = {file: file.stat().st_mtime_ns for file in (*configs, extension)}
    assert command("mac", "install-hooks") == 0
    assert all(file.stat().st_mtime_ns == stamp for file, stamp in before.items())
    assert unrelated.read_text(encoding="utf-8") == "export default function() {}"
    assert extension.read_text(encoding="utf-8") == contents
    assert all(not list(file.parent.glob(file.name + ".bak-spot64coord-*")) for file in configs)
    capsys.readouterr()
    github.fail_once = (
        "api",
        "--paginate",
        f"repos/{WEB}/issues/3/comments",
        "--jq",
        ".[] | {body, author_association, html_url, login: .user.login}",
    )
    # An error late in session-start must not turn a real request into "nothing pending".
    assert command("mac", "hook-session") == 0
    context = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert "status unavailable" in context and "synthetic transient error" in context
    assert "Waiting on this machine: nothing" not in context


def test_setup_refuses_unrelated_omp_file(
    workflow, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, command = workflow
    extension = tmp_path / "omp/hooks/pre/spot64-coord.js"
    extension.parent.mkdir(parents=True)
    original = "export default function userOwnedHook() {}"
    extension.write_text(original, encoding="utf-8")
    assert command("mac", "setup", "mac") == 2
    assert "belongs to the user" in capsys.readouterr().out
    assert extension.read_text(encoding="utf-8") == original


def test_prepublication_hook_refuses_conflicts_and_partial_reads(
    workflow, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    github, command = workflow
    assert command("mac", "claim", "website#3") == 0
    capsys.readouterr()
    event_file = tmp_path / "event.json"
    event_file.write_text(
        json.dumps({"tool_input": {"command": "gh pr create --head fix/3-link-preview"}}),
        encoding="utf-8",
    )
    event = str(event_file)
    assert command("linux-5090", "hook-pretool", event) == 0
    decision = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    assert "website#3 (Link preview) is claimed by mac" in decision["permissionDecisionReason"]
    assert command("mac", "hook-pretool", event) == 0
    assert not capsys.readouterr().out
    github.fail_once = ("api", f"repos/{WEB}/issues/3")
    assert command("mac", "hook-pretool", event) == 0
    decision = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    assert "synthetic transient error" in decision["permissionDecisionReason"]
    github.fail_once = ("api", f"repos/{WEB}/issues/3")
    assert command("mac", "check", "fix/3-link-preview") == 2
    assert "UNAVAILABLE" in capsys.readouterr().out
    # A subsequent complete read may pass, but a failed PR lookup must not.
    github.fail_once = (
        "pr",
        "list",
        "-R",
        WEB,
        "--head",
        "fix/3-link-preview",
        "--state",
        "open",
        "--json",
        "number",
        "-q",
        ".[0].number",
    )
    assert command("mac", "hook-pretool", event) == 0
    decision = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    assert "synthetic transient error" in decision["permissionDecisionReason"]


def test_claim_refusal_and_agreed_handover(workflow, capsys: pytest.CaptureFixture[str]) -> None:
    github, command = workflow
    assert command("mac", "claim", "website#3") == 0
    assert "website#3 is blocked by spot64#4" in capsys.readouterr().out
    assert github.tickets[ISSUE].labels == {"machine:mac"}
    for board in ("1", "2"):
        assert github.items[board][ISSUE] == BoardItem("In progress", "mac")
    assert github.items["1"][SAME_NUMBER] == BoardItem("Todo")

    assert command("linux-5090", "claim", "website#3") == 1
    assert "Not claimed" in capsys.readouterr().out
    assert command("linux-5090", "check", "fix/3-link-preview") == 1
    assert github.tickets[ISSUE].labels == {"machine:mac"}
    assert len(github.tickets[ISSUE].comments) == 1
    assert all(github.items[board][ISSUE].machine == "mac" for board in ("1", "2"))

    github.comment(ISSUE, "Agreed: Linux will take this ticket.", "MEMBER", "fixture-mac")
    assert command("linux-5090", "claim", "website#3", "--takeover") == 0
    assert "taken over from mac" in github.tickets[ISSUE].comments[-1]["body"]
    assert github.tickets[ISSUE].labels == {"machine:linux-5090"}
    assert all(github.items[board][ISSUE].machine == "linux-5090" for board in ("1", "2"))
    assert command("mac", "check", "fix/3-link-preview") == 1
    assert command("linux-5090", "check", "fix/3-link-preview") == 0
    assert command("linux-5090", "status") == 0
    status = capsys.readouterr().out
    assert 'website#3 [In progress] "Link preview"' in status
    assert "spot64#4 blocks website#3 (open)" in status


def test_give_back_then_reclaim_by_another_machine(
    workflow, capsys: pytest.CaptureFixture[str]
) -> None:
    github, command = workflow
    github.tickets[BLOCKER].state = "closed"
    assert command("mac", "claim", "website#3") == 0
    assert command("mac", "release", "website#3") == 0
    assert github.tickets[ISSUE].labels == set()
    assert all(github.items[board][ISSUE] == BoardItem("Todo") for board in ("1", "2"))
    assert command("linux-5090", "status") == 0
    available = capsys.readouterr().out.split("Unclaimed and unblocked: ", 1)[1]
    assert 'website#3 "Link preview"' in available
    assert command("linux-5090", "claim", "website#3") == 0
    assert github.tickets[ISSUE].labels == {"machine:linux-5090"}
    assert all(
        github.items[board][ISSUE] == BoardItem("In progress", "linux-5090") for board in ("1", "2")
    )


def test_dependency_closure_makes_ticket_available(
    workflow, capsys: pytest.CaptureFixture[str]
) -> None:
    github, command = workflow
    assert command("mac", "status") == 0
    status = capsys.readouterr().out
    assert "website#3 is blocked by spot64#4 (open, held by linux-5090)" in status
    assert "spot64#6" not in status
    assert "website#3" not in status.split("Unclaimed and unblocked: ", 1)[1].splitlines()[0]

    # External GitHub lifecycle event: blocker was closed after its work merged.
    github.tickets[BLOCKER].state = "closed"
    assert command("mac", "status") == 0
    status = capsys.readouterr().out
    assert "Open dependencies:\n  none" in status
    assert 'website#3 "Link preview"' in status.split("Unclaimed and unblocked: ", 1)[1]


def test_member_request_and_answer_follow_the_ticket(
    workflow, capsys: pytest.CaptureFixture[str]
) -> None:
    github, command = workflow
    # Supported PR path, with a real request written through ask(), then surfaced by status().
    assert command("mac", "ask", "website#8", "linux-5090", "Check the preview") == 0
    request = github.tickets[PULL].comments[-1]
    assert github.tickets[PULL].labels == {"needs:linux-5090"}
    assert request["body"] == "For **linux-5090** (from mac): Check the preview"
    public_url = github.comment(PULL, "For **linux-5090**: another note", "NONE", "visitor")
    capsys.readouterr()
    assert command("linux-5090", "status") == 0
    output = capsys.readouterr().out
    assert f"request by fixture-mac: {request['html_url']}" in output
    assert "skipped 1 later" in output
    assert public_url not in output
    assert command("linux-5090", "answer", "website#8", "Checked") == 0
    assert github.tickets[PULL].labels == set()
    assert github.tickets[PULL].comments[-1]["body"] == "From **linux-5090**: Checked"
    assert command("linux-5090", "status") == 0
    assert "Waiting on this machine: nothing" in capsys.readouterr().out


def test_review_and_done_lifecycle(workflow, capsys: pytest.CaptureFixture[str]) -> None:
    github, command = workflow
    assert command("mac", "claim", "website#3") == 0
    assert command("mac", "release", "website#3", "--review") == 0
    assert github.tickets[ISSUE].labels == github.tickets[PULL].labels == {"machine:mac"}
    assert not github.tickets[UNRELATED_PULL].labels
    for board in ("1", "2"):
        assert (
            github.items[board][ISSUE] == github.items[board][PULL] == BoardItem("In review", "mac")
        )
        assert UNRELATED_PULL not in github.items[board]
    capsys.readouterr()
    assert command("linux-5090", "check", "fix/3-link-preview") == 1
    conflict = capsys.readouterr().out
    assert "website#8 (Link preview PR) is claimed by mac" in conflict
    assert "website#3 (Link preview) is claimed by mac" in conflict

    # GitHub closes a merged PR and its linked issue; release --done operates on the issue.
    github.tickets[PULL].state = github.tickets[ISSUE].state = "closed"
    assert command("mac", "release", "website#3", "--done") == 0
    assert github.tickets[ISSUE].labels == set()
    assert all(github.items[board][ISSUE] == BoardItem("Done") for board in ("1", "2"))
    capsys.readouterr()
    assert command("mac", "status") == 0
    status = capsys.readouterr().out
    assert "website#3" not in status and "website#8" not in status


def test_board_failure_leaves_claim_authoritative_and_retry_reconciles(
    workflow, capsys: pytest.CaptureFixture[str]
) -> None:
    github, command = workflow
    github.fail_once = (
        "project",
        "item-edit",
        "--project-id",
        "P1",
        "--id",
        github.item_id("1", ISSUE),
        "--field-id",
        "P1:Machine",
        "--single-select-option-id",
        "P1:Machine:mac",
    )
    assert command("mac", "claim", "website#3") == 0
    assert "warning: board not updated:" in capsys.readouterr().err
    assert github.tickets[ISSUE].labels == {"machine:mac"}
    assert github.items["1"][ISSUE] == BoardItem("In progress")
    assert github.items["2"][ISSUE] == BoardItem("In progress", "mac")
    assert command("linux-5090", "claim", "website#3") == 1
    assert command("mac", "claim", "website#3") == 0
    assert all(
        github.items[board][ISSUE] == BoardItem("In progress", "mac") for board in ("1", "2")
    )
    assert not capsys.readouterr().err


def test_board_clear_failure_leaves_release_authoritative_and_retry_reconciles(
    workflow, capsys: pytest.CaptureFixture[str]
) -> None:
    github, command = workflow
    assert command("mac", "claim", "website#3") == 0
    github.fail_once = (
        "project",
        "item-edit",
        "--project-id",
        "P1",
        "--id",
        github.item_id("1", ISSUE),
        "--field-id",
        "P1:Machine",
        "--clear",
    )
    assert command("mac", "release", "website#3") == 0
    warning = capsys.readouterr().err
    assert "warning: board not updated:" in warning
    assert "synthetic transient error" in warning
    assert github.tickets[ISSUE].labels == set()
    assert github.items["1"][ISSUE] == BoardItem("Todo", "mac")
    assert github.items["2"][ISSUE] == BoardItem("Todo")

    assert command("mac", "release", "website#3") == 0
    assert github.tickets[ISSUE].labels == set()
    assert all(github.items[board][ISSUE] == BoardItem("Todo") for board in ("1", "2"))
    assert not capsys.readouterr().err


def test_partial_review_release_fails_then_reconciles(
    workflow, capsys: pytest.CaptureFixture[str]
) -> None:
    github, command = workflow
    assert command("mac", "claim", "website#3") == 0
    github.fail_once = ("pr", "edit", "8", "-R", WEB, "--add-label", "machine:mac")
    with pytest.raises(SystemExit, match="synthetic transient error"):
        command("mac", "release", "website#3", "--review")
    assert github.tickets[ISSUE].labels == {"machine:mac"}
    assert all(github.items[board][ISSUE].status == "In review" for board in ("1", "2"))
    assert github.tickets[PULL].labels == set()
    assert command("linux-5090", "check", "fix/3-link-preview") == 1
    assert command("mac", "release", "website#3", "--review") == 0
    assert github.tickets[PULL].labels == {"machine:mac"}
    assert all(github.items[board][PULL] == BoardItem("In review", "mac") for board in ("1", "2"))
    assert "Labelled PR website#8" in capsys.readouterr().out


def test_failed_answer_comment_keeps_request_pending_until_retry(
    workflow, capsys: pytest.CaptureFixture[str]
) -> None:
    github, command = workflow
    assert command("mac", "ask", "website#3", "linux-5090", "Check this") == 0
    github.fail_once = (
        "issue",
        "comment",
        "3",
        "-R",
        WEB,
        "--body",
        "From **linux-5090**: Checked",
    )
    with pytest.raises(SystemExit, match="synthetic transient error"):
        command("linux-5090", "answer", "website#3", "Checked")
    assert github.tickets[ISSUE].labels == {"needs:linux-5090"}
    assert len(github.tickets[ISSUE].comments) == 1
    assert command("linux-5090", "status") == 0
    assert "request by fixture-mac" in capsys.readouterr().out
    assert command("linux-5090", "answer", "website#3", "Checked") == 0
    assert github.tickets[ISSUE].labels == set()
    assert github.tickets[ISSUE].comments[-1]["body"] == "From **linux-5090**: Checked"

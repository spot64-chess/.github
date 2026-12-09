from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
import threading
import time
from dataclasses import replace
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from bot.config import Config, scrubbed_env
from bot.github import GitHub
from bot.policy import Pull, codeowners, decide
from bot.proxy import Audit, Proxy, signature
from bot.queue import Queue, route
from bot.review import ReviewError, Worktrees, model_order, parse_verdict
from bot.service import Worker, webhook_handler, webhook_valid

REPO = "spot64-chess/spot64"
ORG = "spot64-chess/.github"
HEAD, OLD, BASE = "a" * 40, "b" * 40, "c" * 40


def config(tmp_path: Path) -> Config:
    return Config(
        frozenset({REPO, ORG}),
        frozenset({"mathews-tom"}),
        frozenset({"mathews-tom"}),
        ("anthropic/claude-opus-5-5", "openai-codex/gpt-6.2-sol"),
        tmp_path,
        tmp_path,
        "omp",
        0,
        0,
        2,
        10,
        1,
        1,
        2,
        "spot64bot[bot]",
        "https://fake.invalid",
        str(tmp_path / "origin"),
        False,
        "test",
    )


def raw(head: str = HEAD, *, fork: bool = False, association: str = "OWNER") -> dict[str, object]:
    return {
        "number": 1,
        "head": {
            "sha": head,
            "ref": "feat/1-test",
            "repo": {"full_name": "fork/spot64" if fork else REPO},
        },
        "base": {"ref": "main", "sha": BASE},
        "user": {"login": "Mathews-Tom"},
        "author_association": association,
        "draft": False,
        "state": "open",
        "body": "",
        "node_id": "PR1",
        "auto_merge": None,
        "changed_files": 1,
    }


def event(head: str, action: str = "opened", **extra: object) -> dict[str, object]:
    return {"action": action, "repository": {"full_name": REPO}, "pull_request": raw(head), **extra}


def test_webhook_signature_dedupe_and_supersession(tmp_path: Path) -> None:
    payload = json.dumps(event(OLD)).encode()
    sig = "sha256=" + hmac.new(b"key", payload, hashlib.sha256).hexdigest()
    assert webhook_valid("key", payload, sig)
    assert not webhook_valid("key", payload, sig + "0")
    assert not webhook_valid("key", payload, "")
    q = Queue(tmp_path / "q")
    allow = frozenset({REPO})
    assert q.ingest("old", "pull_request", event(OLD), allow)
    assert not q.ingest("old", "pull_request", event(OLD), allow)
    first = q.claim()
    assert first and first.head == OLD
    assert q.ingest("new", "pull_request", event(HEAD, "synchronize", before=OLD), allow)
    assert q.cancelled(first)
    new = q.claim()
    assert new and new.head == HEAD
    assert q.ingest(
        "other", "pull_request", {**event(HEAD), "repository": {"full_name": "elsewhere/x"}}, allow
    )
    assert q.claim() is None


def test_routes() -> None:
    assert route("pull_request", event(HEAD)) == [(1, HEAD, "review")]
    assert route("pull_request", event(HEAD, "edited")) == []
    draft = raw()
    draft["draft"] = True
    assert route("pull_request", {"action": "opened", "pull_request": draft}) == []
    assert route("pull_request", {"action": "converted_to_draft", "pull_request": draft}) == [
        (1, HEAD, "cancel")
    ]
    assert route("pull_request_review", {"action": "submitted", "pull_request": raw()}) == [
        (1, HEAD, "policy")
    ]
    for name in ("check_run", "check_suite", "workflow_run"):
        value: dict[str, object] = {"action": "completed", name: {"pull_requests": [raw()]}}
        assert route(name, value) == [(1, HEAD, "policy")]
        assert route(name, {**value, "action": "requested"}) == []


def verdict(state: str = "pass") -> str:
    value: dict[str, object] = {
        "verdict": state,
        "blocking": ["a defect"] if state == "blocking" else [],
        "should_fix": [],
        "issues_unmet": [],
        "suggestions": [],
        "checked_fine": [],
        "checks_run": ["git diff: inspected"],
        "limitations": [],
        "receipt": None,
    }
    text = "```json\n" + json.dumps(value) + "\n```"
    return "\n".join(
        json.dumps(e)
        for e in [
            {
                "type": "message_end",
                "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
            },
            {"type": "agent_end"},
        ]
    )


def test_verdict_final_message_only() -> None:
    assert parse_verdict(verdict())["verdict"] == "pass"
    assert parse_verdict(verdict("blocking"))["verdict"] == "blocking"
    for bad in (
        "garbage",
        verdict().replace('"agent_end"', '"agent_start"'),
        verdict().replace("assistant", "toolResult"),
        verdict().replace("pass", "accept"),
        verdict("blocking").replace("a defect", ""),
    ):
        with pytest.raises(ReviewError):
            parse_verdict(bad)


def test_merge_policy_all_independent_guards() -> None:
    pr = Pull.from_api(REPO, raw())
    args: dict[str, Any] = dict(
        expected=HEAD,
        trusted=frozenset({"mathews-tom"}),
        gate=True,
        review=True,
        owned=False,
        owners=(),
        changes_requested=False,
    )
    assert decide(pr, **args).enable
    changes: tuple[dict[str, Any], ...] = (
        {"expected": OLD},
        {"trusted": frozenset()},
        {"gate": False},
        {"review": False},
        {"owned": True},
        {"changes_requested": True},
        {"should_fix_pending": True},
    )
    for change in changes:
        assert not decide(pr, **(args | change)).enable
    for variant in (
        replace(pr, draft=True),
        replace(pr, open=False),
        replace(pr, head_repo="fork/repo"),
        replace(pr, association="CONTRIBUTOR"),
        replace(pr, base="release/1.0"),
        replace(pr, base="stacked"),
        replace(pr, branch="main"),
        replace(pr, branch="release/1.0"),
    ):
        assert not decide(variant, **args).enable


def test_codeowners_anchored_and_globs() -> None:
    source = (
        "/scripts/ @Tom\n*.py @team\n/docs/**/special?.md @owner\n/scripts/private.py @specific"
    )
    assert codeowners(source, ["scripts/sub/a.md"]) == (True, ("@Tom",))
    assert codeowners(source, ["sub/scripts/a.md"]) == (False, ())
    assert codeowners(source, ["nested/test.py"]) == (True, ("@team",))
    assert codeowners(source, ["scripts/private.py"]) == (True, ("@specific",))
    assert codeowners(source, ["docs/special1.md", "docs/a/b/special2.md"]) == (True, ("@owner",))
    assert codeowners(source, ["docs/special12.md"]) == (False, ())
    assert codeowners("/foo @a\n/foo/bar @b", ["foo/bar"]) == (True, ("@b",))
    assert codeowners("/scripts/ @A\n", ["Scripts/a"]) == (False, ())
    assert codeowners("/scripts/ @A\n/scripts/free", "scripts/free".split()) == (True, ())


def test_proxy_authentication_and_audit(tmp_path: Path) -> None:
    audit = Audit(tmp_path / "audit")
    now = str(int(time.time()))
    nonce = "1" * 32
    body = b"example"
    signed = signature("fake", now, nonce, body)
    assert not audit.authenticate("fake", now, nonce, "bad", body)
    assert not audit.authenticate("fake", str(int(now) - 31), nonce, signed, body)
    assert audit.authenticate("fake", now, nonce, signed, body)
    assert not audit.authenticate("fake", now, nonce, signed, body)
    audit.record("comment", REPO, 1, HEAD, "success")
    assert set(audit.tail()[0]) == {"id", "ts", "operation", "repo", "number", "head", "outcome"}


class FakeGitHub(GitHub):
    def __init__(self, cfg: Config, pr: dict[str, object]) -> None:
        self.config = cfg
        self.pr = pr
        self.writes: list[tuple[str, object]] = []
        self.obs: dict[str, object] = {
            "gate": True,
            "review": True,
            "owned": False,
            "owners": [],
            "changes_requested": False,
            "should_fix_pending": False,
        }

    def pull(self, repo: str, number: int) -> dict[str, object]:
        return self.pr

    def observations(self, pr: Pull, data: dict[str, object]) -> dict[str, object]:
        return self.obs

    def contents(self, repo: str, path: str, ref: str) -> str | None:
        return None

    def token(self) -> str:
        return "synthetic-test-only"

    def comment(self, pr: Pull, body: str) -> str:
        self.writes.append(("comment", body))
        return "https://fake.invalid/comment"

    def request(self, method: str, path: str, data: object = None, *, token: str = "") -> object:
        self.writes.append((path, data))
        return {"data": {"mutation": {}}}


def rpc(op: str, **args: object) -> dict[str, object]:
    return {"op": op, "repo": REPO, "number": 1, "head": HEAD, "args": args}


def test_proxy_exact_status_and_merge_guards(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    gh = FakeGitHub(cfg, raw())
    audit = Audit(tmp_path / "audit")
    proxy = Proxy(cfg, gh, audit)
    secret = "sensitive-body-example"
    proxy.execute(rpc("comment", body=secret))
    proxy.execute(
        rpc("status", state="success", description="pass", url="https://fake.invalid/comment")
    )
    assert gh.writes[1][0].endswith("/statuses/" + HEAD)
    assert gh.writes[1][1] == {
        "context": "spot64/review",
        "state": "success",
        "description": "pass",
        "target_url": "https://fake.invalid/comment",
    }
    assert secret not in json.dumps(audit.tail())
    proxy.execute(rpc("enable"))
    mutation = gh.writes[-1][1]
    assert isinstance(mutation, dict)
    assert "expectedHeadOid" in mutation["query"] and "SQUASH" in mutation["query"]
    assert mutation["variables"] == {"id": "PR1", "head": HEAD}
    for key, value in [
        ("gate", False),
        ("review", False),
        ("owned", True),
        ("changes_requested", True),
        ("should_fix_pending", True),
    ]:
        before = len(gh.writes)
        gh.obs[key] = value
        with pytest.raises(PermissionError):
            proxy.execute(rpc("enable"))
        assert len(gh.writes) == before
        gh.obs[key] = not value
    for data in (
        rpc("arbitrary"),
        rpc("push", commit=OLD),
        {**rpc("status"), "head": OLD},
        {**rpc("comment", body="test"), "repo": "elsewhere/repo"},
    ):
        with pytest.raises(PermissionError):
            proxy.execute(data)


@pytest.mark.parametrize("fork,association", [(True, "OWNER"), (False, "CONTRIBUTOR")])
def test_outsider_comment_only_at_proxy(tmp_path: Path, fork: bool, association: str) -> None:
    cfg = config(tmp_path)
    gh = FakeGitHub(cfg, raw(fork=fork, association=association))
    proxy = Proxy(cfg, gh, Audit(tmp_path / "audit"))
    proxy.execute(rpc("comment", body="review"))
    for op in ("status", "enable", "disable", "owners", "push"):
        with pytest.raises(PermissionError):
            proxy.execute(rpc(op))
    assert gh.writes == [("comment", "review")]


def test_fix_cap_and_model_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    q = Queue(tmp_path / "queue")
    assert [q.fix_round(REPO, 1) for _ in range(5)] == [1, 2, 3, None, None]
    models = config(tmp_path).models
    assert model_order(models, "Authored by claude-opus-5-5") == (models[1], models[0])
    assert model_order(models, "Authored by Claude Opus 5.5") == (models[1], models[0])
    for key in (
        "SPOT64_BOT_KEY_PATH",
        "SPOT64_BOT_PROXY_SECRET",
        "SPOT64_BOT_WEBHOOK_SECRET",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "SSH_AUTH_SOCK",
        "PI_CODING_AGENT_DIR",
    ):
        monkeypatch.setenv(key, "secret")
        assert key not in scrubbed_env(tmp_path)


class FakeClient:
    def __init__(self, gh: FakeGitHub, cfg: Config, head: str) -> None:
        self.proxy = Proxy(cfg, gh, Audit(cfg.state / "audit"))
        self.head = head

    def call(
        self, operation: str, repo: str, number: int = 0, head: str = "", **args: object
    ) -> object:
        if operation == "procedure":
            return {"commit": BASE, "text": "Review carefully."}
        if operation == "commits":
            return [{"commit": {"message": "test"}}]
        return self.proxy.execute(
            {"op": operation, "repo": repo, "number": number, "head": head, "args": args}
        )


def local_fixture(tmp_path: Path) -> tuple[str, str]:
    work = tmp_path / "repo"
    work.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(work), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    (work / "sample").write_text("one\n")
    git("add", "sample")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD")
    git("checkout", "-b", "feat/1-test")
    (work / "sample").write_text("two\n")
    git("commit", "-am", "head")
    head = git("rev-parse", "HEAD")
    git("update-ref", "refs/pull/1/head", head)
    destination = tmp_path / "origin" / REPO
    destination.parent.mkdir(parents=True)
    git("clone", "--mirror", str(work), str(destination) + ".git")
    return base, head


def test_offline_worker_rate_limit_fallback_and_exact_head(tmp_path: Path) -> None:
    base, head = local_fixture(tmp_path)
    exe = tmp_path / "fake-omp"
    exe.write_text(
        '#!/usr/bin/env python3\nimport sys\nif "anthropic/claude-opus-5-5" in sys.argv:\n'
        ' print("429 quota exceeded",file=sys.stderr); sys.exit(1)\nprint('
        + repr(verdict())
        + ")\n"
    )
    exe.chmod(0o700)
    cfg = replace(config(tmp_path), omp=str(exe))
    item = raw(head)
    item["base"] = {"ref": "main", "sha": base}
    gh = FakeGitHub(cfg, item)
    client = FakeClient(gh, cfg, head)
    queue = Queue(tmp_path / "queue")
    queue.ingest("delivery", "pull_request", event(head), cfg.repositories)
    job = queue.claim()
    assert job
    worker = Worker(cfg, queue, client)  # type: ignore[arg-type]
    worker.run_job(job)
    assert not queue.status()["failures"]
    assert any("openai-codex/gpt-6.2-sol" in str(data) for op, data in gh.writes if op == "comment")
    assert any(op.endswith("/statuses/" + head) for op, _ in gh.writes)
    assert not (tmp_path / "worktrees" / f"spot64-1-{head}").exists()


def test_outside_worker_runs_without_tools_and_posts_only_comment(tmp_path: Path) -> None:
    base, head = local_fixture(tmp_path)
    exe = tmp_path / "fake-omp"
    exe.write_text(
        "#!/usr/bin/env python3\nimport sys\nassert '--tools' not in sys.argv\n"
        + "print("
        + repr(verdict())
        + ")\n"
    )
    exe.chmod(0o700)
    cfg = replace(config(tmp_path), omp=str(exe))
    item = raw(head, fork=True)
    item["base"] = {"ref": "main", "sha": base}
    gh = FakeGitHub(cfg, item)
    queue = Queue(tmp_path / "queue")
    queue.ingest("delivery", "pull_request", event(head), cfg.repositories)
    job = queue.claim()
    assert job
    Worker(cfg, queue, FakeClient(gh, cfg, head)).run_job(job)  # type: ignore[arg-type]
    assert not queue.status()["failures"]
    assert len(gh.writes) == 1 and gh.writes[0][0] == "comment"
    assert "Comment-only" in str(gh.writes[0][1])


def test_http_webhook_rejects_unsigned_and_deduplicates(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    queue = Queue(tmp_path / "queue")
    server = ThreadingHTTPServer(("127.0.0.1", 0), webhook_handler(queue, cfg, "fake-key"))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        payload = json.dumps(event(HEAD)).encode()
        valid = "sha256=" + hmac.new(b"fake-key", payload, hashlib.sha256).hexdigest()

        def send(sig: str | None) -> int:
            headers = {"X-GitHub-Delivery": "fake-delivery", "X-GitHub-Event": "pull_request"}
            if sig is not None:
                headers["X-Hub-Signature-256"] = sig
            request = Request(
                f"http://127.0.0.1:{server.server_port}/webhook/github",
                data=payload,
                headers=headers,
            )
            try:
                with urlopen(request, timeout=2) as response:
                    return int(response.status)
            except HTTPError as exc:
                return exc.code

        assert send(None) == 401
        assert send("sha256=bad") == 401
        assert send(valid) == 202
        assert send(valid) == 200
        first = queue.claim()
        assert first is not None and first.head == HEAD
        assert queue.claim() is None
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_enabled_fix_push_imports_only_signed_child_commit(tmp_path: Path) -> None:
    base, head = local_fixture(tmp_path)
    cfg = replace(config(tmp_path), fix_enabled=True)
    item = raw(head)
    item["base"] = {"ref": "main", "sha": base}
    gh = FakeGitHub(cfg, item)
    gh.obs.update(review=False, review_state="failure")
    proxy = Proxy(cfg, gh, Audit(tmp_path / "audit"))
    pr = Pull.from_api(REPO, item)
    trees = Worktrees(cfg)
    with trees.checkout(pr) as work:
        (work / "sample").write_text("fixed\n")
        commit = trees.fix_commit(work, pr)
        assert commit
        proxy.execute({**rpc("push", commit=commit), "head": head})
    origin = tmp_path / "origin" / (REPO + ".git")
    observed = subprocess.run(
        ["git", "-C", str(origin), "rev-parse", "refs/heads/feat/1-test"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert observed == commit
    assert (
        subprocess.run(
            ["git", "-C", str(origin), "rev-parse", f"{commit}^"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        == head
    )
    assert (
        "Signed-off-by: Spot64Bot"
        in subprocess.run(
            ["git", "-C", str(origin), "show", "-s", "--format=%B", commit],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    )
    assert not (tmp_path / "worktrees" / f"spot64-1-{head}").exists()
    proxy.audit.record("push", REPO, 1, head, "attempt")
    proxy.audit.record("push", REPO, 1, head, "attempt")
    with pytest.raises(PermissionError, match="proxy fix-round limit reached"):
        proxy.execute({**rpc("push", commit=commit), "head": head})


def test_github_observations_bind_gate_review_and_codeowners_to_head(tmp_path: Path) -> None:
    class Observations(GitHub):
        def __init__(self) -> None:
            self.config = config(tmp_path)
            self.check_head = HEAD
            self.creator = self.config.app_login
            self.description = "pass"
            self.filename = "src/module.py"

        def get(self, repo: str, suffix: str) -> object:
            if suffix.startswith("pulls/1/files"):
                return [{"filename": self.filename, "previous_filename": "docs/old.md"}]
            if suffix.startswith(f"commits/{HEAD}/check-runs"):
                return {
                    "check_runs": [
                        {"name": "Gate", "head_sha": self.check_head, "conclusion": "success"}
                    ]
                }
            if suffix.startswith(f"commits/{HEAD}/statuses"):
                return [
                    {
                        "context": "spot64/review",
                        "state": "success",
                        "creator": {"login": self.creator},
                        "description": self.description,
                    }
                ]
            if suffix.startswith("pulls/1/reviews"):
                return []
            raise AssertionError(suffix)

        def contents(self, repo: str, path: str, ref: str) -> str | None:
            assert ref == BASE
            return "/protected/ @Tom" if path == ".github/CODEOWNERS" else None

    gh = Observations()
    pr = Pull.from_api(REPO, raw())
    good = gh.observations(pr, raw())
    assert good["gate"] and good["review"] and not good["owned"]
    gh.check_head = OLD
    assert not gh.observations(pr, raw())["gate"]
    gh.check_head = HEAD
    gh.creator = "Mathews-Tom"
    assert not gh.observations(pr, raw())["review"]
    gh.creator = gh.config.app_login
    gh.description = "pass; should-fix (procedure abc1234)"
    assert gh.observations(pr, raw())["should_fix_pending"]
    gh.filename = "protected/test.py"
    owned = gh.observations(pr, raw())
    assert owned["owned"] and owned["owners"] == ["@Tom"]

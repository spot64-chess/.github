"""Configuration and secret loading (never put secrets in TOML)."""

from __future__ import annotations

import os
import re
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .policy import object_dict


@dataclass(frozen=True)
class Config:
    repositories: frozenset[str]
    trusted: frozenset[str]
    agents: frozenset[str]
    models: tuple[str, ...]
    state: Path
    agent_home: Path
    omp: str
    webhook_port: int
    proxy_port: int
    concurrency: int
    timeout: int
    max_cost: float
    app_id: int
    installation_id: int
    app_login: str
    api: str
    git_origin: str
    fix_enabled: bool
    profile: str
    proxy_state: Path | None = None

    @property
    def audit_path(self) -> Path:
        return (self.proxy_state or self.state) / "audit.sqlite3"

    @classmethod
    def load(cls, path: Path) -> Config:
        with path.open("rb") as file:
            data = tomllib.load(file)

        def strings(name: str) -> tuple[str, ...]:
            value = data[name]
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise ValueError(f"{name} must be a list of strings")
            return tuple(value)

        repos = frozenset(strings("repositories"))
        if not repos or any(not re.fullmatch(r"spot64-chess/[A-Za-z0-9_.-]+", r) for r in repos):
            raise ValueError("explicit spot64-chess repositories required")
        if "spot64-chess/.github" not in repos:
            raise ValueError("procedure repository must be allowlisted")
        models = strings("models")
        if not models:
            raise ValueError("at least one model required")
        concurrency = int(data.get("concurrency", 2))
        timeout = int(data.get("timeout_seconds", 900))
        cost = float(data.get("max_cost_usd", 3))
        if min(concurrency, timeout, cost) <= 0:
            raise ValueError("limits must be positive")
        return cls(
            repos,
            frozenset(s.casefold() for s in strings("trusted_authors")),
            frozenset(s.casefold() for s in strings("agent_authors")),
            models,
            Path(data["state"]).expanduser().resolve(),
            Path(data["agent_home"]).expanduser().resolve(),
            str(data.get("omp", "omp")),
            int(data.get("webhook_port", 8765)),
            int(data.get("proxy_port", 8766)),
            concurrency,
            timeout,
            cost,
            int(data["app_id"]),
            int(data["installation_id"]),
            str(data["app_login"]),
            str(data.get("api", "https://api.github.com")),
            str(data.get("git_origin", "https://github.com")),
            bool(object_dict(data.get("fix_rounds", {})).get("enabled", False)),
            str(data.get("omp_profile", "spot64bot")),
            Path(data["proxy_state"]).expanduser().resolve() if "proxy_state" in data else None,
        )


def secret(name: str) -> str:
    value = os.environ.get(name)
    if value:
        return value
    result = subprocess.run(
        ["security", "find-generic-password", "-s", name, "-w"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if result.returncode or not result.stdout.strip():
        raise RuntimeError(f"missing secret {name}")
    return result.stdout.strip()


def scrubbed_env(home: Path) -> dict[str, str]:
    # Allow rather than deny: no GitHub auth, proxy/webhook HMAC, key paths,
    # SSH agent, config injection or inherited agent paths cross this boundary.
    safe = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR")
    env = {key: os.environ[key] for key in safe if key in os.environ}
    env.update(
        HOME=str(home),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_TERMINAL_PROMPT="0",
    )
    return env

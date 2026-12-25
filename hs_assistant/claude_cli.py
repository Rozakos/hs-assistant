"""Ask Claude through the `claude` command (Claude Code) instead of the API.

Runs non-interactive print mode with the user's own existing Claude Code login.
It draws on their normal Claude usage limits, so the app only calls it when the
player asks, unless use_claude is "auto". No credential file is read here.

Flags: https://code.claude.com/docs/en/cli-reference
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

# Removed from the child's environment so it uses the Claude Code login, never
# an API key that would be billed separately.
_API_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


class ClaudeCLIError(Exception):
    """The message is short and fit for the overlay."""


@dataclass
class Reply:
    text: str
    plan: dict | None
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0


def find_claude() -> str | None:
    found = shutil.which("claude")
    if found:
        return found
    home = os.environ.get("USERPROFILE")
    if home:
        local = Path(home) / ".local" / "bin" / "claude.exe"
        if local.is_file():
            return str(local)
    return None


def build_args(exe: str, model: str, effort: str, system_file: Path | str) -> list[str]:
    """The whole command line. The prompt itself goes on stdin."""
    return [
        exe,
        "--print",
        "--output-format", "json",
        "--model", model,
        "--effort", effort,
        "--max-turns", "1",
        "--tools", "",                       # no built-in tools
        "--disallowedTools", "mcp__*",       # and no MCP tools
        "--strict-mcp-config",               # no --mcp-config, so no servers
        "--setting-sources", "user",         # not project or local settings
        "--safe-mode",                       # no hooks, skills, CLAUDE.md, plugins
        "--disable-slash-commands",
        "--no-session-persistence",
        "--no-chrome",
        "--system-prompt-file", str(system_file),
    ]


def run(
    prompt: str,
    system: str,
    *,
    model: str,
    effort: str,
    timeout: float = 90.0,
    cancel: threading.Event | None = None,
    exe: str | None = None,
) -> Reply:
    exe = exe or find_claude()
    if not exe:
        raise ClaudeCLIError("The `claude` command was not found. Install Claude Code.")

    with tempfile.TemporaryDirectory(prefix="hs-claude-", ignore_cleanup_errors=True) as root:
        workdir = Path(root) / "empty"
        workdir.mkdir()
        system_file = Path(root) / "system.txt"
        system_file.write_text(system, encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k.upper() not in _API_ENV}
        try:
            process = subprocess.Popen(
                build_args(exe, model, effort, system_file),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=workdir,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            raise ClaudeCLIError(f"Could not start Claude Code: {exc}") from exc
        stdout, stderr = _communicate(process, prompt.encode("utf-8"), timeout, cancel)

    return parse_output(
        stdout.decode("utf-8", "replace"),
        stderr.decode("utf-8", "replace"),
        process.returncode,
    )


def _communicate(process, data: bytes, timeout: float, cancel: threading.Event | None):
    deadline = time.monotonic() + timeout
    while True:
        try:
            return process.communicate(input=data, timeout=0.2)
        except subprocess.TimeoutExpired:
            data = None  # already handed over; must not be passed twice
            cancelled = cancel is not None and cancel.is_set()
            if not cancelled and time.monotonic() < deadline:
                continue
            process.kill()
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            raise ClaudeCLIError(
                "Cancelled." if cancelled else f"Claude Code did not answer within {timeout:.0f}s."
            )


def _envelope(stdout: str) -> dict | None:
    """The result object, tolerating warnings printed around it."""
    candidates = [stdout.strip()] + [l.strip() for l in reversed(stdout.splitlines())]
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, list):  # verbose mode: a list of messages
            data = next(
                (m for m in reversed(data) if isinstance(m, dict) and m.get("type") == "result"),
                None,
            )
        if isinstance(data, dict) and ("result" in data or data.get("type") == "result"):
            return data
    return None


def extract_plan(text: str) -> dict | None:
    """The first JSON object that looks like a plan, fenced or not."""
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            value, _ = decoder.raw_decode(text, start)
        except ValueError:
            pass
        else:
            if isinstance(value, dict) and "steps" in value and "summary" in value:
                return value
        start = text.find("{", start + 1)
    return None


def _friendly(detail: str) -> str:
    low = detail.lower()
    if "unknown option" in low:
        return "Claude Code is too old. Run `claude update`."
    if "/login" in low or "not logged in" in low or "authentication" in low:
        return "Claude Code is not signed in. Run `claude` and use /login."
    if "limit" in low:
        return f"Claude usage limit: {detail[:160]}"
    return f"Claude Code failed: {detail[:200]}"


def parse_output(stdout: str, stderr: str = "", returncode: int = 0) -> Reply:
    data = _envelope(stdout)
    if data is None:
        detail = (stderr.strip() or stdout.strip() or f"exit code {returncode}")
        raise ClaudeCLIError(_friendly(detail))

    result = data.get("result") if isinstance(data.get("result"), str) else ""
    subtype = str(data.get("subtype") or "success")
    if data.get("is_error") or subtype != "success":
        raise ClaudeCLIError(_friendly(result or subtype))

    structured = data.get("structured_output")
    plan = structured if isinstance(structured, dict) else extract_plan(result)
    if plan is None and not result.strip():
        raise ClaudeCLIError("Claude Code returned an empty answer.")

    usage = data.get("usage") or {}
    return Reply(
        text=result.strip(),
        plan=plan,
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        cached_tokens=int(usage.get("cache_read_input_tokens") or 0),
    )

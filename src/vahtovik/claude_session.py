"""The one place that builds and runs `claude` commands."""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import jsonschema

from . import accounts, channel_guard
from .config import Config, ConfigError, StageSettings
from .util import tail

log = logging.getLogger(__name__)

SESSION_MISSING = "No conversation found"
USAGE_REQUEST = {"type": "control_request", "request_id": "vahtovik-usage",  # what /usage shows, see plan_usage()
                 "request": {"subtype": "get_usage", "skip_behaviors": True}}
MODELS_REQUEST = {"type": "control_request", "request_id": "vahtovik-models",  # what each model setting stands for
                  "request": {"subtype": "initialize"}}
USAGE_TIMEOUT = 60
CONTEXT_USAGE = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")  # a step's context


class UsageError(Exception):
    pass


@dataclass
class SessionSpec:
    stage: str
    workdir: Path
    prompt: str
    settings: StageSettings
    schema: dict | None = None
    system_prompt: str | None = None
    mode: str = "throwaway"  # throwaway | new | resume
    session_id: str | None = None
    name: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    scope: str = "session"  # <role>/<worker> or <poller>/<source>, for the journal
    guard: str | None = None  # a limited input channel: its session runs with the guard (channel_guard.py)
    add_dirs: list[Path] = field(default_factory=list)  # for --add-dir: a folder whose .claude/skills Claude Code loads
    account: str | None = None  # the Claude account it runs on (accounts.pick); None with auth: api-key
    worker: str | None = None  # the id of the worker whose session this is
    # A text-only session: no tools, MCP servers or skills, and system_prompt replaces Claude Code's own, so the
    # input is little more than the prompt (the web page's short summaries).
    plain: bool = False

    @property
    def label(self) -> str:
        return f"{self.stage}-{self.scope.replace('/', '-')}"


@dataclass
class SessionResult:
    ok: bool
    output: dict | None = None
    error: str | None = None
    cost_usd: float = 0.0
    duration_s: float = 0.0
    session_id: str | None = None
    raw_path: Path | None = None
    session_missing: bool = False
    schema_error: bool = False
    api_error_status: int | None = None  # the HTTP status of the request that failed the session, if one did
    text: str | None = None  # the answer as text: what a session without a schema gives
    timed_out: bool = False  # vahtovik stopped it at its stage's time limit


class Claude:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def profile(self, account: str | None = None) -> Path:
        """The Claude Code profile folder (CLAUDE_CONFIG_DIR) of an account: its login and its settings. None: the
        profile whose `projects` folder holds the conversations of all accounts."""
        return accounts.folder(self.cfg, account) if account else accounts.base_profile(self.cfg)

    def trusts(self, folder: Path, account: str | None = None) -> bool | None:
        """Whether Claude Code, with the account's profile, trusts the folder or a folder above it, so interactive
        sessions there skip the "trust this folder" screen. None if Claude Code's config file cannot be read."""
        own = account or self.cfg.claude.config_dir or os.environ.get("CLAUDE_CONFIG_DIR")
        try:  # without CLAUDE_CONFIG_DIR, Claude Code keeps the file next to ~/.claude, not in it
            projects = json.loads((self.profile(account) / ".claude.json" if own
                                   else Path.home() / ".claude.json").read_text())
        except (OSError, ValueError):
            return None
        projects = projects.get("projects") or {}
        folder = folder.resolve()
        return any((projects.get(str(p)) or {}).get("hasTrustDialogAccepted") for p in (folder, *folder.parents))

    def session_file(self, session_id: str | None) -> Path | None:
        """The file where Claude Code keeps the session's conversation: in the folder that all accounts share."""
        if not session_id:
            return None
        return next(iter(accounts.conversations(self.cfg).glob(f"*/{session_id}.jsonl")), None)

    def session_exists(self, session_id: str | None) -> bool:
        """Whether Claude Code has the session's conversation, so a session can resume it, with any account."""
        return self.session_file(session_id) is not None

    def context_tokens(self, session_id: str | None) -> int | None:
        """How many tokens the session's context held at its last step: the input of the last assistant entry
        in its conversation file, cached or not. Claude Code writes a step there before its tool runs, so a
        command that the session runs sees the step that ran it. None if the file has no such entry."""
        path = self.session_file(session_id)
        if path is None:
            return None
        tokens = None
        try:
            with open(path, errors="replace") as handle:
                for raw in handle:
                    if '"usage"' not in raw:
                        continue
                    try:
                        item = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if item.get("type") != "assistant" or item.get("isSidechain"):
                        continue
                    usage = (item.get("message") or {}).get("usage") or {}
                    total = sum(int(usage.get(k) or 0) for k in CONTEXT_USAGE)
                    tokens = total or tokens  # a synthetic entry has no usage
        except OSError:
            return None
        return tokens

    def settings_json(self, spec: SessionSpec) -> str:
        """Keep the user's personal and parent-folder CLAUDE.md files out of vahtovik sessions
        (the working folder's own CLAUDE.md still loads), skip the bypassPermissions warning screen,
        turn off prompt suggestions (see env()), give worker sessions the hooks that keep their status
        (worker_status.py), and limited input channels their guard (channel_guard.py)."""
        excludes = []
        for folder in dict.fromkeys([Path.home() / ".claude", self.profile(spec.account)]):  # the personal ones
            excludes += [str(folder / "CLAUDE.md"), str(folder / "rules" / "**")]
        for parent in spec.workdir.resolve().parents:
            excludes += [str(parent / name) for name in ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md")]
        settings = {"claudeMdExcludes": excludes, "skipDangerousModePermissionPrompt": True,
                    "promptSuggestionEnabled": False}
        if spec.stage == "worker":
            from .worker_status import hooks  # worker_status needs the workers module, which needs this one
            settings["hooks"] = hooks()
        if spec.guard:
            settings["hooks"] = channel_guard.hooks(spec.guard)
        return json.dumps(settings)

    def _common_args(self, spec: SessionSpec) -> list[str]:
        args = ["--model", spec.settings.model, "--settings", self.settings_json(spec)]
        if spec.guard:  # only the guard's tools, no MCP servers, and Claude Code denies what nothing allowed
            args += ["--permission-mode", "dontAsk", "--tools", ",".join(channel_guard.TOOLS), "--strict-mcp-config"]
        elif spec.plain:  # no tools at all, so nothing to permit
            args += ["--permission-mode", "dontAsk", "--tools", "", "--strict-mcp-config", "--disable-slash-commands"]
        else:
            args += ["--permission-mode", "bypassPermissions"]
        if spec.settings.effort:
            args += ["--effort", spec.settings.effort]
        if self.cfg.claude.auth == "api-key":
            # --bare skips CLAUDE.md discovery; --add-dir brings the working folder's CLAUDE.md back.
            args += ["--bare", "--add-dir", str(spec.workdir)]
        for folder in spec.add_dirs:  # Claude Code loads the skills in its .claude/skills/
            args += ["--add-dir", str(folder)]
        # --add-dir takes several values, so the options below must follow it: interactive_args puts the prompt
        # last, and right after an --add-dir value Claude Code would read the prompt as one more folder.
        if spec.mode == "resume":
            args += ["--resume", spec.session_id]
        else:
            if spec.system_prompt:
                args += ["--system-prompt" if spec.plain else "--append-system-prompt", spec.system_prompt]
            if spec.mode == "new":
                args += ["--session-id", spec.session_id]
                if spec.name:
                    args += ["--name", spec.name]
        return args

    def print_args(self, spec: SessionSpec) -> list[str]:
        """Arguments for print mode. The prompt goes on stdin."""
        args = [self.cfg.claude.binary, "-p", "--output-format", "json"]
        if spec.schema:
            args += ["--json-schema", json.dumps(spec.schema)]
        if spec.settings.max_budget_usd:
            args += ["--max-budget-usd", str(spec.settings.max_budget_usd)]
        if spec.mode == "throwaway":
            args.append("--no-session-persistence")
        return args + self._common_args(spec)

    def interactive_args(self, spec: SessionSpec) -> list[str]:
        """Arguments for the interactive mode of worker session windows. The prompt is the last argument."""
        args = [self.cfg.claude.binary, *self._common_args(spec)]
        return args + [spec.prompt] if spec.prompt else args

    def env(self, spec: SessionSpec) -> dict[str, str]:
        env = self._base_env(spec.env, spec.account)
        if spec.account:  # the session runs with the account's token, in the account's profile
            accounts.link_conversations(self.cfg, spec.account)  # so it can resume a session of any account
            env[accounts.TOKEN_VAR] = accounts.token(self.cfg, spec.account) or ""
            env["VAHTOVIK_ACCOUNT"] = spec.account
        env["VAHTOVIK_HOME"] = str(self.cfg.root)
        env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"  # context.md and the role's MEMORY.md are the memory
        # A suggestion shows as grey text in the input box, and the watchdog's screen shows it as typed text.
        env["CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION"] = "false"
        vahtovik = shutil.which("vahtovik")
        bin_dir = str(Path(vahtovik).parent if vahtovik else Path(sys.executable).parent)
        env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")
        if self.cfg.claude.auth != "subscription":
            env["CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD"] = "1"
        return env

    def _base_env(self, extra: dict[str, str] | None = None, account: str | None = None) -> dict[str, str]:
        """The environment of every `claude` that vahtovik runs: its profile, and no login but the profile's own.
        With it, Claude Code uses the login in the account's folder: for the usage numbers and `vahtovik check`.
        A session gets the account's token on top (env)."""
        env = {**os.environ, **(extra or {})}
        if account or self.cfg.claude.config_dir:
            env["CLAUDE_CONFIG_DIR"] = str(self.profile(account))
        if self.cfg.claude.auth == "subscription":
            # Claude Code would use these before the account's own login or token.
            for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", accounts.TOKEN_VAR):
                env.pop(name, None)
        return env

    def login_env(self, account: str) -> dict[str, str]:
        """The environment in which Claude Code uses the login in the account's folder, and makes it."""
        return self._base_env(account=account)

    def plan_usage(self, account: str) -> tuple[dict | None, dict[str, str] | None]:
        """Two things that Claude Code answers in one call, without an AI session, with the login in the account's
        folder, which it refreshes itself:

        - how full the limits of the account's Claude plan are: the `rate_limits` that Claude Code's /usage shows,
          or None when it has none, as after that login ended. A token alone gets no numbers;
        - what each model setting stands for on the account: setting -> real model, such as `opus` ->
          `claude-opus-5-5`; None when Claude Code did not say.

        Raises UsageError when it gives no answer about the usage."""
        args = [self.cfg.claude.binary, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
                "--verbose", "--no-session-persistence", "--strict-mcp-config"]
        requests = json.dumps(MODELS_REQUEST) + "\n" + json.dumps(USAGE_REQUEST) + "\n"
        try:
            proc = subprocess.run(args, input=requests, text=True, capture_output=True,
                                  cwd=self.cfg.root, env=self._base_env(account=account), timeout=USAGE_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise UsageError(f"{self.cfg.claude.binary} gave no answer in {USAGE_TIMEOUT} s") from None
        except OSError as exc:
            raise UsageError(f"cannot run {self.cfg.claude.binary}: {exc}") from None
        answers = {}
        for line in proc.stdout.splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and item.get("type") == "control_response":
                response = item.get("response") or {}
                answers[response.get("request_id")] = response
        usage = answers.get(USAGE_REQUEST["request_id"])
        if usage is None:
            raise UsageError(tail(proc.stderr or proc.stdout) or f"exit code {proc.returncode}")
        if usage.get("subtype") != "success":
            raise UsageError(tail(str(usage.get("error") or usage)))
        return self._rate_limits(usage.get("response") or {}), self._models(answers.get(MODELS_REQUEST["request_id"]))

    @staticmethod
    def _rate_limits(answer: dict) -> dict | None:
        if not answer.get("rate_limits_available"):
            return None
        if not isinstance(answer.get("rate_limits"), dict):
            raise UsageError("Claude Code could not get the usage from claude.ai")
        return answer["rate_limits"]

    @staticmethod
    def _models(response: dict | None) -> dict[str, str] | None:
        """Claude Code's table of model settings, from its answer to `initialize`."""
        rows = ((response or {}).get("response") or {}).get("models") if (response or {}).get("subtype") == "success" \
            else None
        if not isinstance(rows, list):
            return None
        return {str(row["value"]).lower(): str(row["resolvedModel"]).lower() for row in rows
                if isinstance(row, dict) and row.get("value") and row.get("resolvedModel")}

    def login(self, account: str) -> dict | None:
        """What `claude auth status` says about the login in the account's folder, such as loggedIn, email and
        loginExpiresAt; None when it gives no answer."""
        try:
            proc = subprocess.run([self.cfg.claude.binary, "auth", "status", "--json"], text=True,
                                  capture_output=True, cwd=self.cfg.root, env=self._base_env(account=account),
                                  timeout=USAGE_TIMEOUT)
            answer = json.loads(proc.stdout)
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return None
        return answer if isinstance(answer, dict) else None

    def run(self, spec: SessionSpec, raw_dir: Path) -> SessionResult:
        """Run a throwaway session in print mode; run it again once if the answer does not match the schema."""
        if self.cfg.claude.auth == "api-key" and not os.environ.get("ANTHROPIC_API_KEY"):
            return SessionResult(ok=False, error="claude.auth is api-key but ANTHROPIC_API_KEY is not set")
        result = self._invoke(spec, raw_dir, attempt=1)
        if result.ok or not result.schema_error:
            return result
        log.warning("%s: Retrying: the answer did not match the schema (%s)", spec.scope, result.error)
        second = self._invoke(spec, raw_dir, attempt=2)
        second.cost_usd += result.cost_usd
        second.duration_s += result.duration_s
        return second

    def _invoke(self, spec: SessionSpec, raw_dir: Path, attempt: int) -> SessionResult:
        raw_dir.mkdir(parents=True, exist_ok=True)
        raw_path = raw_dir / f"{spec.label}-{attempt}.json"
        started = time.monotonic()
        limit = spec.settings.timeout
        try:
            stdout, stderr, code = _print_session(self.print_args(spec), spec.prompt, spec.workdir, self.env(spec),
                                                  limit.total_seconds() if limit else None)
        except OSError as exc:
            return SessionResult(ok=False, error=f"cannot run {self.cfg.claude.binary}: {exc}")
        except ConfigError as exc:  # the account's folder
            return SessionResult(ok=False, error=str(exc))
        except subprocess.TimeoutExpired:
            message = f"vahtovik stopped the session: it ran longer than its time limit, {_limit_text(limit)}"
            raw_path.write_text(message + "\n")
            return SessionResult(ok=False, error=message, duration_s=time.monotonic() - started, raw_path=raw_path,
                                 session_id=spec.session_id, timed_out=True)
        duration = time.monotonic() - started
        raw_path.write_text(stdout or stderr)
        base = {"duration_s": duration, "raw_path": raw_path, "session_id": spec.session_id}
        try:
            data = json.loads(stdout)
        except json.JSONDecodeError:
            message = tail(stderr or stdout) or f"exit code {code}"
            return SessionResult(ok=False, error=message, session_missing=SESSION_MISSING in message, **base)
        base["session_id"] = data.get("session_id") or spec.session_id
        base["cost_usd"] = float(data.get("total_cost_usd") or 0)
        status = data.get("api_error_status")
        base["api_error_status"] = status if isinstance(status, int) and not isinstance(status, bool) else None
        if data.get("is_error"):
            message = tail(str(data.get("result") or data.get("subtype") or "error"))
            return SessionResult(ok=False, error=message, session_missing=SESSION_MISSING in message, **base)
        output = data.get("structured_output")
        if spec.schema:
            try:
                jsonschema.validate(output, spec.schema)
            except jsonschema.ValidationError as exc:
                return SessionResult(ok=False, error=exc.message, schema_error=True, output=output, **base)
        text = data.get("result")
        return SessionResult(ok=True, output=output, text=text if isinstance(text, str) else None, **base)


def _print_session(args: list[str], prompt: str, cwd: Path, env: dict[str, str],
                   timeout: float | None) -> tuple[str, str, int]:
    """Run a print-mode session: its stdout, stderr and exit code. It runs in a process group of its own, so that
    when it runs past `timeout`, or vahtovik itself is stopped, the session goes with all the commands it started.
    Raises subprocess.TimeoutExpired after it stopped such a session."""
    proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            cwd=cwd, env=env, start_new_session=True)
    try:
        stdout, stderr = proc.communicate(prompt, timeout=timeout)
    except BaseException:
        _stop_group(proc)
        raise
    return stdout, stderr, proc.returncode


def _stop_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:  # it ended meanwhile
        pass
    proc.wait()
    for stream in (proc.stdin, proc.stdout, proc.stderr):  # a command that left the group may still hold one
        if stream:
            stream.close()


def _limit_text(limit) -> str:
    seconds = int(limit.total_seconds())
    for unit, size in (("h", 3600), ("m", 60)):
        if seconds % size == 0:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"

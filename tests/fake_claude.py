"""Stand-in for the `claude` command in tests.

Logs each start to $FAKE_CLAUDE_LOG and pops one prepared response from $FAKE_CLAUDE_QUEUE per prompt.
It runs the hooks from --settings like Claude Code does (their answers go to $FAKE_CLAUDE_LOG.hooks),
and performs the response's actions in the working folder (their results go to $FAKE_CLAUDE_LOG.runs).

- With -p, the prompt comes on stdin, and the result is printed like `claude -p`.
- Without -p (interactive, in a tmux window), the prompt is the last argument. Then each line typed into the
  window is the next prompt (logged to $FAKE_CLAUDE_LOG.typed); end of input exits.

Response keys: "mode" ("print" or "interactive": only a session in that mode takes the response); "stop_failure"
(a request failed with this kind of error, such as "rate_limit": the StopFailure hook runs instead of Stop, and an
interactive session stays open); "api_error_status" (print: the HTTP status of the failed request); "actions"
(a "bash" action runs the PreToolUse hooks first, like the Bash tool); "on_block" (actions run when a Stop hook blocks the first time); "exit" (exit code,
right after the actions); "screen" (interactive: show this text and wait for a line of keys, as a startup
screen does, before the prompt); "hang" (interactive: stop responding after the prompt hook);
"background_tasks" and "session_crons" (what the Stop hook hears is still running, as Claude Code tells it);
"wake" ({"after": seconds, "actions": [...]}: then the background work ends, and like Claude Code the fake
wakes the agent with a task notification prompt that runs these actions).

With --input-format stream-json it answers control requests instead, as Claude Code does without an AI session.
`get_usage`: from the JSON file fake-usage.json in $CLAUDE_CONFIG_DIR, else from $FAKE_CLAUDE_USAGE ({"exit": code}
fails), or with "plan limits do not apply" when there is no such file. `initialize`: the table of model settings,
from fake-models.json in $CLAUDE_CONFIG_DIR ({setting: real model}), else MODELS. These starts are logged to
$FAKE_CLAUDE_LOG.usage, not to $FAKE_CLAUDE_LOG.

`claude auth status` prints fake-auth.json in $CLAUDE_CONFIG_DIR, or "not logged in". It is not logged.

What `vahtovik account add` runs is logged to $FAKE_CLAUDE_LOG.setup:
- `claude auth login` writes a login to fake-auth.json in $CLAUDE_CONFIG_DIR; with $FAKE_CLAUDE_LOGIN=fail it fails.
- `claude setup-token` draws Claude Code's token screen twice, with $FAKE_CLAUDE_TOKEN wrapped over several lines;
  with $FAKE_CLAUDE_TOKEN=none it shows no token.
- `claude` alone is the first start in a profile: it writes the trust of the working folder to .claude.json in
  $CLAUDE_CONFIG_DIR, unless $FAKE_CLAUDE_FIRST_RUN=no-trust.
"""

import fcntl
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

VALUE_OPTIONS = {"--model", "--permission-mode", "--settings", "--effort", "--resume", "--session-id", "--name",
                 "--append-system-prompt", "--add-dir", "--output-format", "--json-schema", "--max-budget-usd",
                 "--tools", "--input-format", "--system-prompt"}


def main() -> int:
    args = sys.argv[1:]
    options, positional = {}, []
    items = iter(args)
    for arg in items:
        if arg in VALUE_OPTIONS:
            options[arg] = next(items)
        elif not arg.startswith("-"):
            positional.append(arg)
    if options.get("--input-format") == "stream-json":
        return usage(sys.stdin.read())
    if positional[:2] == ["auth", "status"]:
        return auth_status()
    if positional[:2] == ["auth", "login"]:
        return auth_login()
    if positional[:1] == ["setup-token"]:
        return setup_token()
    if not args:
        return first_run()
    printing = "-p" in args
    prompt = sys.stdin.read() if printing else (positional[-1] if positional else "")

    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    env = {k: v for k, v in os.environ.items()
           if k.startswith(("VAHTOVIK_", "CLAUDE_")) or k.endswith("_TOKEN") or k == "ANTHROPIC_API_KEY"}
    _log("", {"args": args, "cwd": os.getcwd(), "prompt": prompt, "env": env})

    resume, new = options.get("--resume"), options.get("--session-id")
    if resume and not list((config_dir / "projects").glob(f"*/{resume}.jsonl")):
        print(f"No conversation found with session ID: {resume}", file=sys.stderr)
        return 1
    if new:
        folder = config_dir / "projects" / "fake"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{new}.jsonl").write_text("{}\n")
    session = Session(json.loads(options.get("--settings") or "{}"), resume or new or str(uuid.uuid4()), not printing)

    if printing:
        response = _pop("print")
        if response is None:
            print("fake claude: no prepared response", file=sys.stderr)
            return 1
        code = session.turn(prompt, response)
        if code is not None:
            return code
        print(json.dumps({
            "type": "result", "subtype": "success", "is_error": response.get("is_error", False),
            "session_id": session.id, "total_cost_usd": response.get("cost", 0.01),
            "result": response.get("result", ""), "structured_output": response.get("structured_output"),
            "api_error_status": response.get("api_error_status"),
        }))
        return 0

    print(f"fake claude, session {session.id[:8]}", flush=True)
    while True:
        if prompt:
            response = _pop("interactive")
            if response is None:
                print("fake claude: no prepared response", flush=True)
            else:
                if "screen" in response:
                    print(response["screen"], flush=True)
                    _log(".typed", {"keys": sys.stdin.readline()})
                code = session.turn(prompt, response)
                if code is not None:
                    return code
        print("> ", end="", flush=True)  # idle, waiting for the person
        line = sys.stdin.readline()
        if not line:
            return 0
        _log(".typed", {"line": line.rstrip("\n")})
        prompt = line.rstrip("\n")


class Session:
    def __init__(self, settings: dict, session_id: str, interactive: bool):
        self.settings, self.id, self.interactive = settings, session_id, interactive

    def turn(self, prompt: str, response: dict) -> int | None:
        """Handle one prompt. Returns an exit code if the response ends the program."""
        if prompt.strip():
            self.hook("UserPromptSubmit", {"prompt": prompt})
        if response.get("hang"):
            while True:
                time.sleep(1)
        perform(response.get("actions", []), self.hook)
        if "stop_failure" in response:  # a request failed: Claude Code ends the turn, and stays open
            self.hook("StopFailure", {"error": response["stop_failure"]})
            if self.interactive:
                print(response.get("result", "You've hit your session limit · resets 3:45pm"), flush=True)
            return None
        if "exit" in response:
            print(response.get("stderr", "fake failure"), file=sys.stderr, flush=True)
            return response["exit"]
        for attempt in range(10):
            answers = self.hook("Stop", {"stop_hook_active": attempt > 0,
                                         "background_tasks": response.get("background_tasks", []),
                                         "session_crons": response.get("session_crons", [])})
            if not any(a.get("decision") == "block" for a in answers):
                break
            if attempt == 0:
                perform(response.get("on_block", []), self.hook)
        if self.interactive:
            print(response.get("result", "done"), flush=True)
        if "wake" in response:
            time.sleep(response["wake"].get("after", 0))
            return self.turn("<task-notification>background work ended</task-notification>",
                             {"actions": response["wake"].get("actions", [])})
        return None

    def hook(self, event: str, payload: dict) -> list[dict]:
        """Run the hook commands for an event; return their JSON answers."""
        answers = []
        for entry in self.settings.get("hooks", {}).get(event, []):
            for item in entry["hooks"]:
                proc = subprocess.run(item["command"], shell=True, text=True, capture_output=True,
                                      input=json.dumps({**payload, "session_id": self.id, "hook_event_name": event}))
                answer = json.loads(proc.stdout) if proc.stdout.strip() else {}
                _log(".hooks", {"event": event, "code": proc.returncode, "answer": answer,
                                "stderr": proc.stderr[-500:]})
                answers.append(answer)
        return answers


MODELS = {"default": "claude-opus-5-5", "opus": "claude-opus-5-5", "fable": "claude-fable-5-2",
          "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5", "claude-fable-5-1": "claude-fable-5-1",
          "claude-opus-4-8": "claude-opus-4-8"}  # as Claude Code 2.1.334 answered on 2026-12-02


def usage(stdin: str) -> int:
    requests = [json.loads(line) for line in stdin.splitlines() if line.strip()]
    kinds = [r["request"]["subtype"] for r in requests]
    _log(".usage", {"request": requests[kinds.index("get_usage")], "requests": kinds,
                    "config_dir": os.environ.get("CLAUDE_CONFIG_DIR"), "api_key": "ANTHROPIC_API_KEY" in os.environ})
    folder = Path(os.environ.get("CLAUDE_CONFIG_DIR") or "/nonexistent")
    own = folder / "fake-usage.json"  # a profile's own
    path = own if own.is_file() else Path(os.environ.get("FAKE_CLAUDE_USAGE") or "/nonexistent")
    answer = json.loads(path.read_text()) if path.is_file() else {"rate_limits_available": False, "rate_limits": None}
    if "exit" in answer:
        print(answer.get("stderr", "fake usage failure"), file=sys.stderr)
        return answer["exit"]
    table = json.loads((folder / "fake-models.json").read_text()) if (folder / "fake-models.json").is_file() else MODELS
    for request in requests:
        response = answer if request["request"]["subtype"] == "get_usage" else {"models": [
            {"value": value, "resolvedModel": real, "displayName": value.title()} for value, real in table.items()]}
        print(json.dumps({"type": "control_response", "response": {
            "subtype": "success", "request_id": request["request_id"], "response": response}}))
    return 0


def auth_status() -> int:
    """`claude auth status`: from fake-auth.json in $CLAUDE_CONFIG_DIR, or not logged in."""
    path = Path(os.environ.get("CLAUDE_CONFIG_DIR") or "/nonexistent") / "fake-auth.json"
    answer = json.loads(path.read_text()) if path.is_file() else {"loggedIn": False, "authMethod": "none"}
    print(json.dumps(answer, indent=2))
    return 0


def _setup(what: str) -> Path:
    folder = Path(os.environ["CLAUDE_CONFIG_DIR"])
    _log(".setup", {"what": what, "config_dir": str(folder), "cwd": os.getcwd(),
                    "token": os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")})
    return folder


def auth_login() -> int:
    folder = _setup("login")
    if os.environ.get("FAKE_CLAUDE_LOGIN") == "fail":
        print("Login failed", file=sys.stderr)
        return 1
    (folder / "fake-auth.json").write_text(json.dumps({
        "loggedIn": True, "authMethod": "claude.ai", "email": f"{folder.name}@example.com", "planTier": "max",
        "loginExpiresAt": "2027-01-20T07:13:39.646Z"}))
    print("Login successful.")
    return 0


def setup_token() -> int:
    _setup("setup-token")
    token = os.environ.get("FAKE_CLAUDE_TOKEN") or "sk-ant-oat01-" + "Ab3_-" * 19
    for _ in range(2):  # Claude Code draws its screen again and again
        out = "\x1b[2J\x1b[H\x1b[?25l\x1b[32m✔ Long-lived authentication token created\x1b[39m\r\n\r\n"
        out += "Your OAuth token (valid for 1 year):\r\n"
        if token != "none":
            out += "".join(f"\x1b[33m{token[at:at + 40]}\x1b[39m\r\n" for at in range(0, len(token), 40))
        out += "\x1b[2mStore this token securely. You won't be able to see it again.\x1b[22m\r\n"
        out += "\x1b[2mUse this token by setting: export CLAUDE_CODE_OAUTH_TOKEN=<token>\x1b[22m\r\n"
        sys.stdout.write(out)
        sys.stdout.flush()
    return 0


def first_run() -> int:
    folder = _setup("first run")
    if os.environ.get("FAKE_CLAUDE_FIRST_RUN") != "no-trust":
        (folder / ".claude.json").write_text(json.dumps({"projects": {os.getcwd(): {"hasTrustDialogAccepted": True}}}))
    return 0


def perform(actions: list[dict], hook=lambda event, payload: []) -> None:
    for action in actions:
        if "append" in action:
            with open(action["append"], "a") as handle:
                handle.write(action["text"])
        elif "replace" in action:
            path = Path(action["replace"])
            path.write_text(path.read_text().replace(action["old"], action["new"], 1))
        elif "write" in action:
            path = Path(action["write"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(action["json"]) if "json" in action else action["text"])
        elif "run" in action:
            proc = subprocess.run(action["run"], input=action.get("stdin", ""), text=True, capture_output=True)
            _log(".runs", {"run": action["run"], "code": proc.returncode, "out": proc.stdout + proc.stderr})
        elif "bash" in action:  # like the Bash tool: the PreToolUse hooks first, then bash runs the command
            answers = hook("PreToolUse", {"tool_name": "Bash", "tool_input": {"command": action["bash"]},
                                          "cwd": os.getcwd()})
            denied = [a["hookSpecificOutput"]["permissionDecisionReason"] for a in answers
                      if (a.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"]
            if denied:
                _log(".runs", {"bash": action["bash"], "denied": denied[0]})
                continue
            proc = subprocess.run(["bash", "-c", action["bash"]], text=True, capture_output=True)
            _log(".runs", {"bash": action["bash"], "code": proc.returncode, "out": proc.stdout + proc.stderr})


def _pop(mode: str) -> dict | None:
    """The first prepared response for this mode. A lock keeps sessions running at once apart."""
    queue_path = Path(os.environ["FAKE_CLAUDE_QUEUE"])
    with open(f"{queue_path}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        queue = json.loads(queue_path.read_text()) if queue_path.exists() else []
        for index, response in enumerate(queue):
            if response.get("mode", mode) == mode:
                queue.pop(index)
                queue_path.write_text(json.dumps(queue))
                return response
    return None


def _log(suffix: str, record: dict) -> None:
    with open(os.environ["FAKE_CLAUDE_LOG"] + suffix, "a") as handle:
        handle.write(json.dumps(record) + "\n")


if __name__ == "__main__":
    sys.exit(main())

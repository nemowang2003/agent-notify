"""Codex, Claude, and Antigravity turn completion notifications.

Hook wiring lives in home-manager/profiles/agents/{codex,claude-code,antigravity}:

- Codex Stop -> `agent-notify notify codex`
- Claude Stop -> `agent-notify notify claude --agent claude --require-transcript`
- Antigravity Stop -> `agent-notify notify AGY --agent agy`

Stop handlers always exit 0 so notifications never block or continue a turn.

Each invocation targets a single ServerChan URL read from `--url-file`
(default: `$XDG_CONFIG_HOME/agent-notify/serverchan`), and optionally pushes
the same message via `agent-wecom-relay send` when `--wecom-relay-bot` and
`--wecom-userid-file` are provided.
"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import uuid

import httpx


def xdg_dir(variable, fallback, name):
    return os.path.join(os.environ.get(variable, os.path.expanduser(fallback)), name)


state_dir = xdg_dir("XDG_STATE_HOME", "~/.local/state", "agent-notify")
log_dir = xdg_dir("XDG_CACHE_HOME", "~/.cache", "agent-notify")
config_dir = xdg_dir("XDG_CONFIG_HOME", "~/.config", "agent-notify")
default_url_file = os.path.join(config_dir, "serverchan")
default_wecom_relay_socket = os.path.join(
    xdg_dir("XDG_STATE_HOME", "~/.local/state", "agent-wecom-relay"),
    "relay.sock",
)
serverchan_outbox = os.path.join(state_dir, "serverchan-outbox")
SERVERCHAN_RETRY_DELAYS = (2, 5)
WINDOWS_DRIVE_RE = re.compile(r"^([A-Za-z]):[\\/](.*)$")


def log(msg):
    try:
        os.makedirs(log_dir, exist_ok=True)
        with open(os.path.join(log_dir, "notify.log"), "a", encoding="utf-8") as handle:
            handle.write(f"[{time.strftime('%F %T %z')}] {msg}\n")
    except OSError:
        print(f"agent-notify: {msg}", file=sys.stderr)


def key_for(value):
    return hashlib.sha256(value.encode()).hexdigest()


def read_text_file(path):
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def normalize_path(path):
    """Convert Windows drive paths (e.g. C:\\foo) to WSL /mnt/c/foo paths."""
    if not isinstance(path, str):
        return ""
    match = WINDOWS_DRIVE_RE.match(path)
    if match:
        drive = match.group(1).lower()
        rest = match.group(2).replace("\\", "/")
        return f"/mnt/{drive}/{rest}"
    return path


def stdin_json():
    try:
        data = json.load(sys.stdin)
        return data if isinstance(data, dict) else {}
    except ValueError, TypeError:
        return {}


def transcript_tail(path):
    """Read recent complete JSONL entries, newest first."""
    try:
        with open(normalize_path(path), "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            start = max(0, size - 256 * 1024)
            handle.seek(start)
            tail = handle.read()
    except OSError:
        return
    lines = tail.split(b"\n")
    if start:
        # The first line may be a partial record.
        lines = lines[1:]
    for raw in reversed(lines):
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if isinstance(entry, dict):
            yield entry


def last_assistant_uuid(path):
    """Use Claude's final assistant entry to deduplicate Stop hook receipts."""
    for entry in transcript_tail(path):
        if entry.get("type") == "assistant" and not entry.get("isSidechain"):
            entry_uuid = entry.get("uuid")
            if isinstance(entry_uuid, str) and entry_uuid:
                return entry_uuid
    return ""


def agy_stop_reply(payload):
    """Return the completed AGY turn's identity and final reply."""
    conversation = payload.get("conversationId")
    path = payload.get("transcriptPath")
    if (
        payload.get("fullyIdle") is not True
        or payload.get("terminationReason") not in ("NO_TOOL_CALL", "model_stop")
        or payload.get("error")
        or not isinstance(conversation, str)
        or not conversation
        or not isinstance(path, str)
        or not path
    ):
        return None
    for entry in transcript_tail(path):
        if entry.get("type") == "USER_INPUT":
            break
        if entry.get("type") != "PLANNER_RESPONSE" or entry.get("source") != "MODEL":
            continue
        content = entry.get("content")
        created = entry.get("created_at")
        if (
            entry.get("status") == "DONE"
            and not entry.get("tool_calls")
            and isinstance(content, str)
            and content.strip()
            and isinstance(created, str)
            and created
        ):
            return f"agy:{conversation}", f"{created}:{entry.get('step_index')}", content
        break
    return None


def save_serverchan_item(path, item):
    os.makedirs(serverchan_outbox, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=serverchan_outbox, prefix=".pending-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(item, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def queue_serverchan(thread_id, turn_id, title, content, url_file):
    item_id = key_for(f"{thread_id}:{turn_id}") if turn_id else uuid.uuid4().hex
    path = os.path.join(serverchan_outbox, f"{item_id}.json")
    try:
        save_serverchan_item(
            path,
            {
                "thread": thread_id,
                "turn": turn_id,
                "title": title,
                "content": content,
                "url_file": url_file,
                "attempts": 0,
            },
        )
        log(f"serverchan queued thread={thread_id} turn={turn_id}")
    except OSError as error:
        log(f"serverchan queue failed: {type(error).__name__} thread={thread_id}")


def send_serverchan(title, content, url):
    log(f"serverchan title={title} content_bytes={len(content.encode())}")
    try:
        response = httpx.post(
            url,
            data={"title": title, "desp": content},
            timeout=httpx.Timeout(15, connect=10),
            trust_env=False,
        )
        response.raise_for_status()
        try:
            body = response.json()
        except ValueError:
            log("serverchan error: invalid JSON response")
            return 1
        if not isinstance(body, dict) or body.get("code") != 0:
            code = body.get("code") if isinstance(body, dict) else None
            safe_code = code if isinstance(code, int) and not isinstance(code, bool) else "invalid"
            log(f"serverchan error: api_code={safe_code}")
            return 1
        log(f"serverchan done http_code={response.status_code}")
        return 0
    except httpx.HTTPStatusError as error:
        log(f"serverchan error: http_code={error.response.status_code}")
        return 1
    except httpx.HTTPError as error:
        log(f"serverchan error: {type(error).__name__}")
        return 1


def send_wecom_relay(
    bot,
    userid_file,
    title,
    content,
    *,
    socket_path,
    binary,
    cwd=None,
    session_id=None,
):
    userid = read_text_file(userid_file)
    if not userid:
        log(f"wecom-relay skip: empty userid file {userid_file}")
        return 1
    header = []
    if title:
        header.append(f"**{title}**")
    if cwd:
        header.append(f"目录：`{cwd}`")
    if session_id:
        header.append(f"续接：`/switch {session_id}`")
    message = "\n".join(header) + "\n\n" + content if header else content
    try:
        result = subprocess.run(
            [
                binary,
                "send",
                "--socket",
                socket_path,
                "-b",
                bot,
                "-u",
                userid,
                "--stdin",
            ],
            input=message,
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
        if result.returncode == 0:
            log(f"wecom-relay delivered bot={bot}")
            return 0
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        reason = detail[0][:120] if detail else f"exit={result.returncode}"
        log(f"wecom-relay error bot={bot}: {reason}")
        return 1
    except (OSError, subprocess.TimeoutExpired) as error:
        log(f"wecom-relay error bot={bot}: {type(error).__name__}")
        return 1


def drain_serverchan():
    if not os.path.isdir(serverchan_outbox):
        return
    lock_path = os.path.join(state_dir, "serverchan-drain.lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        for name in sorted(os.listdir(serverchan_outbox)):
            if not name.endswith(".json"):
                continue
            path = os.path.join(serverchan_outbox, name)
            try:
                with open(path, encoding="utf-8") as handle:
                    item = json.load(handle)
            except (OSError, ValueError) as error:
                log(f"serverchan queue read failed: {name} {type(error).__name__}")
                continue
            if not isinstance(item, dict) or not all(
                isinstance(item.get(field), str) for field in ("title", "content")
            ):
                log(f"serverchan queue invalid: {name}")
                continue
            url_file = item.get("url_file") or default_url_file
            url = read_text_file(url_file)
            if not url:
                log(f"serverchan url missing: file={url_file}")
                continue
            delays = (0, *SERVERCHAN_RETRY_DELAYS)
            for idx, delay in enumerate(delays):
                if delay:
                    time.sleep(delay)
                if send_serverchan(item["title"], item["content"], url) == 0:
                    os.unlink(path)
                    log(f"serverchan delivered thread={item.get('thread')} turn={item.get('turn')}")
                    break
                item["attempts"] = item.get("attempts", 0) + 1
                save_serverchan_item(path, item)
                if idx + 1 < len(delays):
                    log(f"serverchan delivery failed thread={item.get('thread')} retrying")
            else:
                log(
                    f"serverchan delivery failed thread={item.get('thread')} retained for next hook"
                )
    finally:
        os.close(fd)


def dispatch_notifications(wecom_relay_job=None):
    """Deliver notifications outside the hook's timeout budget."""
    try:
        pid = os.fork()
    except OSError as error:
        log(f"notification dispatch failed: {type(error).__name__}")
        return
    if pid:
        log(f"notification dispatch pid={pid}")
        return

    try:
        os.setsid()
        with open(os.devnull, "rb") as stdin, open(os.devnull, "ab") as output:
            os.dup2(stdin.fileno(), sys.stdin.fileno())
            os.dup2(output.fileno(), sys.stdout.fileno())
            os.dup2(output.fileno(), sys.stderr.fileno())

        if wecom_relay_job is not None:
            send_wecom_relay(**wecom_relay_job)
        drain_serverchan()
    except Exception as error:
        log(f"notification delivery exception: {type(error).__name__}")
    finally:
        os._exit(0)


def cmd_notify(args):
    parser = argparse.ArgumentParser(prog="agent-notify notify", exit_on_error=False)
    parser.add_argument(
        "label", nargs="?", default="Codex", help="Notification label before @hostname"
    )
    parser.add_argument(
        "--require-transcript",
        action="store_true",
        help="skip temporary sessions without a hook transcript path",
    )
    parser.add_argument("--agent", choices=["codex", "claude", "agy"], default="codex")
    parser.add_argument(
        "--url-file",
        default=default_url_file,
        help="file containing the ServerChan push URL (default: %(default)s)",
    )
    parser.add_argument(
        "--wecom-relay-bot",
        help="optional agent-wecom-relay bot name for proactive WeCom push",
    )
    parser.add_argument(
        "--wecom-userid-file",
        help="file containing the target WeCom userid for agent-wecom-relay send",
    )
    parser.add_argument(
        "--wecom-relay-socket",
        default=default_wecom_relay_socket,
        help="agent-wecom-relay Unix socket path (default: %(default)s)",
    )
    parser.add_argument(
        "--wecom-relay-bin",
        default=os.environ.get("AGENT_NOTIFY_WECOM_RELAY", "agent-wecom-relay"),
        help="agent-wecom-relay executable path",
    )
    parser.add_argument(
        "--switch-hint",
        action="store_true",
        help="include /switch <session-id> hint in WeCom notification",
    )
    options, unknown = parser.parse_known_args(args[1:])
    if unknown:
        raise ValueError(f"unrecognized notify arguments: {' '.join(unknown)}")
    payload = stdin_json()

    if payload.get("stop_hook_active"):
        log("notify skip: stop_hook_active=true (repeat run)")
        return 0

    if options.require_transcript and not (
        payload.get("transcript_path") or payload.get("transcriptPath")
    ):
        log(f"notify skip: no transcript thread={payload.get('session_id') or ''}")
        return 0

    session_id = payload.get("session_id") or ""
    thread_id = session_id
    turn_id = payload.get("turn_id") or ""
    if options.agent == "claude":
        thread_id = f"claude:{session_id}"
        if not turn_id and (path := payload.get("transcript_path")):
            turn_id = last_assistant_uuid(path)
    content = payload.get("last_assistant_message") or "Task complete"
    raw_session_id = session_id
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ""
    if options.agent == "agy":
        reply = agy_stop_reply(payload)
        if reply is None:
            return 0
        thread_id, turn_id, content = reply
        raw_session_id = payload.get("conversationId") or ""
        if not cwd:
            workspaces = payload.get("workspacePaths")
            if isinstance(workspaces, list) and workspaces and isinstance(workspaces[0], str):
                cwd = workspaces[0]

    host = socket.gethostname().split(".")[0]
    full_title = f"{options.label}@{host}" if host else options.label
    log(f"notify stop thread={thread_id} turn={turn_id} content_bytes={len(content.encode())}")

    url_file = os.path.expanduser(options.url_file)
    if read_text_file(url_file):
        queue_serverchan(thread_id, turn_id, full_title, content, url_file)
    else:
        log(f"notify serverchan skip: url missing in {url_file}")

    wecom_relay_job = None
    skip_wecom = bool(
        os.environ.get("AGENT_RELAY_BOT") or os.environ.get("AGENT_NOTIFY_SKIP_WECOM")
    )
    if options.wecom_relay_bot and options.wecom_userid_file and not skip_wecom:
        wecom_relay_job = {
            "bot": options.wecom_relay_bot,
            "userid_file": os.path.expanduser(options.wecom_userid_file),
            "title": full_title,
            "content": content,
            "socket_path": os.path.expanduser(options.wecom_relay_socket),
            "binary": options.wecom_relay_bin,
            "cwd": cwd or None,
            "session_id": raw_session_id if (options.switch_hint and raw_session_id) else None,
        }
    elif skip_wecom and options.wecom_relay_bot:
        reason = os.environ.get("AGENT_RELAY_BOT") or "AGENT_NOTIFY_SKIP_WECOM"
        log(f"notify wecom-relay skip: {reason}")

    dispatch_notifications(wecom_relay_job=wecom_relay_job)
    return 0


def main(argv=None):
    if argv is None:
        argv = sys.argv
    command = argv[1] if len(argv) > 1 else ""
    try:
        if command == "notify":
            return cmd_notify(argv[1:])
        if command == "drain":
            drain_serverchan()
            return 0
        log(f"unknown subcommand: {command}")
        return 0
    except Exception as error:
        log(f"{command or 'unknown'} exception: {type(error).__name__}")
        return 0

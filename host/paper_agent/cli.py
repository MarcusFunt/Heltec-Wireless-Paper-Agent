"""Command line interface used by a person or local coding agent."""

import argparse
import getpass
import json
import os
import sys
from typing import Any

from .config import api_token, board_url, save_settings, validate_url
from .device import Device, DeviceError
from .locking import display_lock
from .paths import config_path, database_path
from .render import render_blank, render_notification, render_todos
from .store import Store

PRIORITIES = {"low": 0, "normal": 1, "high": 2}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="paperctl", description="Post local agent notes and to-dos to a supported e-paper display.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="Save the board URL and API token, then check it")
    init.add_argument("--url", required=True, help="Board LAN URL, e.g. http://192.168.1.50")

    commands.add_parser("status", help="Show board and local queue status")
    commands.add_parser("sync", help="Render current local state and send it to the board")

    notify = commands.add_parser("notify", help="Display a short agent notification")
    notify.add_argument("--title", required=True)
    notify.add_argument("--body", default="")
    notify.add_argument("--priority", choices=tuple(PRIORITIES), default="normal")
    lifetime = notify.add_mutually_exclusive_group()
    lifetime.add_argument("--ttl", type=int, help="Expire from the local queue after this many seconds")
    lifetime.add_argument("--sticky", action="store_true", help="Keep the note until dismissed")
    notify.add_argument("--dedupe-key", help="Update an existing note with this key instead of adding another")

    dismiss = commands.add_parser("dismiss", help="Dismiss the top notification or a notification ID/prefix")
    dismiss.add_argument("id", nargs="?", default="latest")

    todo = commands.add_parser("todo", help="Manage the display's local to-do list")
    todo_commands = todo.add_subparsers(dest="todo_command", required=True)
    add = todo_commands.add_parser("add", help="Add a task and update the display")
    add.add_argument("text", nargs="+")
    listing = todo_commands.add_parser("list", help="List tasks")
    listing.add_argument("--all", action="store_true", help="Include completed tasks")
    done = todo_commands.add_parser("done", help="Mark a task complete and update the display")
    done.add_argument("id", type=int)
    remove = todo_commands.add_parser("remove", help="Delete a task and update the display")
    remove.add_argument("id", type=int)

    commands.add_parser("clear", help="Show a blank screen without deleting saved tasks or notes")
    commands.add_parser("paths", help="Show where local config and task data are stored")
    return parser


def _current_frame(store: Store, status: dict) -> bytes:
    width, height = int(status["width"]), int(status["height"])
    notes = store.active_notifications()
    if notes:
        return render_notification(notes[0], len(notes), width, height)
    return render_todos(store.todos(), width, height)


def _sync(store: Store, frame: bytes | None = None) -> dict[str, Any]:
    url = board_url()
    device = Device(url, api_token())
    status = device.status()
    if frame is None:
        frame = _current_frame(store, status)
    result = device.show(frame)
    return {"display": result, "board_status": status}


def _emit(data: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    elif isinstance(data, str):
        print(data)
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _format_tasks(items: list[dict[str, Any]]) -> str:
    if not items:
        return "No tasks."
    return "\n".join(
        f"{'[x]' if item['done_at'] else '[ ]'} {item['id']}: {item['text']}" for item in items
    )


def run(args: argparse.Namespace) -> tuple[Any, int]:
    if args.command == "paths":
        return {"config": str(config_path()), "database": str(database_path())}, 0
    if args.command == "init":
        token = os.environ.get("PAPER_AGENT_TOKEN")
        if not token:
            token = getpass.getpass("Board API token (from the board's USB serial output): ")
            confirmation = getpass.getpass("Confirm API token: ")
            if token != confirmation:
                raise ValueError("The API tokens do not match")
        path = save_settings(args.url, token)
        try:
            status = Device(validate_url(args.url), token).status()
            return {"configured": True, "config": str(path), "board": status}, 0
        except DeviceError as exc:
            return {"configured": True, "config": str(path), "warning": str(exc)}, 2
    if args.command == "status":
        store = Store()
        try:
            local = {
                "pending_todos": len(store.todos()),
                "active_notifications": store.notification_counts(),
                "config": str(config_path()),
                "database": str(database_path()),
            }
            try:
                local["board"] = Device(board_url(), api_token()).status()
                return local, 0
            except (DeviceError, RuntimeError) as exc:
                local["board"] = None
                local["board_error"] = str(exc)
                return local, 2
        finally:
            store.close()
    if args.command == "todo" and args.todo_command == "list":
        store = Store()
        try:
            tasks = store.todos(include_done=args.all)
            return tasks if args.json else _format_tasks(tasks), 0
        finally:
            store.close()

    # Keep one process responsible for each state change and display update.
    # This prevents an older frame from being sent after a newer CLI call.
    with display_lock():
        store = Store()
        result: dict[str, Any] = {}
        frame: bytes | None = None
        try:
            if args.command == "notify":
                ttl = None if args.sticky else args.ttl
                if ttl is not None and ttl < 1:
                    raise ValueError("--ttl must be at least one second")
                priority = PRIORITIES[args.priority]
                note = store.add_notification(args.title, args.body, priority, ttl, args.dedupe_key)
                result["notification"] = {key: note[key] for key in ("id", "title", "body", "priority", "expires_at")}
            elif args.command == "dismiss":
                dismissed = store.dismiss_notification(args.id)
                if not dismissed:
                    return {"dismissed": False, "message": "No matching active notification"}, 1
                result["dismissed"] = dismissed
            elif args.command == "todo":
                if args.todo_command == "add":
                    task_id = store.add_todo(" ".join(args.text))
                    result["todo_added"] = {"id": task_id, "text": " ".join(args.text)}
                elif args.todo_command == "done":
                    if not store.complete_todo(args.id):
                        return {"updated": False, "message": f"No open task with ID {args.id}"}, 1
                    result["todo_done"] = args.id
                elif args.todo_command == "remove":
                    if not store.remove_todo(args.id):
                        return {"removed": False, "message": f"No task with ID {args.id}"}, 1
                    result["todo_removed"] = args.id
            elif args.command == "sync":
                result["action"] = "sync"
            elif args.command == "clear":
                status = Device(board_url(), api_token()).status()
                frame = render_blank(int(status["width"]), int(status["height"]))
                result["action"] = "clear"
            else:
                return {"error": "Unsupported command"}, 1

            try:
                result.update(_sync(store, frame))
                return result, 0
            except (DeviceError, RuntimeError) as exc:
                result["saved_locally"] = True
                result["display_error"] = str(exc)
                result["retry"] = "Run paperctl sync when the board is reachable."
                return result, 2
        finally:
            store.close()


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        data, code = run(args)
    except (ValueError, RuntimeError, OSError) as exc:
        data, code = {"error": str(exc)}, 2
    _emit(data, args.json)
    return code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

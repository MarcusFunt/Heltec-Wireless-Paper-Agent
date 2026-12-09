"""Command-line interface for named e-paper display profiles."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from typing import Any

from . import config
from .device import Device, DeviceError, DeviceOfflineError
from .locking import display_lock
from .paths import config_path, database_path
from .render import render_blank, render_notification, render_todos
from .store import Store

PRIORITIES = {"low": 0, "normal": 1, "high": 2}


def _add_target_options(parser: argparse.ArgumentParser, *, dry_run: bool = False) -> None:
    parser.add_argument("--device-id", help="Target a named display profile")
    if dry_run:
        parser.add_argument("--dry-run", action="store_true", help="Render a preview without uploading or changing local state")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="paperctl", description="Post local agent notes and to-dos to a selected e-paper display.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="Add or update the default display profile")
    init.add_argument("--url", required=True, help="Board LAN URL, e.g. http://192.168.1.50")
    init.add_argument("--name", default="Current display", help="Name for the profile")

    devices = commands.add_parser("device", help="Manage named display profiles")
    device_commands = devices.add_subparsers(dest="device_command", required=True)
    device_commands.add_parser("list", help="List display profiles without credentials")
    use = device_commands.add_parser("use", help="Select a display and make it the default target")
    use.add_argument("device_id")
    device_status = device_commands.add_parser("status", help="Check a selected display and its native geometry")
    device_status.add_argument("device_id")
    add = device_commands.add_parser("add", help="Add a named display profile and test it")
    add.add_argument("--name", required=True)
    add.add_argument("--url", required=True)

    status = commands.add_parser("status", help="Show selected display and local queue status")
    _add_target_options(status)
    sync = commands.add_parser("sync", help="Render current local state and send it to a display")
    _add_target_options(sync, dry_run=True)

    notify = commands.add_parser("notify", help="Display a short agent notification")
    notify.add_argument("--title", required=True)
    notify.add_argument("--body", default="")
    notify.add_argument("--priority", choices=tuple(PRIORITIES), default="normal")
    lifetime = notify.add_mutually_exclusive_group()
    lifetime.add_argument("--ttl", type=int, help="Expire from the local queue after this many seconds")
    lifetime.add_argument("--sticky", action="store_true", help="Keep the note until dismissed")
    notify.add_argument("--dedupe-key", help="Update an existing note with this key instead of adding another")
    _add_target_options(notify, dry_run=True)

    dismiss = commands.add_parser("dismiss", help="Dismiss the top notification or a notification ID/prefix")
    dismiss.add_argument("id", nargs="?", default="latest")
    _add_target_options(dismiss)

    todo = commands.add_parser("todo", help="Manage the display's local to-do list")
    todo_commands = todo.add_subparsers(dest="todo_command", required=True)
    add_todo = todo_commands.add_parser("add", help="Add a task and update the display")
    add_todo.add_argument("text", nargs="+")
    _add_target_options(add_todo)
    listing = todo_commands.add_parser("list", help="List tasks")
    listing.add_argument("--all", action="store_true", help="Include completed tasks")
    done = todo_commands.add_parser("done", help="Mark a task complete and update the display")
    done.add_argument("id", type=int)
    _add_target_options(done)
    remove = todo_commands.add_parser("remove", help="Delete a task and update the display")
    remove.add_argument("id", type=int)
    _add_target_options(remove)

    clear = commands.add_parser("clear", help="Show a blank screen without deleting saved tasks or notes")
    _add_target_options(clear, dry_run=True)
    commands.add_parser("paths", help="Show where local config and task data are stored")
    return parser


def _current_frame(store: Store, status: dict) -> bytes:
    width, height = int(status["width"]), int(status["height"])
    notes = store.active_notifications()
    if notes:
        return render_notification(notes[0], len(notes), width, height)
    return render_todos(store.todos(), width, height)


def _public_target(profile: dict, status: dict | None = None) -> dict[str, Any]:
    data = status or {}
    return {
        "device_id": profile["id"],
        "name": profile["name"],
        "model": data.get("board_model") or data.get("model") or data.get("device") or profile.get("model"),
        "width": data.get("width") or profile.get("width"),
        "height": data.get("height") or profile.get("height"),
    }


def _device(profile: dict) -> Device:
    return Device(profile["url"], config.api_token(profile["id"]), profile["id"])


def _sync(store: Store, device_id: str | None = None, frame: bytes | None = None, dry_run: bool = False, status: dict[str, Any] | None = None) -> dict[str, Any]:
    profile = config.get_profile(device_id, default=True)
    device = _device(profile)
    status = status or device.status()
    config.update_profile_status(profile["id"], status, None if status.get("connected", True) else "Display is not connected to Wi-Fi")
    if not status.get("connected", True):
        raise DeviceOfflineError("Display is not connected to Wi-Fi")
    if frame is None:
        frame = _current_frame(store, status)
    target = _public_target(profile, status)
    if dry_run:
        return {"target": target, "board_status": status, "dry_run": True, "upload_skipped": True, "frame_bytes": len(frame)}
    display = device.show(frame)
    display.update(device_id=profile["id"], device_name=profile["name"], model=target["model"], width=target["width"], height=target["height"])
    return {"target": target, "display": display, "board_status": status}


def _status(profile_id: str | None) -> tuple[dict[str, Any], int]:
    try:
        profile = config.get_profile(profile_id, default=True)
    except RuntimeError as exc:
        return {"target": None, "status": None, "error": {"code": "not_configured", "message": str(exc)}}, 2
    target = _public_target(profile)
    try:
        status = _device(profile).status()
        config.update_profile_status(profile["id"], status, None if status.get("connected", True) else "Display is not connected to Wi-Fi")
        target = _public_target(profile, status)
        if not status.get("connected", True):
            raise DeviceOfflineError("Display is not connected to Wi-Fi")
        return {"target": target, "status": status}, 0
    except DeviceError as exc:
        config.update_profile_status(profile["id"], error=str(exc))
        return {"target": target, "status": None, "error": {"code": exc.code, "message": str(exc)}}, 2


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
    return "\n".join(f"{'[x]' if item['done_at'] else '[ ]'} {item['id']}: {item['text']}" for item in items)


def _preview_notification(args: argparse.Namespace, store: Store, device_id: str | None) -> tuple[dict[str, Any], int]:
    profile = config.get_profile(device_id, default=True)
    status = _device(profile).status()
    target = _public_target(profile, status)
    note = {"id": "preview", "title": args.title, "body": args.body, "priority": PRIORITIES[args.priority]}
    frame = render_notification(note, len(store.active_notifications()) + 1, int(status["width"]), int(status["height"]))
    return {"target": target, "dry_run": True, "upload_skipped": True, "frame_bytes": len(frame), "notification_preview": {"title": args.title, "body": args.body, "priority": args.priority}}, 0


def run(args: argparse.Namespace) -> tuple[Any, int]:
    if args.command == "paths":
        return {"config": str(config_path()), "database": str(database_path())}, 0
    if args.command == "device":
        if args.device_command == "list":
            return config.public_settings(), 0
        if args.device_command == "use":
            profile = config.select_profile(args.device_id)
            profile = config.set_default_profile(args.device_id)
            return {"selected": True, "target": _public_target(profile), "profile": profile}, 0
        if args.device_command == "status":
            return _status(args.device_id)
        if args.device_command == "add":
            token = os.environ.get("PAPER_AGENT_TOKEN") or getpass.getpass("Board API token from explicit USB enrollment (input is hidden): ")
            profile = config.add_profile(args.name, args.url, token)
            result, code = _status(profile["id"])
            result["added"] = True
            result["profile"] = profile
            return result, code
    if args.command == "init":
        token = os.environ.get("PAPER_AGENT_TOKEN")
        if not token:
            token = getpass.getpass("Board API token from explicit USB enrollment (input is hidden): ")
            confirmation = getpass.getpass("Confirm API token (input is hidden): ")
            if token != confirmation:
                raise ValueError("The API tokens do not match")
        config.save_settings(config.validate_url(args.url), token)
        profile = config.get_profile(default=True)
        try:
            status = _device(profile).status()
            config.update_profile_status(profile["id"], status)
            return {"configured": True, "target": _public_target(profile, status), "status": status}, 0
        except DeviceError as exc:
            config.update_profile_status(profile["id"], error=str(exc))
            return {"configured": True, "target": _public_target(profile), "error": {"code": exc.code, "message": str(exc)}}, 2
    if args.command == "status":
        store = Store()
        try:
            local = {
                "pending_todos": len(store.todos()),
                "active_notifications": store.notification_counts(),
                "config": str(config_path()),
                "database": str(database_path()),
            }
            result, code = _status(args.device_id)
            local["target"] = result["target"]
            local["board"] = result.get("status")
            if result.get("error"):
                local["board_error"] = result["error"]
            return local, code
        finally:
            store.close()
    if args.command == "todo" and args.todo_command == "list":
        store = Store()
        try:
            tasks = store.todos(include_done=args.all)
            return tasks if args.json else _format_tasks(tasks), 0
        finally:
            store.close()

    device_id = getattr(args, "device_id", None)
    if getattr(args, "dry_run", False):
        store = Store()
        try:
            if args.command == "notify":
                return _preview_notification(args, store, device_id)
            profile = config.get_profile(device_id, default=True)
            with display_lock(profile["id"]):
                status = _device(profile).status() if args.command == "clear" else None
                frame = render_blank(int(status["width"]), int(status["height"])) if status else None
                result = _sync(store, profile["id"], frame, dry_run=True, status=status)
                result["action"] = args.command
                return result, 0
        finally:
            store.close()

    profile = config.get_profile(device_id, default=True)
    with display_lock(profile["id"]):
        store = Store()
        result: dict[str, Any] = {"target": _public_target(profile)}
        frame: bytes | None = None
        status: dict[str, Any] | None = None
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
                    return {"target": _public_target(profile), "dismissed": False, "message": "No matching active notification"}, 1
                result["dismissed"] = dismissed
            elif args.command == "todo":
                if args.todo_command == "add":
                    text = " ".join(args.text)
                    task_id = store.add_todo(text)
                    result["todo_added"] = {"id": task_id, "text": text}
                elif args.todo_command == "done":
                    if not store.complete_todo(args.id):
                        return {"target": _public_target(profile), "updated": False, "message": f"No open task with ID {args.id}"}, 1
                    result["todo_done"] = args.id
                elif args.todo_command == "remove":
                    if not store.remove_todo(args.id):
                        return {"target": _public_target(profile), "removed": False, "message": f"No task with ID {args.id}"}, 1
                    result["todo_removed"] = args.id
            elif args.command == "sync":
                result["action"] = "sync"
            elif args.command == "clear":
                status = _device(profile).status()
                frame = render_blank(int(status["width"]), int(status["height"]))
                result["action"] = "clear"
            else:
                return {"target": _public_target(profile), "error": {"code": "unsupported_command", "message": "Unsupported command"}}, 1

            try:
                result.update(_sync(store, profile["id"], frame, status=status if args.command == "clear" else None))
                return result, 0
            except DeviceError as exc:
                result["saved_locally"] = True
                result["display_error"] = {"code": exc.code, "message": str(exc)}
                result["retry"] = f"Run paperctl sync --device-id {profile['id']} when the display is reachable."
                return result, 2
        finally:
            store.close()


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        data, code = run(args)
    except DeviceError as exc:
        try:
            profile = config.get_profile(getattr(args, "device_id", None), default=True)
            target = _public_target(profile)
        except RuntimeError:
            target = None
        data, code = {"target": target, "error": {"code": exc.code, "message": str(exc)}}, 2
    except (ValueError, RuntimeError, OSError) as exc:
        data, code = {"error": {"code": "invalid_request", "message": str(exc)}}, 2
    _emit(data, args.json)
    return code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

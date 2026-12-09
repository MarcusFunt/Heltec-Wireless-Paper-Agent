"""MCP server for per-display design editing, previews, and uploads."""

from __future__ import annotations

import json
from typing import Any

try:  # MCP SDK 1.x, used by the current Windows installation.
    from mcp.server.fastmcp import FastMCP, Image
except ImportError:  # MCP SDK 2.x renamed FastMCP and moved its helpers.
    from mcp.server import MCPServer as FastMCP
    from mcp.server.mcpserver import Image

from mcp.types import TextContent

from . import config
from .design import icon_names, mutate_design, read_design, render_design, resize_design, save_design
from .device import Device, DeviceError, DeviceOfflineError, DimensionMismatchError
from .locking import display_lock

mcp = FastMCP("E-Paper Display Studio")


def _design_device_id(device_id: str | None = None) -> str | None:
    return config.validate_profile_id(device_id) if device_id else config.default_profile_id()


def _target(profile: dict[str, Any], status: dict[str, Any] | None = None) -> dict[str, Any]:
    data = status or {}
    return {
        "device_id": profile["id"],
        "name": profile["name"],
        "model": data.get("board_model") or data.get("model") or data.get("device") or profile.get("model"),
        "width": data.get("width") or profile.get("width"),
        "height": data.get("height") or profile.get("height"),
    }


def _device(profile: dict[str, Any]) -> Device:
    return Device(profile["url"], config.api_token(profile["id"]), profile["id"])


def _preview(document: dict[str, Any] | None = None, device_id: str | None = None) -> Image:
    resolved = _design_device_id(device_id)
    if document is None:
        document = read_design(resolved)
    _, png = render_design(document)
    return Image(data=png, format="png")


def _edit(mutator, device_id: str | None = None) -> Image:
    resolved = _design_device_id(device_id)
    return _preview(mutate_design(mutator, device_id=resolved), resolved)


def _status_result(device_id: str | None = None) -> dict[str, Any]:
    profile = config.get_profile(device_id, default=True)
    try:
        status = _device(profile).status()
        config.update_profile_status(profile["id"], status, None if status.get("connected", True) else "Display is not connected to Wi-Fi")
        if not status.get("connected", True):
            return {"target": _target(profile, status), "connected": False, "error": {"code": "offline", "message": "Display is not connected to Wi-Fi"}}
        return {"target": _target(profile, status), "connected": True, "status": status}
    except DeviceError as exc:
        config.update_profile_status(profile["id"], error=str(exc))
        return {"target": _target(profile), "connected": False, "error": {"code": exc.code, "message": str(exc)}}


@mcp.resource("paper://display/spec")
def display_spec() -> str:
    """Display profiles, geometry, editing tools, and safe upload workflow."""
    try:
        result = _status_result()
        if result["connected"]:
            target = result["target"]
            dimensions = f"Selected display: {target['name']} · {target['width']}x{target['height']} monochrome 1-bit ({target.get('model') or 'e-paper'}). "
        else:
            dimensions = "The selected display's native geometry is available from paper_device_status. "
    except RuntimeError:
        dimensions = "No display profile is configured. Add one in Paper Studio or paperctl, then select it with paper_device_use. "
    return (
        dimensions
        + "Designs and revisions are stored separately per display. Design edits stay on this computer and each editing tool returns the rendered PNG preview. "
        "Use paper_device_list, paper_device_status, and paper_device_use to choose a target. Use paper_match_display_size to fit its layout; review the preview before paper_upload_design. "
        "Available Lucide bitmap icons: " + ", ".join(icon_names())
    )


@mcp.tool()
def paper_device_list() -> dict[str, Any]:
    """List named displays and their last known model, geometry, and connection result. Credentials are never returned."""
    return config.public_settings()


@mcp.tool()
def paper_device_use(device_id: str) -> dict[str, Any]:
    """Select a display profile as the default target for agent editing and uploads."""
    profile = config.select_profile(device_id)
    profile = config.set_default_profile(device_id)
    return {"selected": True, "target": _target(profile), "profile": profile}


@mcp.tool()
def paper_device_status(device_id: str) -> dict[str, Any]:
    """Check a chosen display and return its model, native dimensions, and a structured connection error if offline."""
    return _status_result(device_id)


@mcp.tool()
def paper_get_design_preview(device_id: str | None = None) -> Image:
    """Return the selected display's saved design as a PNG image."""
    return _preview(device_id=device_id)


@mcp.tool()
def paper_add_text(text: str, x: int = 8, y: int = 8, size: int = 2, color: str = "black", device_id: str | None = None) -> Image:
    """Add text to one display's saved design and return the new preview image."""
    def apply(document: dict[str, Any]) -> None:
        document["layers"].append({"type": "text", "text": text, "x": x, "y": y, "size": size, "color": color})
    return _edit(apply, device_id)


@mcp.tool()
def paper_add_icon(name: str, x: int = 8, y: int = 8, width: int = 24, height: int = 24, color: str = "black", device_id: str | None = None) -> Image:
    """Place a bundled bitmap icon in one display's design and return its preview."""
    def apply(document: dict[str, Any]) -> None:
        document["layers"].append({"type": "icon", "name": name, "x": x, "y": y, "width": width, "height": height, "color": color})
    return _edit(apply, device_id)


@mcp.tool()
def paper_add_rectangle(x: int, y: int, width: int, height: int, filled: bool = False, color: str = "black", stroke_width: int = 1, device_id: str | None = None) -> Image:
    """Add a rectangle layer to one display's design and return its preview."""
    def apply(document: dict[str, Any]) -> None:
        document["layers"].append({"type": "rect", "x": x, "y": y, "width": width, "height": height, "fill": filled, "stroke_width": stroke_width, "color": color})
    return _edit(apply, device_id)


@mcp.tool()
def paper_add_line(x: int, y: int, x2: int, y2: int, color: str = "black", width: int = 1, device_id: str | None = None) -> Image:
    """Add a line layer to one display's design and return its preview."""
    def apply(document: dict[str, Any]) -> None:
        document["layers"].append({"type": "line", "x": x, "y": y, "x2": x2, "y2": y2, "width": width, "color": color})
    return _edit(apply, device_id)


@mcp.tool()
def paper_add_circle(x: int, y: int, radius: int = 10, filled: bool = False, color: str = "black", width: int = 1, device_id: str | None = None) -> Image:
    """Add a circle layer to one display's design and return its preview."""
    def apply(document: dict[str, Any]) -> None:
        document["layers"].append({"type": "circle", "x": x, "y": y, "radius": radius, "fill": filled, "width": width, "color": color})
    return _edit(apply, device_id)


@mcp.tool()
def paper_import_bitmap(png_base64: str, x: int = 0, y: int = 0, width: int = 64, height: int = 64, transparent_white: bool = False, device_id: str | None = None) -> Image:
    """Import a base64-encoded PNG layer into one display's design and return its preview."""
    def apply(document: dict[str, Any]) -> None:
        document["layers"].append({"type": "bitmap", "data": png_base64, "x": x, "y": y, "width": width, "height": height, "transparent_white": transparent_white, "color": "black"})
    return _edit(apply, device_id)


@mcp.tool()
def paper_update_layer(layer_id: str, changes: dict[str, Any], device_id: str | None = None) -> Image:
    """Update a layer in one display's design and return the new preview."""
    if not isinstance(changes, dict):
        raise ValueError("changes must be an object")
    if {"id", "type"}.intersection(changes):
        raise ValueError("A layer's id and type cannot be changed")
    def apply(document: dict[str, Any]) -> None:
        for layer in document["layers"]:
            if layer["id"] == layer_id:
                layer.update(changes)
                return
        raise ValueError(f"No layer has id {layer_id!r}")
    return _edit(apply, device_id)


@mcp.tool()
def paper_remove_layer(layer_id: str, device_id: str | None = None) -> Image:
    """Remove a layer from one display's design and return the updated preview."""
    def apply(document: dict[str, Any]) -> None:
        before = len(document["layers"])
        document["layers"] = [layer for layer in document["layers"] if layer["id"] != layer_id]
        if len(document["layers"]) == before:
            raise ValueError(f"No layer has id {layer_id!r}")
    return _edit(apply, device_id)


@mcp.tool()
def paper_clear_design(background: str = "white", device_id: str | None = None) -> Image:
    """Clear one display's saved design and return the blank preview image."""
    def apply(document: dict[str, Any]) -> None:
        document["layers"] = []
        document["background"] = background
    return _edit(apply, device_id)


@mcp.tool()
def paper_list_icons() -> list[str]:
    """List available bitmap icon names. Add one with paper_add_icon."""
    return icon_names()


@mcp.tool()
def paper_board_status(device_id: str | None = None) -> dict[str, Any]:
    """Read the selected or named display's status without changing its screen."""
    return _status_result(device_id)


@mcp.tool()
def paper_match_display_size(device_id: str | None = None) -> Image:
    """Fit one display's saved design to its native geometry and return the preview."""
    profile = config.get_profile(device_id, default=True)
    device_id = profile["id"]
    status = _device(profile).status()
    config.update_profile_status(device_id, status)
    current = read_design(device_id)
    resized = resize_design(current, int(status["width"]), int(status["height"]))
    saved = save_design(resized, expected_revision=current["revision"], device_id=device_id)
    return _preview(saved, device_id)


@mcp.tool()
def paper_upload_design(device_id: str | None = None, dry_run: bool = False) -> Any:
    """Preview or upload one display's saved design; report target and completed panel job with the PNG preview."""
    resolved = _design_device_id(device_id)
    document = read_design(resolved)
    frame, png = render_design(document)
    try:
        profile = config.get_profile(resolved, default=True)
        target = _target(profile)
        with display_lock(profile["id"]):
            device = _device(profile)
            status = device.status()
            config.update_profile_status(profile["id"], status)
            target = _target(profile, status)
            if (document["width"], document["height"]) != (int(status["width"]), int(status["height"])):
                raise DimensionMismatchError(f"Design is {document['width']}×{document['height']}; display is {status['width']}×{status['height']}. Fit the layout and review its preview before uploading.")
            if dry_run:
                result = {"target": target, "dry_run": True, "upload_skipped": True, "frame_bytes": len(frame)}
            else:
                display = device.show(frame)
                result = {"target": target, "completed": bool(display.get("completed")), "display": display}
        return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False)), Image(data=png, format="png")]
    except DeviceError as exc:
        result = {"target": target, "completed": False, "error": {"code": exc.code, "message": str(exc)}}
        return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False)), Image(data=png, format="png")]
    except RuntimeError as exc:
        result = {"target": None, "completed": False, "error": {"code": "not_configured", "message": str(exc)}}
        return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False)), Image(data=png, format="png")]


def main() -> None:
    mcp.run()


if __name__ == "__main__":  # pragma: no cover
    main()

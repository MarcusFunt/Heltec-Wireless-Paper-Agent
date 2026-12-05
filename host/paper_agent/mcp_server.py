"""MCP server for editing the local design and returning an automatic preview."""

from __future__ import annotations

from typing import Any

try:  # MCP SDK 1.x, used by the current Windows installation.
    from mcp.server.fastmcp import FastMCP, Image
except ImportError:  # MCP SDK 2.x renamed FastMCP and moved its helpers.
    from mcp.server import MCPServer as FastMCP
    from mcp.server.mcpserver import Image

from .config import api_token, board_url
from .design import icon_names, mutate_design, read_design, render_design, resize_design, save_design
from .device import Device, DeviceError
from .locking import display_lock

mcp = FastMCP("E-Paper Display Studio")


def _preview(document: dict[str, Any] | None = None) -> Image:
    if document is None:
        document = read_design()
    _, png = render_design(document)
    return Image(data=png, format="png")


@mcp.resource("paper://display/spec")
def display_spec() -> str:
    """Dimensions, editing tools, and how preview images are returned."""
    try:
        status = Device(board_url(), api_token()).status()
        dimensions = f"Connected display: {status['width']}x{status['height']} monochrome 1-bit ({status.get('board_model', 'e-paper')}). "
    except (DeviceError, RuntimeError, KeyError):
        dimensions = "The connected display's native geometry is reported by paper_board_status. "
    return (
        dimensions
        + "Design changes are saved on this computer and each editing tool returns the rendered PNG preview "
        "in the same MCP response. Use paper_match_display_size before uploading if the design canvas differs "
        "from the connected display. Use paper_upload_design only when you want to refresh the physical display. "
        "Available Lucide bitmap icons: " + ", ".join(icon_names())
    )


@mcp.tool()
def paper_get_design_preview() -> Image:
    """Return the current design as an image. Mutating design tools return this preview automatically too."""
    return _preview()


@mcp.tool()
def paper_add_text(text: str, x: int = 8, y: int = 8, size: int = 2, color: str = "black") -> Image:
    """Add text to the design and return the new preview image in this response."""
    def apply(document: dict[str, Any]) -> None:
        document["layers"].append({"type": "text", "text": text, "x": x, "y": y, "size": size, "color": color})
    return _preview(mutate_design(apply))


@mcp.tool()
def paper_add_icon(name: str, x: int = 8, y: int = 8, width: int = 24, height: int = 24, color: str = "black") -> Image:
    """Place a bundled bitmap icon by name and return the updated preview image."""
    def apply(document: dict[str, Any]) -> None:
        document["layers"].append({"type": "icon", "name": name, "x": x, "y": y, "width": width, "height": height, "color": color})
    return _preview(mutate_design(apply))


@mcp.tool()
def paper_add_rectangle(x: int, y: int, width: int, height: int, filled: bool = False, color: str = "black", stroke_width: int = 1) -> Image:
    """Add a rectangle layer and automatically return its preview."""
    def apply(document: dict[str, Any]) -> None:
        document["layers"].append({"type": "rect", "x": x, "y": y, "width": width, "height": height, "fill": filled, "stroke_width": stroke_width, "color": color})
    return _preview(mutate_design(apply))


@mcp.tool()
def paper_add_line(x: int, y: int, x2: int, y2: int, color: str = "black", width: int = 1) -> Image:
    """Add a line layer and automatically return its preview."""
    def apply(document: dict[str, Any]) -> None:
        document["layers"].append({"type": "line", "x": x, "y": y, "x2": x2, "y2": y2, "width": width, "color": color})
    return _preview(mutate_design(apply))


@mcp.tool()
def paper_add_circle(x: int, y: int, radius: int = 10, filled: bool = False, color: str = "black", width: int = 1) -> Image:
    """Add a circle layer and automatically return its preview."""
    def apply(document: dict[str, Any]) -> None:
        document["layers"].append({"type": "circle", "x": x, "y": y, "radius": radius, "fill": filled, "width": width, "color": color})
    return _preview(mutate_design(apply))


@mcp.tool()
def paper_import_bitmap(png_base64: str, x: int = 0, y: int = 0, width: int = 64, height: int = 64, transparent_white: bool = False) -> Image:
    """Import a base64-encoded PNG layer and return the rendered design preview automatically."""
    def apply(document: dict[str, Any]) -> None:
        document["layers"].append({"type": "bitmap", "data": png_base64, "x": x, "y": y, "width": width, "height": height, "transparent_white": transparent_white, "color": "black"})
    return _preview(mutate_design(apply))


@mcp.tool()
def paper_update_layer(layer_id: str, changes: dict[str, Any]) -> Image:
    """Update a layer's text, color, position, or dimensions and return the new preview image."""
    if not isinstance(changes, dict):
        raise ValueError("changes must be an object")
    protected = {"id", "type"}
    if protected.intersection(changes):
        raise ValueError("A layer's id and type cannot be changed")
    found = False
    def apply(document: dict[str, Any]) -> None:
        nonlocal found
        for layer in document["layers"]:
            if layer["id"] == layer_id:
                layer.update(changes)
                found = True
                return
        raise ValueError(f"No layer has id {layer_id!r}")
    document = mutate_design(apply)
    return _preview(document)


@mcp.tool()
def paper_remove_layer(layer_id: str) -> Image:
    """Remove a layer and return the updated preview image."""
    removed = False
    def apply(document: dict[str, Any]) -> None:
        nonlocal removed
        before = len(document["layers"])
        document["layers"] = [layer for layer in document["layers"] if layer["id"] != layer_id]
        removed = len(document["layers"]) != before
        if not removed:
            raise ValueError(f"No layer has id {layer_id!r}")
    document = mutate_design(apply)
    return _preview(document)


@mcp.tool()
def paper_clear_design(background: str = "white") -> Image:
    """Clear all design layers and return the blank preview image."""
    def apply(document: dict[str, Any]) -> None:
        document["layers"] = []
        document["background"] = background
    return _preview(mutate_design(apply))


@mcp.tool()
def paper_list_icons() -> list[str]:
    """List available bitmap icon names. Add one with paper_add_icon; that tool returns the image preview."""
    return icon_names()


@mcp.tool()
def paper_board_status() -> dict[str, Any]:
    """Read the board's Wi-Fi and display status without changing the screen."""
    return Device(board_url(), api_token()).status()


@mcp.tool()
def paper_match_display_size() -> Image:
    """Resize the saved design canvas to the connected display's native dimensions and return its preview."""
    status = Device(board_url(), api_token()).status()
    current = read_design()
    resized = resize_design(current, int(status["width"]), int(status["height"]))
    saved = save_design(resized, expected_revision=current["revision"])
    return _preview(saved)


@mcp.tool()
def paper_upload_design() -> Image:
    """Upload the saved design to the physical e-paper display and return the exact one-bit preview image."""
    design = read_design()
    frame, _ = render_design(design)
    with display_lock():
        device = Device(board_url(), api_token())
        status = device.status()
        if (design["width"], design["height"]) != (int(status["width"]), int(status["height"])):
            raise ValueError(f"Design is {design['width']}×{design['height']}; board is {status['width']}×{status['height']}.")
        device.show(frame)
    return _preview(design)


def main() -> None:
    mcp.run()


if __name__ == "__main__":  # pragma: no cover
    main()

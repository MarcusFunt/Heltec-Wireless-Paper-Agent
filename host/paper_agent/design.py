"""Shared monochrome design document, renderer, and preview state."""

from __future__ import annotations

import base64
import copy
import io
import json
import math
from functools import lru_cache
from pathlib import Path
import re
import shutil
import uuid
from typing import Any, Callable

from PIL import Image, ImageChops, ImageDraw, ImageOps

from .locking import named_lock
from .paths import data_dir
from . import config
from .render import _font, _pack

DEFAULT_WIDTH = 250
DEFAULT_HEIGHT = 122
MAX_LAYERS = 128
MAX_BITMAP_BYTES = 5 * 1024 * 1024
COLORS = {"black": 0, "white": 255}
ICON_MANIFEST = Path(__file__).parent / "icons" / "lucide_bitmaps.json"


class DesignError(ValueError):
    """Invalid design or missing icon."""


class RevisionConflict(DesignError):
    """A different editor saved a newer document."""

    def __init__(self, current: dict[str, Any]):
        super().__init__("The design changed in another editor; reload the latest version before saving.")
        self.current = current


def default_design(width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT) -> dict[str, Any]:
    return {"width": width, "height": height, "background": "white", "layers": [], "revision": 0}


def _integer(value: Any, label: str, minimum: int, maximum: int, default: int = 0) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        number = default
    return max(minimum, min(maximum, number))


def _coordinate(value: Any, label: str) -> int:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise DesignError(f"{label} must be a number") from None
    if not math.isfinite(number):
        raise DesignError(f"{label} must be finite")
    return max(-10000, min(10000, round(number)))


@lru_cache(maxsize=1)
def icon_library() -> dict[str, dict[str, Any]]:
    if not ICON_MANIFEST.is_file():
        return {}
    try:
        payload = json.loads(ICON_MANIFEST.read_text(encoding="utf-8"))
        return {item["name"]: item for item in payload.get("icons", []) if item.get("format") == "1bpp-msb"}
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise DesignError(f"Could not read the bundled icon library: {exc}") from exc


def icon_names() -> list[str]:
    return sorted(icon_library())


def icon_png(name: str) -> bytes:
    output = io.BytesIO()
    _icon_image(name).save(output, format="PNG", optimize=True)
    return output.getvalue()


@lru_cache(maxsize=256)
def _icon_image(name: str) -> Image.Image:
    item = icon_library().get(name)
    if item is None:
        raise DesignError(f"Unknown icon {name!r}; use one of the bundled Lucide icon names.")
    width, height = int(item["width"]), int(item["height"])
    raw = base64.b64decode(item["data"], validate=True)
    stride = (width + 7) // 8
    if len(raw) != stride * height:
        raise DesignError(f"Icon {name!r} has an invalid bitmap size.")
    pbm = b"P4\n" + f"{width} {height}\n".encode("ascii") + raw
    with Image.open(io.BytesIO(pbm)) as source:
        source.load()
        return source.convert("L")


def validate_design(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise DesignError("Design must be a JSON object.")
    width = _integer(value.get("width", DEFAULT_WIDTH), "width", 16, 800, DEFAULT_WIDTH)
    height = _integer(value.get("height", DEFAULT_HEIGHT), "height", 16, 480, DEFAULT_HEIGHT)
    background = str(value.get("background", "white")).lower()
    if background not in COLORS:
        raise DesignError("Background must be black or white.")
    layers = value.get("layers", [])
    if not isinstance(layers, list) or len(layers) > MAX_LAYERS:
        raise DesignError(f"A design can contain at most {MAX_LAYERS} layers.")
    normalized: list[dict[str, Any]] = []
    for raw in layers:
        if not isinstance(raw, dict):
            raise DesignError("Every design layer must be an object.")
        kind = str(raw.get("type", ""))
        if kind not in {"text", "rect", "line", "circle", "icon", "bitmap"}:
            raise DesignError(f"Unsupported layer type {kind!r}.")
        color = str(raw.get("color", "black")).lower()
        if color not in COLORS:
            raise DesignError("Layer color must be black or white.")
        layer: dict[str, Any] = {
            "id": str(raw.get("id") or uuid.uuid4()),
            "type": kind,
            "x": _coordinate(raw.get("x", 0), "x"),
            "y": _coordinate(raw.get("y", 0), "y"),
            "color": color,
        }
        if kind == "text":
            text = str(raw.get("text", ""))
            if len(text) > 1600:
                raise DesignError("Text layers are limited to 1,600 characters.")
            layer.update(text=text, size=_integer(raw.get("size", 2), "size", 1, 16, 2))
        elif kind == "line":
            layer.update(x2=_coordinate(raw.get("x2", 0), "x2"), y2=_coordinate(raw.get("y2", 0), "y2"), width=_integer(raw.get("width", 1), "line width", 1, 16, 1))
        elif kind == "circle":
            layer.update(radius=_integer(raw.get("radius", 8), "radius", 1, 480, 8), fill=bool(raw.get("fill", False)), width=_integer(raw.get("width", 1), "line width", 1, 16, 1))
        elif kind == "rect":
            layer.update(width=_integer(raw.get("width", 24), "width", 1, 800, 24), height=_integer(raw.get("height", 16), "height", 1, 480, 16), fill=bool(raw.get("fill", False)), stroke_width=_integer(raw.get("stroke_width", 1), "stroke width", 1, 16, 1))
        elif kind == "icon":
            name = str(raw.get("name", ""))
            if name not in icon_library():
                raise DesignError(f"Unknown icon {name!r}.")
            layer.update(name=name, width=_integer(raw.get("width", 24), "width", 1, 800, 24), height=_integer(raw.get("height", 24), "height", 1, 480, 24))
        elif kind == "bitmap":
            data = str(raw.get("data", ""))
            if data.startswith("data:"):
                data = data.partition(",")[2]
            try:
                decoded = base64.b64decode(data, validate=True)
            except (ValueError, base64.binascii.Error):
                raise DesignError("Bitmap layers must contain base64-encoded PNG data.") from None
            if len(decoded) > MAX_BITMAP_BYTES:
                raise DesignError("Each imported bitmap must be 5 MB or smaller.")
            try:
                with Image.open(io.BytesIO(decoded)) as bitmap:
                    bitmap.verify()
            except (OSError, ValueError):
                raise DesignError("Bitmap layers must be valid PNG images.") from None
            if not decoded.startswith(b"\x89PNG\r\n\x1a\n"):
                raise DesignError("Bitmap layers must use PNG format.")
            layer.update(data=base64.b64encode(decoded).decode("ascii"), width=_integer(raw.get("width", 32), "width", 1, 800, 32), height=_integer(raw.get("height", 32), "height", 1, 480, 32), transparent_white=bool(raw.get("transparent_white", False)))
        normalized.append(layer)
    return {"width": width, "height": height, "background": background, "layers": normalized, "revision": _integer(value.get("revision", 0), "revision", 0, 2**53, 0)}


def resize_design(document: dict[str, Any], width: int, height: int) -> dict[str, Any]:
    """Scale a design to a board's native geometry, preserving its aspect ratio."""
    source = validate_design(document)
    target_width = _integer(width, "width", 16, 800, DEFAULT_WIDTH)
    target_height = _integer(height, "height", 16, 480, DEFAULT_HEIGHT)
    scale = min(target_width / source["width"], target_height / source["height"])
    offset_x = (target_width - source["width"] * scale) / 2
    offset_y = (target_height - source["height"] * scale) / 2
    resized = dict(source)
    resized["width"], resized["height"] = target_width, target_height
    layers: list[dict[str, Any]] = []
    for original in source["layers"]:
        layer = dict(original)
        layer["x"] = round(layer["x"] * scale + offset_x)
        layer["y"] = round(layer["y"] * scale + offset_y)
        if layer["type"] == "line":
            layer["x2"] = round(layer["x2"] * scale + offset_x)
            layer["y2"] = round(layer["y2"] * scale + offset_y)
            layer["width"] = _integer(round(layer["width"] * scale), "line width", 1, 16, 1)
        elif layer["type"] == "circle":
            layer["radius"] = _integer(round(layer["radius"] * scale), "radius", 1, 480, 1)
            layer["width"] = _integer(round(layer["width"] * scale), "line width", 1, 16, 1)
        elif layer["type"] == "rect":
            layer["width"] = _integer(round(layer["width"] * scale), "width", 1, 800, 1)
            layer["height"] = _integer(round(layer["height"] * scale), "height", 1, 480, 1)
            layer["stroke_width"] = _integer(round(layer["stroke_width"] * scale), "stroke width", 1, 16, 1)
        elif layer["type"] in {"icon", "bitmap"}:
            layer["width"] = _integer(round(layer["width"] * scale), "width", 1, 800, 1)
            layer["height"] = _integer(round(layer["height"] * scale), "height", 1, 480, 1)
        elif layer["type"] == "text":
            font_size = 8 + 4 * layer["size"]
            layer["size"] = _integer(round((font_size * scale - 8) / 4), "size", 1, 16, 1)
        layers.append(layer)
    resized["layers"] = layers
    return validate_design(resized)


def _safe_device_id(device_id: str | None = None) -> str | None:
    if device_id is None:
        return config.current_profile_id()
    return config.validate_profile_id(device_id)


def design_path(device_id: str | None = None) -> Path:
    resolved = _safe_device_id(device_id)
    if resolved is None:
        return data_dir() / "studio-design.json"
    return data_dir() / "designs" / f"{resolved}.json"


def _design_lock(device_id: str | None) -> str:
    resolved = _safe_device_id(device_id)
    return "studio-design.lock" if resolved is None else f"studio-design-{resolved}.lock"


def has_saved_design(device_id: str | None = None) -> bool:
    resolved = _safe_device_id(device_id)
    path = design_path(resolved)
    if path.exists():
        return True
    return resolved is not None and resolved == config.legacy_design_device_id() and (data_dir() / "studio-design.json").exists()


def _read_design_unlocked(device_id: str | None = None) -> dict[str, Any]:
    path = design_path(device_id)
    if not path.exists() and device_id is not None and device_id == config.legacy_design_device_id():
        legacy = data_dir() / "studio-design.json"
        if legacy.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(legacy, path)
    if not path.exists():
        try:
            profile = config.get_profile(device_id) if device_id is not None else None
        except RuntimeError:
            profile = None
        width = int(profile.get("width") or DEFAULT_WIDTH) if profile else DEFAULT_WIDTH
        height = int(profile.get("height") or DEFAULT_HEIGHT) if profile else DEFAULT_HEIGHT
        return default_design(width, height)
    try:
        return validate_design(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, DesignError) as exc:
        raise DesignError(f"Could not read the saved design at {path}: {exc}") from exc


def read_design(device_id: str | None = None) -> dict[str, Any]:
    resolved = _safe_device_id(device_id)
    with named_lock(_design_lock(resolved)):
        return _read_design_unlocked(resolved)


def _write_design_unlocked(document: dict[str, Any], device_id: str | None = None) -> dict[str, Any]:
    path = design_path(device_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = validate_design(document)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(normalized, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    try:
        temporary.replace(path)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise
    return normalized


def save_design(document: dict[str, Any], expected_revision: int | None = None, device_id: str | None = None) -> dict[str, Any]:
    resolved = _safe_device_id(device_id)
    with named_lock(_design_lock(resolved)):
        current = _read_design_unlocked(resolved)
        if expected_revision is not None and current["revision"] != expected_revision:
            raise RevisionConflict(current)
        normalized = validate_design(document)
        normalized["revision"] = current["revision"] + 1
        return _write_design_unlocked(normalized, resolved)


def mutate_design(mutator: Callable[[dict[str, Any]], None], device_id: str | None = None) -> dict[str, Any]:
    resolved = _safe_device_id(device_id)
    with named_lock(_design_lock(resolved)):
        current = _read_design_unlocked(resolved)
        mutator(current)
        current["revision"] += 1
        return _write_design_unlocked(current, resolved)


def initialize_design(
    device_id: str,
    mode: str,
    source_device_id: str | None = None,
) -> dict[str, Any]:
    """Create a new device design after an explicit blank, copy, or fit choice."""
    target_id = config.validate_profile_id(device_id)
    target_profile = config.get_profile(target_id)
    target_width = int(target_profile.get("width") or DEFAULT_WIDTH)
    target_height = int(target_profile.get("height") or DEFAULT_HEIGHT)
    if mode == "blank":
        document = default_design(target_width, target_height)
    elif mode in {"copy", "fit"}:
        if not source_device_id:
            raise DesignError("Choose a source device to copy or fit its design.")
        source = read_design(source_device_id)
        document = copy.deepcopy(source) if mode == "copy" else resize_design(source, target_width, target_height)
        document["revision"] = 0
    else:
        raise DesignError("Design reuse mode must be copy, fit, or blank.")
    with named_lock(_design_lock(target_id)):
        if has_saved_design(target_id):
            raise DesignError("This display already has a saved design. Switching devices leaves it unchanged.")
        return _write_design_unlocked(document, target_id)


def render_design(document: dict[str, Any]) -> tuple[bytes, bytes]:
    design = validate_design(document)
    width, height = design["width"], design["height"]
    canvas = Image.new("L", (width, height), COLORS[design["background"]])
    draw = ImageDraw.Draw(canvas)
    for layer in design["layers"]:
        color = COLORS[layer["color"]]
        x, y = layer["x"], layer["y"]
        kind = layer["type"]
        if kind == "text":
            font_size = 8 + 4 * layer["size"]
            draw.multiline_text((x, y), layer["text"], font=_font(font_size), fill=color, spacing=1)
        elif kind == "line":
            draw.line((x, y, layer["x2"], layer["y2"]), fill=color, width=layer["width"])
        elif kind == "rect":
            box = (x, y, x + layer["width"] - 1, y + layer["height"] - 1)
            draw.rectangle(box, fill=color if layer["fill"] else None, outline=None if layer["fill"] else color, width=layer["stroke_width"])
        elif kind == "circle":
            radius = layer["radius"]
            box = (x, y, x + radius * 2, y + radius * 2)
            draw.ellipse(box, fill=color if layer["fill"] else None, outline=None if layer["fill"] else color, width=layer["width"])
        elif kind in {"icon", "bitmap"}:
            if kind == "icon":
                source = _icon_image(layer["name"])
                ink_mask = Image.eval(source, lambda pixel: 255 if pixel < 128 else 0)
                ink_mask = ink_mask.resize((layer["width"], layer["height"]), Image.Resampling.NEAREST)
                canvas.paste(color, (x, y), ink_mask)
            else:
                raw = base64.b64decode(layer["data"], validate=True)
                with Image.open(io.BytesIO(raw)) as opened:
                    source = opened.convert("RGBA")
                source = source.resize((layer["width"], layer["height"]), Image.Resampling.LANCZOS)
                luminance = source.convert("L").convert("1").convert("L")
                if layer["transparent_white"]:
                    mask = Image.eval(luminance, lambda pixel: 255 if pixel < 128 else 0)
                    mask = ImageChops.multiply(mask, source.getchannel("A"))
                    canvas.paste(color, (x, y), mask)
                else:
                    canvas.paste(luminance, (x, y))
    frame = _pack(canvas)
    output = io.BytesIO()
    canvas.save(output, format="PNG", optimize=True)
    return frame, output.getvalue()


def render_preview(document: dict[str, Any]) -> bytes:
    return render_design(document)[1]


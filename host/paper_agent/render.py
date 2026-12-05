"""Render simple black-on-white task and notification screens."""

from pathlib import Path
from typing import Any

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError as exc:  # pragma: no cover - guidance for a missing install
    raise SystemExit("Pillow is required. Install it with: python -m pip install -r requirements.txt") from exc


FONT_REGULAR = (
    Path("C:/Windows/Fonts/segoeui.ttf"),
    Path("C:/Windows/Fonts/arial.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf"),
    Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
)
FONT_BOLD = (
    Path("C:/Windows/Fonts/segoeuib.ttf"),
    Path("C:/Windows/Fonts/arialbd.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf"),
    Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
)


def _font(size: int, bold: bool = False):
    for candidate in FONT_BOLD if bold else FONT_REGULAR:
        if candidate.exists():
            try:
                return ImageFont.truetype(str(candidate), size=size)
            except OSError:
                pass
    return ImageFont.load_default()


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_width: int, max_lines: int) -> list[str]:
    lines: list[str] = []
    for paragraph in (text or "").splitlines() or [""]:
        words = paragraph.split()
        if not words:
            lines.append("")
            continue
        line = ""
        for word in words:
            candidate = word if not line else line + " " + word
            if draw.textlength(candidate, font=font) <= max_width:
                line = candidate
            else:
                if line:
                    lines.append(line)
                    line = ""
                if draw.textlength(word, font=font) <= max_width:
                    line = word
                else:
                    fragment = ""
                    for char in word:
                        if draw.textlength(fragment + char, font=font) > max_width and fragment:
                            lines.append(fragment)
                            fragment = char
                        else:
                            fragment += char
                    line = fragment
            if len(lines) >= max_lines:
                break
        if line and len(lines) < max_lines:
            lines.append(line)
        if len(lines) >= max_lines:
            break
    if len(lines) > max_lines:
        lines = lines[:max_lines]
    if lines:
        original_words = " ".join(text.split())
        if " ".join(lines).replace(" …", "") != original_words and len(lines) == max_lines:
            last = lines[-1]
            while last and draw.textlength(last + "…", font=font) > max_width:
                last = last[:-1]
            lines[-1] = last.rstrip() + "…"
    return lines


def _pack(image: Image.Image) -> bytes:
    width, height = image.size
    stride = (width + 7) // 8
    mono = image.convert("1")
    output = bytearray(stride * height)
    for y in range(height):
        for x in range(width):
            if mono.getpixel((x, y)) == 0:
                output[y * stride + x // 8] |= 0x80 >> (x % 8)
    return bytes(output)


def _display_scale(width: int, height: int) -> float:
    return max(0.5, min(width / 250, height / 122))


def render_todos(todos: list[dict[str, Any]], width: int = 250, height: int = 122) -> bytes:
    image = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(image)
    scale = _display_scale(width, height)
    px = lambda value: max(1, round(value * scale))
    title_font, row_font = _font(px(15), True), _font(px(12))
    pending = len(todos)
    draw.text((px(5), px(3)), "AGENT TODO", font=title_font, fill=0)
    count_text = f"{pending} OPEN"
    draw.text((width - draw.textlength(count_text, font=row_font) - px(6), px(6)), count_text, font=row_font, fill=0)
    rule_y = px(22)
    draw.line((px(5), rule_y, width - px(5), rule_y), fill=0, width=px(1))
    if not todos:
        draw.text((px(8), px(39)), "No open tasks.", font=_font(px(14), True), fill=0)
        draw.text((px(8), px(61)), "Add with paperctl todo add", font=_font(px(11)), fill=0)
        return _pack(image)

    # Keep a separate footer when the list overflows, and scale row spacing to
    # the connected panel rather than squeezing the Heltec-sized typography.
    row_y = px(27)
    row_gap = px(18)
    footer_y = height - px(14)
    row_text_height = px(12)
    max_rows = max(1, (footer_y - row_y - row_text_height) // row_gap + 1)
    shown = todos[:max_rows]
    for item in shown:
        prefix = f"[ ] {item['id']}  "
        draw.text((px(6), row_y), prefix, font=row_font, fill=0)
        x = px(6) + draw.textlength(prefix, font=row_font)
        available = max(px(40), width - int(x) - px(5))
        line = _wrap(draw, str(item["text"]), row_font, available, 1)[0]
        draw.text((x, row_y), line, font=row_font, fill=0)
        row_y += row_gap
    if pending > len(shown):
        msg = f"+ {pending - len(shown)} more"
        footer_font = _font(px(10))
        draw.text((width - draw.textlength(msg, font=footer_font) - px(6), footer_y), msg, font=footer_font, fill=0)
    return _pack(image)


def render_notification(
    notification: dict[str, Any], count: int, width: int = 250, height: int = 122
) -> bytes:
    image = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(image)
    scale = _display_scale(width, height)
    px = lambda value: max(1, round(value * scale))
    small, title_font, body_font = _font(px(11), True), _font(px(15), True), _font(px(12))
    priority = {0: "LOW", 1: "NORMAL", 2: "HIGH"}.get(notification["priority"], "NOTE")
    label = f"AGENT NOTE · {priority}"
    if count > 1:
        label += f" · {count} QUEUED"
    draw.text((px(5), px(3)), label, font=small, fill=0)
    draw.line((px(5), px(19), width - px(5), px(19)), fill=0, width=px(1))
    y = px(23)
    title_lines = _wrap(draw, str(notification["title"]), title_font, width - px(12), 2)
    title_step = px(17)
    for line in title_lines:
        draw.text((px(6), y), line, font=title_font, fill=0)
        y += title_step
    body = str(notification.get("body", ""))
    footer_y = height - px(13)
    if body:
        body_step = px(15)
        body_lines = _wrap(draw, body, body_font, width - px(12), max(1, (footer_y - y - px(2)) // body_step))
        for line in body_lines:
            if y + px(14) >= footer_y:
                break
            draw.text((px(6), y), line, font=body_font, fill=0)
            y += body_step
    note_id = str(notification["id"]).split("-")[0]
    footer = f"Dismiss: paperctl dismiss {note_id}"
    draw.text((px(6), footer_y), footer, font=_font(px(9)), fill=0)
    return _pack(image)


def render_blank(width: int = 250, height: int = 122) -> bytes:
    return _pack(Image.new("L", (width, height), 255))

#!/usr/bin/env python3
"""Send text, JSON drawing commands, or a monochrome image to a supported e-paper display."""
import argparse
import getpass
import json
import os
from pathlib import Path


WIDTH, HEIGHT = 250, 122


def prompt_token():
    token = os.environ.get("PAPER_AGENT_TOKEN") or getpass.getpass("Board API token: ")
    if len(token) != 64 or any(c not in "0123456789abcdefABCDEF" for c in token):
        raise ValueError("API token must be the 64-character hexadecimal value printed by the board over USB serial")
    return token.lower()


def image_frame(path, width=WIDTH, height=HEIGHT):
    """Fit and dither an image, then pack it MSB-first in the board's frame format."""
    from PIL import Image, ImageOps

    if width < 1 or width > 800 or height < 1 or height > 480 or ((width + 7) // 8) * height > 65536:
        raise ValueError("screen dimensions must be at most 800 × 480 and fit a 1..65536 byte frame")
    stride = (width + 7) // 8
    source = Image.open(path).convert("RGBA")
    opaque = Image.new("RGBA", source.size, "white")
    opaque.alpha_composite(source)
    image = ImageOps.contain(opaque.convert("RGB"), (width, height), Image.Resampling.LANCZOS)
    page = Image.new("RGB", (width, height), "white")
    page.paste(image, ((width - image.width) // 2, (height - image.height) // 2))
    mono = page.convert("1")
    output = bytearray(stride * height)
    for y in range(height):
        for x in range(width):
            if not mono.getpixel((x, y)):
                output[y * stride + x // 8] |= 0x80 >> (x % 8)
    return bytes(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog="Provided as is, without warranty. You accept all risk from installation and use.")
    parser.add_argument("--url", required=True, help="Board URL, e.g. http://192.168.1.50")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Read board status")
    text = sub.add_parser("text", help="Display text")
    text.add_argument("text")
    text.add_argument("--size", type=int, choices=range(1, 9), default=2)
    text.add_argument("--color", choices=("black", "white"), default="black")
    text.add_argument("--background", choices=("black", "white"), default="white")
    text.add_argument("--x", type=int, default=4)
    text.add_argument("--y", type=int, default=4)
    text.add_argument("--no-wrap", action="store_true")
    text.add_argument("--keep", action="store_true")
    image = sub.add_parser("image", help="Display a picture")
    image.add_argument("file", type=Path)
    document = sub.add_parser("json", help="Display drawing JSON from a file")
    document.add_argument("file", type=Path)
    args = parser.parse_args()

    import requests

    session = requests.Session()
    session.trust_env = False
    session.headers["Authorization"] = f"Bearer {prompt_token()}"
    base = args.url.rstrip("/")
    if args.command == "status":
        response = session.get(base + "/api/status", timeout=10)
        response.raise_for_status()
        print(json.dumps(response.json(), indent=2))
        return
    if args.command == "text":
        body = json.dumps({
            "text": args.text,
            "size": args.size,
            "x": args.x,
            "y": args.y,
            "color": args.color,
            "background": args.background,
            "wrap": not args.no_wrap,
            "clear": not args.keep,
        }, separators=(",", ":")).encode()
        content_type = "application/json"
    elif args.command == "json":
        body = args.file.read_bytes()
        content_type = "application/json"
    else:
        status = session.get(base + "/api/status", timeout=10)
        status.raise_for_status()
        dimensions = status.json()
        body = image_frame(args.file, int(dimensions["width"]), int(dimensions["height"]))
        content_type = "application/octet-stream"

    path = "/api/frame" if args.command == "image" else "/api/display"
    response = session.post(base + path, data=body, headers={"Content-Type": content_type}, timeout=15)
    response.raise_for_status()
    print(json.dumps(response.json(), indent=2))


if __name__ == "__main__":
    main()

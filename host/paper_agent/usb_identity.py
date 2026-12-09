"""Read-only USB board identification used before a confirmed flash."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re
import subprocess
import sys
import time
from typing import Any, Mapping


class UsbIdentityError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class UsbFingerprint:
    port: str
    device_instance_id: str
    vid: int | None
    pid: int | None
    usb_serial_number: str | None
    chip: str
    flash_vendor: str
    flash_size: int
    board_identity: str
    model_slug: str | None
    hardware_revision: str | None
    firmware_revision: str | None


def _mac_compact(value: str) -> str:
    return re.sub(r"[^0-9a-fA-F]", "", value).lower()


def _parse_flash_size(value: str) -> int:
    match = re.search(r"Detected\s+flash\s+size\s*:\s*(\d+)\s*(KB|MB|GB)\b", value, re.IGNORECASE)
    if not match:
        raise UsbIdentityError("usb_flash_size_unknown", "The board did not report a readable flash capacity.")
    unit = match.group(2).upper()
    scale = {"KB": 1024, "MB": 1024 * 1024, "GB": 1024 * 1024 * 1024}[unit]
    return int(match.group(1)) * scale


def parse_probe_output(
    *,
    port: str,
    device_instance_id: str,
    vid: int | None,
    pid: int | None,
    usb_serial_number: str | None,
    chip_output: str,
    flash_output: str,
    enrollment: Mapping[str, Any] | None,
) -> UsbFingerprint:
    """Parse sanitized esptool and PAPER-USB identify responses.

    The board's USB `enroll` response contains its API token. This parser never
    copies that field into the fingerprint or exposes it in errors.
    """
    old_firmware = enrollment is None or (
        isinstance(enrollment, Mapping)
        and enrollment.get("protocol") == "PAPER-USB/1"
        and enrollment.get("ok") is False
        and enrollment.get("error") == "unknown_operation"
    )
    if not old_firmware and (
        not isinstance(enrollment, Mapping)
        or enrollment.get("protocol") != "PAPER-USB/1"
        or enrollment.get("ok") is not True
    ):
        raise UsbIdentityError("usb_identity_unavailable", "The connected board did not provide a valid identity response.")
    chip_match = re.search(r"\bChip is\s+(ESP32-S3)\b", chip_output, re.IGNORECASE)
    mac_match = re.search(r"\bMAC\s*:\s*((?:[0-9a-f]{2}:){5}[0-9a-f]{2})\b", chip_output, re.IGNORECASE)
    vendor_match = re.search(r"\bManufacturer\s*:\s*([0-9a-f]{2})\b", flash_output, re.IGNORECASE)
    if not chip_match or not mac_match or not vendor_match:
        raise UsbIdentityError("usb_probe_incomplete", "USB probe did not identify the ESP32 chip and flash vendor.")
    compact_mac = _mac_compact(mac_match.group(1))
    if len(compact_mac) != 12:
        raise UsbIdentityError("usb_identity_incomplete", "The chip's eFuse identity is incomplete.")
    if old_firmware:
        board_identity = compact_mac
        model_slug = hardware_revision = firmware_revision = None
    else:
        board_identity = enrollment.get("device_id")
        model_slug = enrollment.get("model_slug")
        hardware_revision = enrollment.get("hardware_revision")
        firmware_revision = enrollment.get("firmware_revision")
        if not all(isinstance(value, str) and value.strip() for value in (board_identity, model_slug, hardware_revision, firmware_revision)):
            raise UsbIdentityError("usb_identity_incomplete", "The board identity response is missing model or revision information.")
        reported_identity = _mac_compact(board_identity)
        # Older firmware rendered ESP.getEfuseMac() as an integer, reversing
        # the six MAC bytes. Accept only that exact legacy representation and
        # keep the esptool eFuse value as the canonical host identity.
        legacy_reversed_mac = "".join(compact_mac[index:index + 2] for index in range(10, -1, -2))
        if reported_identity not in (compact_mac, legacy_reversed_mac):
            raise UsbIdentityError("usb_identity_mismatch", "The reported board identity does not match the chip's eFuse MAC.")
    if not isinstance(port, str) or not re.fullmatch(r"COM[1-9][0-9]*", port, re.IGNORECASE):
        raise UsbIdentityError("usb_port_invalid", "The selected USB port name is invalid.")
    if not isinstance(device_instance_id, str) or not device_instance_id.startswith("USB\\"):
        raise UsbIdentityError("usb_instance_unknown", "Windows could not positively identify this USB device instance.")
    for label, number in (("VID", vid), ("PID", pid)):
        if number is not None and (isinstance(number, bool) or not isinstance(number, int) or not 0 <= number <= 0xFFFF):
            raise UsbIdentityError("usb_instance_unknown", f"The USB {label} value is invalid.")
    return UsbFingerprint(
        port=port.upper(),
        device_instance_id=device_instance_id,
        vid=vid,
        pid=pid,
        usb_serial_number=usb_serial_number if isinstance(usb_serial_number, str) else None,
        chip=chip_match.group(1).upper(),
        flash_vendor=vendor_match.group(1).upper(),
        flash_size=_parse_flash_size(flash_output),
        board_identity=compact_mac,
        model_slug=model_slug,
        hardware_revision=hardware_revision,
        firmware_revision=firmware_revision,
    )


def _run(args: list[str], *, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        raise UsbIdentityError("usb_probe_failed", "The read-only USB identity probe could not run.") from None


def _find_port(port: str):
    try:
        from serial.tools import list_ports
    except ImportError:
        raise UsbIdentityError("serial_support_missing", "USB serial support is not installed in the host application.") from None
    try:
        matches = [item for item in list_ports.comports() if str(item.device).upper() == port.upper()]
    except Exception:
        raise UsbIdentityError("usb_port_unavailable", "Windows could not enumerate the selected USB serial port.") from None
    if len(matches) != 1:
        raise UsbIdentityError("usb_port_unavailable", "The selected USB serial port is not currently connected.")
    return matches[0]


def _windows_instance_id(port: str, info: Any) -> str:
    if os.name == "nt":
        script = (
            "$matches = @(Get-CimInstance Win32_SerialPort | "
            "Where-Object { $_.DeviceID -eq $env:PAPER_AGENT_USB_PORT }); "
            "if ($matches.Count -eq 1) { $matches[0].PNPDeviceID }"
        )
        env = os.environ.copy()
        env["PAPER_AGENT_USB_PORT"] = port
        for attempt in range(3):
            try:
                result = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                    capture_output=True,
                    text=True,
                    timeout=8,
                    check=False,
                    env=env,
                )
                value = result.stdout.strip()
                if result.returncode == 0 and value.startswith("USB\\"):
                    return value
            except (OSError, subprocess.SubprocessError):
                pass
            if attempt < 2:
                time.sleep(0.25)
    # pyserial's USB hardware ID is useful on other systems, but Windows writes
    # must require the full PNP instance ID returned above.
    value = str(getattr(info, "hwid", ""))
    if value.startswith("USB\\"):
        return value
    raise UsbIdentityError("usb_instance_unknown", "Windows could not positively identify this USB device instance.")


def _read_board_identity(port: str, *, serial_factory=None, timeout: float = 20.0, retry_interval: float = 0.75) -> Mapping[str, Any]:
    if serial_factory is None:
        try:
            import serial
        except ImportError:
            raise UsbIdentityError("serial_support_missing", "USB serial support is not installed in the host application.") from None
        serial_factory = serial.Serial
    request = json.dumps({"protocol": "PAPER-USB/1", "op": "identify"}, separators=(",", ":")).encode("ascii") + b"\n"
    try:
        connection = serial_factory(port, 115200, timeout=0.15, write_timeout=1)
    except Exception:
        raise UsbIdentityError("usb_serial_open_failed", "The selected board's USB serial port could not be opened.") from None
    try:
        # Drain boot logs only; never include their contents in an error or job result.
        time.sleep(0.25)
        while connection.in_waiting:
            connection.readline()
        connection.write(request)
        connection.flush()
        deadline = time.monotonic() + timeout
        next_request_at = time.monotonic() + retry_interval
        while time.monotonic() < deadline:
            line = connection.readline()
            if not line:
                now = time.monotonic()
                if now >= next_request_at:
                    connection.write(request)
                    connection.flush()
                    next_request_at = now + retry_interval
                continue
            try:
                value = json.loads(line.decode("utf-8", errors="strict"))
            except (UnicodeError, json.JSONDecodeError):
                value = None
            if isinstance(value, dict) and value.get("protocol") == "PAPER-USB/1":
                return value
            now = time.monotonic()
            if now >= next_request_at:
                connection.write(request)
                connection.flush()
                next_request_at = now + retry_interval
    except Exception:
        raise UsbIdentityError("usb_serial_probe_failed", "The selected board did not answer the read-only identity request.") from None
    finally:
        try:
            connection.close()
        except Exception:
            pass
    raise UsbIdentityError("usb_identity_unavailable", "The board did not answer PAPER-USB/1 identity discovery.")


def probe_usb(port: str) -> UsbFingerprint:
    """Identify the live COM target without writing flash or changing settings."""
    if not isinstance(port, str) or not re.fullmatch(r"COM[1-9][0-9]*", port, re.IGNORECASE):
        raise UsbIdentityError("usb_port_invalid", "The selected USB port name is invalid.")
    info = _find_port(port)
    instance_id = _windows_instance_id(port, info)
    base = [sys.executable, "-m", "esptool", "--chip", "esp32s3", "--port", port.upper(), "--baud", "115200"]
    chip = _run(base + ["chip_id"])
    if chip.returncode != 0:
        raise UsbIdentityError("usb_chip_probe_failed", "The connected board did not answer the ESP32-S3 chip probe.")
    flash = _run(base + ["flash_id"])
    if flash.returncode != 0:
        raise UsbIdentityError("usb_flash_probe_failed", "The connected board did not answer the flash identification probe.")
    try:
        enrollment = _read_board_identity(port.upper())
    except UsbIdentityError as exc:
        if exc.code != "usb_identity_unavailable":
            raise
        # Older firmware may not speak PAPER-USB/1 yet. The caller must display
        # this as unverified and request an explicit model/revision confirmation.
        enrollment = None
    return parse_probe_output(
        port=port.upper(),
        device_instance_id=instance_id,
        vid=getattr(info, "vid", None),
        pid=getattr(info, "pid", None),
        usb_serial_number=getattr(info, "serial_number", None),
        chip_output=chip.stdout,
        flash_output=flash.stdout,
        enrollment=enrollment,
    )

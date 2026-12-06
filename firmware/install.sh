#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

usage() {
  cat <<'HELP'
Usage: ./install.sh [--help]

Interactive setup for Heltec Wireless Paper V1.1/V1.2, Wireless Tracker V1.1,
or experimental TRMNL 7.5 OG. The TRMNL target has passed an initial physical
smoke test on the XIAO ESP32-S3 Plus + EE04 configuration. Confirm the exact board and USB serial port.
The script creates a local Python environment,
installs tools, builds firmware, offers a private flash backup, and asks before upload.

Configure Wi-Fi after flashing by joining the board's WPA2 setup access point and
opening http://192.168.4.1/. Credentials are saved by the device in nonvolatile storage.
No Wi-Fi credentials are needed in this script or firmware build.
Backups and personal firmware builds stay local and must not be shared.
Linux/macOS require Python 3.10+ with venv support. No system packages or sudo are used.
On Windows, use the documented PlatformIO commands or run Bash in a suitable setup.

Heltec Wireless Paper Agent based on the MIT-licensed Wireless Paper API by Ramazan Yavuz.
LoRa is disabled in this build. Provided as is, without warranty of any kind.
You accept all risk from installation and use.
HELP
}

case "${1:-}" in
  --help|-h) usage; exit 0 ;;
  '') ;;
  *) usage >&2; exit 2 ;;
esac
if (( $# > 1 )); then usage >&2; exit 2; fi
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
cd -- "$root"
command -v python3 >/dev/null || { echo 'Install Python 3 with venv support, then rerun this script.' >&2; exit 1; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' || { echo 'Python 3.10 or newer is required.' >&2; exit 1; }
trap 'echo "Installation stopped. Existing flash backups are kept in .local/backups/." >&2' ERR
trap 'exit 130' INT TERM

ask_yes() {
  local answer
  read -r -p "$1" answer || { echo 'No input received; stopping.' >&2; exit 1; }
  case "$answer" in y|Y|yes|YES) return 0;; '') [[ "$2" == yes ]];; *) return 1;; esac
}

printf '\nBoard to install:\n  1) Wireless Paper V1.1\n  2) Wireless Tracker V1.1 (160 x 80 TFT)\n  3) Wireless Paper V1.1.1 / V1.2\n  4) TRMNL 7.5 OG (experimental; hardware test required)\n'
while true; do
  read -r -p 'Board [1]: ' choice
  case "${choice:-1}" in
    1) environment=paper; break;;
    2) environment=tracker; break;;
    3) environment=paper12; break;;
    4) environment=trmnl_og; break;;
    *) echo 'Choose 1, 2, 3, or 4.';;
  esac
done

if [[ ! -x .venv/bin/python ]]; then python3 -m venv .venv; fi
python="$root/.venv/bin/python"
"$python" -m pip install --disable-pip-version-check -r requirements.txt
ports=()
while IFS= read -r item; do ports+=("$item"); done < <("$python" - <<'PY'
from serial.tools import list_ports
for port in sorted(list_ports.comports(),key=lambda p:p.device):
    print(port.device+' | '+port.description)
PY
)
printf '\nDetected serial ports:\n'
if (( ${#ports[@]} )); then
  for (( i=0; i<${#ports[@]}; i++ )); do printf '  %s) %s\n' "$((i+1))" "${ports[$i]}"; done
else
  echo '  None detected. Connect a USB data cable or enter a port path.'
fi
while true; do
  read -r -p 'Port number or full serial port path: ' selected
  if [[ "$selected" =~ ^[0-9]+$ && ${#selected} -le 3 ]]; then
    index=$((10#$selected-1))
    if (( index >= 0 && index < ${#ports[@]} )); then port=${ports[$index]%% | *}; break; fi
  elif [[ -n "$selected" ]]; then port=$selected; break
  fi
  echo 'Select an available port or enter its path.'
done

echo "Building $environment firmware. Wi-Fi credentials are entered later through the device setup page."
"$python" -m platformio run -e "$environment"
if ask_yes 'Save a private backup of the existing board flash first? [Y/n] ' yes; then
  mkdir -p .local/backups
  backup=$(mktemp -d "$root/.local/backups/$environment-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")
  "$python" -m esptool --port "$port" read-flash 0 ALL "$backup/original-flash.bin"
  "$python" - "$backup" <<'PY'
from pathlib import Path
import hashlib,sys
folder=Path(sys.argv[1]);path=folder/'original-flash.bin';path.chmod(0o600)
(folder/'original-flash.sha256').write_text(hashlib.sha256(path.read_bytes()).hexdigest()+'  original-flash.bin\n')
PY
  echo "Backup saved in $backup"
fi
printf '\nReady: environment %s, USB port %s.\n' "$environment" "$port"
if ! ask_yes "Replace this board's firmware now? [y/N] " no; then echo 'Build and private settings kept. Nothing uploaded.'; exit 0; fi
"$python" -m platformio run -e "$environment" -t upload --upload-port "$port"
printf '\nInstallation complete. If no Wi-Fi network is saved, the setup access point is active.\n'
echo 'Read its password over USB serial, join the setup network, and open http://192.168.4.1/.'
echo 'Choose a nearby network, enter its password, and save. The board stores credentials in NVS and restarts.'
echo 'If a saved network cannot be reached at startup, the setup access point appears again.'
echo "Open a second terminal and run: .venv/bin/pio device monitor --port $port --baud 115200"
echo 'Store the API token and setup access point password printed to USB serial.'
echo 'LoRa is disabled: the radio is held in reset and no radio API or sender is included.'

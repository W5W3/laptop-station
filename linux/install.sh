#!/usr/bin/env bash
# Laptop Station for Linux (made on Bazzite / Fedora Atomic; works on other distros with NetworkManager or none).
# Run once from the repository folder:   bash linux/install.sh
# - builds the laptop's boot files (tools/setup.py) if they aren't there yet
# - uses the system's python3 + tkinter + ffmpeg if they are all there,
#   otherwise makes a small Fedora distrobox "laptop-station" with them (Bazzite ships distrobox)
# - adds "Laptop Station" to the app menu and the desktop
set -euo pipefail
PROJ="$(cd "$(dirname "$0")/.." && pwd)"
APP="$PROJ/laptop_station.pyw"
BOX=laptop-station

say() { printf '\n== %s\n' "$*"; }
die() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

case "$PROJ" in
  /run/media/*|/media/*|/mnt/*) die "Copy the folder into your home folder first (USB sticks can't keep the SSH key private)." ;;
esac

say "Checking the host"
for c in pkexec ip /usr/bin/python3 ssh-keygen; do command -v "$c" >/dev/null || die "'$c' is missing on this system."; done
command -v nmcli >/dev/null || echo "note: nmcli not found (fine if NetworkManager isn't used)."
command -v ethtool >/dev/null || echo "note: ethtool not found; 'Force 100 Mbps' will be skipped (usually fine)."

if [ ! -f "$PROJ/tftproot/pxelinux.0" ] || [ ! -f "$PROJ/keys/client_ed25519" ]; then
  say "Downloading and building the laptop boot files"
  /usr/bin/python3 "$PROJ/tools/setup.py"
fi
chmod 600 "$PROJ/keys/client_ed25519"
chmod +x "$PROJ/netd.py" "$APP" 2>/dev/null || true

host_ok=1
python3 -c 'import tkinter' 2>/dev/null || { echo "host: python3-tkinter missing"; host_ok=0; }
if command -v ffmpeg >/dev/null; then
  ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libmp3lame || { echo "host: ffmpeg has no MP3 encoder"; host_ok=0; }
else
  echo "host: ffmpeg missing"; host_ok=0
fi
command -v ssh >/dev/null || { echo "host: ssh missing"; host_ok=0; }

if [ $host_ok = 1 ]; then
  say "Everything needed is already installed; no container needed"
  EXEC="/usr/bin/python3 \"$APP\""
else
  command -v distrobox >/dev/null || die "Install python3-tkinter, ffmpeg and openssh-clients, or install distrobox, then run this again."
  say "Setting up the '$BOX' distrobox (Fedora + tkinter + ffmpeg; a few minutes the first time)"
  if ! distrobox list 2>/dev/null | grep -qw "$BOX"; then
    distrobox create --yes --name "$BOX" --image quay.io/fedora/fedora:latest
  fi
  distrobox enter "$BOX" -- sudo dnf install -y python3 python3-tkinter ffmpeg-free openssh-clients xdg-user-dirs xdg-utils
  distrobox enter "$BOX" -- sh -c 'ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libmp3lame' \
    || echo "WARNING: this ffmpeg has no MP3 encoder; MP3 CDs won't work until RPM Fusion's ffmpeg is installed in the box."
  EXEC="distrobox enter $BOX -- python3 \"$APP\""
fi

say "Adding the menu entry"
mkdir -p "$HOME/.local/share/applications"
DESK="$HOME/.local/share/applications/laptop-station.desktop"
cat > "$DESK" <<EOD
[Desktop Entry]
Type=Application
Name=Laptop Station
Comment=Run an old diskless laptop as a CD/DVD and floppy station over an Ethernet cable
Exec=$EXEC
Icon=media-optical
Terminal=false
Categories=AudioVideo;Utility;
EOD
chmod +x "$DESK"
DTOP="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"
if [ -d "$DTOP" ]; then cp "$DESK" "$DTOP/"; chmod +x "$DTOP/laptop-station.desktop"; fi

say "Done"
echo "Start 'Laptop Station' from the app menu (or run: $EXEC)."
echo "Cable this computer to the old laptop, pick the port under 'Cable port', click Start laptop."

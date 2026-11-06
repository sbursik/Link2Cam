#!/bin/bash
# Adds Link2Cam to your desktop's application menu.
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$HOME/.local/share/applications"
cat > "$HOME/.local/share/applications/link2cam.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Link2Cam
Comment=Preview and control the Insta360 Link 2 webcam
Exec=python3 "$DIR/link2cam.py"
Icon=camera-web
Terminal=false
Categories=AudioVideo;Video;
StartupWMClass=io.github.link2cam
DESKTOP
chmod +x "$DIR/link2cam.py"
command -v v4l2-ctl >/dev/null || echo "Note: v4l2-ctl not found - install it with: sudo apt install v4l-utils"
echo "Installed. Look for Link2Cam in your app menu."

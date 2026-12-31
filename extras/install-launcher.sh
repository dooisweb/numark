#!/bin/sh
# Adds the mixer to the app menu of the current user.
set -e
folder=$(cd "$(dirname "$0")/.." && pwd)
menu="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
mkdir -p "$menu"
cat > "$menu/turntable-mixer.desktop" <<END
[Desktop Entry]
Type=Application
Name=Turntable mixer
Comment=Mix a USB turntable with Spotify
Exec=/usr/bin/python3 "$folder/app.py"
Icon=audio-card
Categories=AudioVideo;Audio;
Terminal=false
END
echo "Added \"Turntable mixer\" to your app menu."

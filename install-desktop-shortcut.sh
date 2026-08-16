#!/usr/bin/env bash
# Adds an "Episode Studio" entry to the app menu AND a clickable icon on the
# Desktop. Safe to re-run; it just overwrites both entries.
set -euo pipefail
APP_DIR="$(dirname "$(readlink -f "$0")")"

# A 256px icon; assets/logo.png is a 16 MB full-res image that icon caches choke on.
ICON="$APP_DIR/assets/icon.png"
if [ ! -f "$ICON" ] && command -v ffmpeg >/dev/null 2>&1; then
  ffmpeg -y -i "$APP_DIR/assets/logo.png" \
    -vf "scale=256:256:force_original_aspect_ratio=decrease,pad=256:256:(ow-iw)/2:(oh-ih)/2:color=0x00000000" \
    -loglevel error "$ICON" || ICON="$APP_DIR/assets/logo.png"
fi
[ -f "$ICON" ] || ICON="$APP_DIR/assets/logo.png"

# Exec must be a bare command path: single quotes are reserved characters in the
# Desktop Entry spec and make the file fail desktop-file-validate.
write_entry() {
  cat > "$1" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=Episode Studio
Comment=Process podcast episodes (video, audio, transcript, summaries)
Exec=$APP_DIR/run.sh
Path=$APP_DIR
Icon=$ICON
Terminal=true
Categories=AudioVideo;Audio;
EOF
  chmod +x "$1"
}

MENU="$HOME/.local/share/applications/grass-valley-studio.desktop"
mkdir -p "$(dirname "$MENU")"
write_entry "$MENU"

DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"
if [ -d "$DESKTOP_DIR" ]; then
  write_entry "$DESKTOP_DIR/Episode Studio.desktop"
  # KDE refuses to launch a .desktop on the Desktop unless it is marked trusted.
  command -v kwriteconfig6 >/dev/null 2>&1 &&
    gio set "$DESKTOP_DIR/Episode Studio.desktop" metadata::trusted true 2>/dev/null || true
fi

command -v update-desktop-database >/dev/null 2>&1 &&
  update-desktop-database "$(dirname "$MENU")" 2>/dev/null || true

echo "Installed: $MENU"
[ -d "$DESKTOP_DIR" ] && echo "Installed: $DESKTOP_DIR/Episode Studio.desktop"
echo "Look for 'Episode Studio' in your application menu and on your Desktop."

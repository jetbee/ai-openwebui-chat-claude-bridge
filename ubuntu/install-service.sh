#!/bin/bash
# Install claude-relay as a systemd USER service and keep it running after logout.
# Run by the user on this machine (needs sudo once, for linger). NOT run by Claude.
# Undo:  systemctl --user disable --now claude-relay; rm ~/.config/systemd/user/claude-relay.service
#        sudo loginctl disable-linger "$USER"
set -eu
DIR="$HOME/claude-relay"
[ -f "$DIR/relay.py" ] || { echo "no $DIR/relay.py"; exit 1; }
[ -f "$DIR/claude-relay.service" ] || { echo "no $DIR/claude-relay.service"; exit 1; }
python3 -I -m py_compile "$DIR/relay.py"

mkdir -p "$HOME/.config/systemd/user"
cp "$DIR/claude-relay.service" "$HOME/.config/systemd/user/claude-relay.service"
systemctl --user daemon-reload

# check sudo first, so a failure does not leave the relay stopped (use: ssh -t host "bash ...")
sudo -v || { echo "sudo failed; nothing was stopped. Run with a terminal (ssh -t)."; exit 1; }

# stop the manually started relay (the one listening on the configured port 8766 only)
PID=$(ss -ltnp 2>/dev/null | grep ':8766 ' | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2 || true)
if [ -n "${PID:-}" ]; then
  echo "stopping manual relay pid=$PID"
  kill "$PID"; sleep 2
fi

sudo loginctl enable-linger "$USER"
systemctl --user enable --now claude-relay
sleep 3
systemctl --user --no-pager status claude-relay | head -8
ss -ltn | grep ':8766 ' || echo "WARNING: 8766 is not listening"
loginctl show-user "$USER" -p Linger

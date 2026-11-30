#!/usr/bin/env bash
# Remove o sysup (mantém logs e histórico em ~/.local/state/sysup para consulta).
set -euo pipefail

USER_NAME="$(id -un)"
HOME_DIR="${HOME:-$(getent passwd "$USER_NAME" | cut -d: -f6)}"
LIB_DIR="$HOME_DIR/.local/lib/sysup"
DATA_DIR="${XDG_DATA_HOME:-$HOME_DIR/.local/share}"
SYSTEMD_USER="$HOME_DIR/.config/systemd/user"
RULE_FILE="/etc/sudoers.d/99-sysup-${USER_NAME}"

echo "==> desinstalando sysup"
systemctl --user disable --now sysup-daemon.service 2>/dev/null || true
rm -f "$SYSTEMD_USER/sysup-daemon.service"
systemctl --user daemon-reload 2>/dev/null || true
rm -f "$DATA_DIR/applications/io.github.sysup.Sysup.desktop" "$HOME_DIR/.local/bin/sysup"
update-desktop-database "$DATA_DIR/applications" 2>/dev/null || true

if [[ -f "$RULE_FILE" ]]; then
    sudo rm -f "$RULE_FILE"
    echo "==> regra sudoers removida: $RULE_FILE"
fi

rm -f "$LIB_DIR/sysup.py" "$LIB_DIR/gui.py" "$LIB_DIR/common.py" \
      "$LIB_DIR/install.sh" "$LIB_DIR/uninstall.sh" "$LIB_DIR/README.md"
rmdir "$LIB_DIR" 2>/dev/null || true

echo "==> pronto. Configs em ~/.config/sysup e logs em ~/.local/state/sysup foram mantidos."

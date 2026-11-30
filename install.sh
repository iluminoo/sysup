#!/usr/bin/env bash
# Instalação única do sysup. Pede senha uma vez para gravar a regra de sudoers.
set -euo pipefail

USER_NAME="$(id -un)"
HOME_DIR="${HOME:-$(getent passwd "$USER_NAME" | cut -d: -f6)}"
LIB_DIR="$HOME_DIR/.local/lib/sysup"
BIN_DIR="$HOME_DIR/.local/bin"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME_DIR/.config}/sysup"
DATA_DIR="${XDG_DATA_HOME:-$HOME_DIR/.local/share}"
SYSTEMD_USER="$HOME_DIR/.config/systemd/user"
PACMAN_BIN="$(command -v pacman)"
FLATPAK_BIN="$(command -v flatpak)"

echo "==> sysup — instalação"
echo "    usuário: $USER_NAME"
echo "    pacman:  $PACMAN_BIN"
echo "    flatpak: $FLATPAK_BIN"

if ! sudo -n true 2>/dev/null; then
    echo
    echo "Vou pedir sua senha UMA vez. Ela só serve para gravar a regra"
    echo "NOPASSWD limitada a pacman e flatpak (yay chama pacman internamente)."
    sudo -v
fi

# --- código ----------------------------------------------------------------
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mkdir -p "$LIB_DIR" "$BIN_DIR" "$CONFIG_DIR" "$DATA_DIR/applications"
if [[ "$SRC_DIR" != "$LIB_DIR" ]]; then
    echo "==> copiando o código de $SRC_DIR para $LIB_DIR"
    install -m 0755 "$SRC_DIR/sysup.py" "$SRC_DIR/gui.py" \
        "$SRC_DIR/install.sh" "$SRC_DIR/uninstall.sh" "$LIB_DIR/"
    install -m 0644 "$SRC_DIR/common.py" "$SRC_DIR/README.md" "$LIB_DIR/"
fi
chmod +x "$LIB_DIR/sysup.py" "$LIB_DIR/gui.py" "$LIB_DIR/install.sh" "$LIB_DIR/uninstall.sh"

cat > "$BIN_DIR/sysup" <<EOF
#!/usr/bin/env bash
exec python3 "$LIB_DIR/sysup.py" "\$@"
EOF
chmod +x "$BIN_DIR/sysup"

if [[ ! -f "$CONFIG_DIR/config.json" ]]; then
    cat > "$CONFIG_DIR/config.json" <<'EOF'
{
  "auto_run": true,
  "start_delay": 60,
  "enabled": { "pacman": true, "flatpak": true, "yay": true },
  "noconfirm": true,
  "yay_devel": false,
  "notify": true,
  "keep_history": 50
}
EOF
fi

# --- sudoers restrito ------------------------------------------------------
RULE_FILE="/etc/sudoers.d/99-sysup-${USER_NAME}"
TMP_RULE="$(mktemp)"
cat > "$TMP_RULE" <<EOF
# sysup — atualizações automáticas (gerado por $LIB_DIR/install.sh)
# escopo mínimo: apenas pacman e flatpak como root, sem senha.
${USER_NAME} ALL=(root) NOPASSWD: ${PACMAN_BIN}, ${FLATPAK_BIN}
EOF
if ! sudo visudo -cf "$TMP_RULE" >/dev/null; then
    echo "ERRO: a regra de sudoers gerada é inválida. Nada foi alterado." >&2
    rm -f "$TMP_RULE"
    exit 1
fi
sudo install -m 0440 -o root -g root "$TMP_RULE" "$RULE_FILE"
rm -f "$TMP_RULE"
echo "==> regra sudoers instalada: $RULE_FILE"

# --- systemd --user --------------------------------------------------------
mkdir -p "$SYSTEMD_USER"
cat > "$SYSTEMD_USER/sysup-daemon.service" <<EOF
[Unit]
Description=sysup — atualiza pacman, flatpak e yay

[Service]
Type=simple
ExecStart=/usr/bin/python3 "$LIB_DIR/sysup.py" daemon
Restart=on-failure
RestartSec=10
Environment=PATH=/usr/local/bin:/usr/bin:/bin

[Install]
WantedBy=default.target
EOF

# --- launcher do painel ----------------------------------------------------
cat > "$DATA_DIR/applications/io.github.sysup.Sysup.desktop" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=SYSUP — Central de Atualizações
Comment=HUD de atualizações: pacman, flatpak e yay em tempo real
Exec=$BIN_DIR/sysup gui
Icon=software-update-available-symbolic
Categories=System;Utility;
Keywords=sysup;atualizacao;update;pacman;flatpak;yay;hud;
Terminal=false
StartupNotify=true
EOF
update-desktop-database "$DATA_DIR/applications" 2>/dev/null || true

# --- evita atualização duplicada do CachyOS --------------------------------
if systemctl --user is-enabled arch-update.timer >/dev/null 2>&1; then
    systemctl --user disable --now arch-update.timer || true
    echo "==> arch-update.timer desativado (o sysup assume as atualizações)."
fi

systemctl --user daemon-reload
systemctl --user enable --now sysup-daemon.service
echo "==> serviço sysup-daemon.service ativado (inicia no login)."

echo
echo "Pronto! A janela do painel NÃO abre sozinha."
echo "  • abrir painel: $BIN_DIR/sysup gui   (ou busque SYSUP no menu)"
echo "  • daemon:       systemctl --user status sysup-daemon.service"
echo "  • terminal:     $BIN_DIR/sysup status"
echo "  • demo:         SYSUP_DEMO=1 $BIN_DIR/sysup daemon   (em outro terminal)"
echo
echo "A atualização automática dispara ~60s após cada login."

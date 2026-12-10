#!/bin/bash
# One-time network setup for the indoor demo. Run it yourself in an SSH terminal (it asks for your sudo
# password and your Purdue login; neither is saved anywhere except the Wi-Fi profile on this Pi):
#
#     bash ~/testing/demo_net/setup_network.sh
#
# 1. Tailscale: SSH from anywhere by name (PAL3.0 / eduroam isolation and changing IPs stop mattering) and,
#    later, the public demo URL (Tailscale Funnel). Prints a login link: open it and log in once.
# 2. eduroam: a saved Wi-Fi profile that connects automatically (before the phone hotspots).
set -e

echo "== 1. Tailscale"
if ! command -v tailscale >/dev/null; then
    curl -fsSL https://tailscale.com/install.sh | sh          # official installer (adds their apt repository)
fi
sudo systemctl enable --now tailscaled
sudo tailscale set --operator="$USER" 2>/dev/null || true      # lets the demo start Funnel without sudo
echo "If a login link appears below, open it on your phone or laptop and log in (any Google/GitHub/Microsoft account):"
sudo tailscale up --ssh --hostname=cosmo --operator="$USER"
tailscale status | head -3

echo
echo "== 2. eduroam (Purdue login, e.g. yourname@purdue.edu)"
read -r -p "eduroam username: " ED_USER
read -r -s -p "eduroam password (not shown): " ED_PASS; echo
sudo nmcli connection delete eduroam >/dev/null 2>&1 || true
sudo nmcli connection add type wifi con-name eduroam ifname wlan0 ssid eduroam \
    wifi-sec.key-mgmt wpa-eap 802-1x.eap peap 802-1x.phase2-auth mschapv2 \
    802-1x.identity "$ED_USER" 802-1x.password "$ED_PASS" \
    802-1x.ca-cert /etc/ssl/certs/ca-certificates.crt \
    connection.autoconnect yes connection.autoconnect-priority 20 >/dev/null
if sudo nmcli connection up eduroam >/dev/null 2>&1; then
    echo "eduroam connected (server certificate checked against the system CAs)."
else
    echo "Couldn't verify eduroam's server certificate against the system CAs; retrying without that check."
    sudo nmcli connection modify eduroam 802-1x.ca-cert "" 802-1x.system-ca-certs no
    sudo nmcli connection up eduroam && echo "eduroam connected (without a certificate check)."
fi
unset ED_PASS
ip -4 -br addr show wlan0

echo
echo "== 3. Public demo page (Tailscale Funnel -> the demo server on port 8200)"
echo "The first time, this prints a link to allow Funnel on your tailnet: open it, approve, then it continues."
tailscale funnel --bg 8200 || sudo tailscale funnel --bg 8200
tailscale funnel status

echo
echo "== 4. Start the demo server automatically at boot? (it holds the motor board, LiDAR and gyro while running;"
echo "      stop it with 'sudo systemctl stop cosmo-demo' before running follow.py or other robot programs)"
read -r -p "Install the boot service? [y/N] " YN
if [[ "$YN" =~ ^[Yy] ]]; then
    sudo tee /etc/systemd/system/cosmo-demo.service >/dev/null <<UNIT
[Unit]
Description=Cosmo indoor demo server (port 8200)
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=/home/$USER/testing
ExecStart=/home/$USER/testing/.venv/bin/python -u /home/$USER/testing/demo_indoor/server.py
Restart=on-failure
RestartSec=5
KillSignal=SIGTERM

[Install]
WantedBy=multi-user.target
UNIT
    sudo systemctl daemon-reload
    sudo systemctl enable --now cosmo-demo
    systemctl --no-pager status cosmo-demo | head -5
fi
echo
echo "Done."
echo "  SSH from your laptop (Tailscale installed, same account): ssh $USER@cosmo"
echo "  Public page: $(tailscale status --json 2>/dev/null | python3 -c 'import json,sys; print("https://" + json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null)"
echo "  Operator page: the same address + ?op=\$(cat ~/.config/cosmo_demo_key)"

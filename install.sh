#!/bin/sh
# ANDOZ do'koni. Faqat o'z papkasi, foydalanuvchisi va xizmatini yaratadi.
set -eu
cd /opt/andoz
id andoz >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin andoz
mkdir -p /var/lib/andoz/img
cp -n img/*.jpg img/*.png /var/lib/andoz/img/
chown -R andoz:andoz /var/lib/andoz
chmod 750 /var/lib/andoz
cat > /etc/systemd/system/andoz.service <<'UNIT'
[Unit]
Description=ANDOZ shop
After=network.target
[Service]
User=andoz
Environment=PORT=8300 DATA=/var/lib/andoz
ExecStart=/usr/bin/python3 /opt/andoz/server.py
Restart=always
MemoryMax=450M
OOMScoreAdjust=500
OOMPolicy=continue
CPUQuota=80%
CPUWeight=20
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=/var/lib/andoz
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now andoz
sleep 2
systemctl is-active andoz
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8300/

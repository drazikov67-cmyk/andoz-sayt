#!/bin/sh
# Shoxona Hadya do'koni. Faqat o'z papkasi, foydalanuvchisi va xizmatini yaratadi.
set -eu
cd /opt/shoxona
id shoxona >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin shoxona
mkdir -p /var/lib/shoxona/img
cp -n img/*.jpg /var/lib/shoxona/img/
chown -R shoxona:shoxona /var/lib/shoxona
chmod 750 /var/lib/shoxona
cat > /etc/systemd/system/shoxona.service <<'UNIT'
[Unit]
Description=Shoxona Hadya shop
After=network.target
[Service]
User=shoxona
Environment=SITE=https://shoxona.andozcoffee.uz
Environment=PORT=8400 DATA=/var/lib/shoxona
ExecStart=/usr/bin/python3 /opt/shoxona/server.py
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
ReadWritePaths=/var/lib/shoxona
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now shoxona
sleep 2
systemctl is-active shoxona
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8400/

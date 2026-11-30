#!/bin/bash
# Provision the LockMaxxing broker + analysis bridge on an Amazon Linux 2023 host.
# Run as root (via EC2 user-data or SSM). Reusable/idempotent.
#
# AL2023 has no 'mosquitto' package, so the broker runs as the official Mosquitto
# Docker container; the bridge runs on python3.11 (AL2023's default is 3.9, too
# old for MediaPipe). Code + model + certs come from the bootstrap S3 bucket,
# uploaded by tools/deploy_broker.py.
#
# Args (positional):  <bucket> <region> <authorized-gestures>
set -xe
exec > /var/log/lockmaxx-setup.log 2>&1

BUCKET="${1:?bucket}"; REGION="${2:?region}"; AUTH="${3:-Victory}"
PREFIX="broker-deploy"

dnf install -y docker python3.12 python3.12-pip tar gzip \
    mesa-libGL mesa-libEGL mesa-libGLES libglvnd-glx libglvnd-egl libglvnd-gles libglvnd-opengl
systemctl enable --now docker

mkdir -p /opt/lockmaxx /opt/lockmaxx/certs
aws s3 cp "s3://$BUCKET/$PREFIX/backend.tar.gz" /opt/lockmaxx/backend.tar.gz --region "$REGION"
tar xzf /opt/lockmaxx/backend.tar.gz -C /opt/lockmaxx
aws s3 cp "s3://$BUCKET/$PREFIX/certs.tar.gz" /opt/lockmaxx/certs.tar.gz --region "$REGION"
tar xzf /opt/lockmaxx/certs.tar.gz -C /opt/lockmaxx/certs
mv /opt/lockmaxx/certs/certs/* /opt/lockmaxx/certs/ 2>/dev/null || true
chmod 644 /opt/lockmaxx/certs/*.crt
chmod 600 /opt/lockmaxx/certs/*.key
# The Mosquitto container drops privileges to its 'mosquitto' user (uid 1883);
# own the certs by that uid so it can read the 600 key without weakening perms.
chown -R 1883:1883 /opt/lockmaxx/certs

# --- broker: official Mosquitto container, mTLS on 8883 ----------------------
cat > /opt/lockmaxx/mosquitto.conf <<'EOF'
listener 8883 0.0.0.0
cafile   /mosquitto/certs/ca.crt
certfile /mosquitto/certs/server.crt
keyfile  /mosquitto/certs/server.key
require_certificate true
tls_version tlsv1.2
allow_anonymous true
log_dest stdout
EOF
docker rm -f lockmaxx-mosq 2>/dev/null || true
docker run -d --name lockmaxx-mosq --restart always -p 8883:8883 \
  -v /opt/lockmaxx/mosquitto.conf:/mosquitto/config/mosquitto.conf:ro \
  -v /opt/lockmaxx/certs:/mosquitto/certs:ro \
  eclipse-mosquitto:2.0.18

# --- bridge: MediaPipe recognition as a localhost subscriber -----------------
python3.12 -m pip install --root-user-action=ignore -r /opt/lockmaxx/backend/requirements.txt paho-mqtt==2.1.0
cat > /etc/systemd/system/lockmaxx-bridge.service <<EOF
[Unit]
Description=LockMaxxing analysis bridge
After=docker.service network-online.target
[Service]
WorkingDirectory=/opt/lockmaxx/backend
ExecStart=/usr/bin/python3.12 -m bridge.service --broker localhost --port 8883 \
  --ca-cert /opt/lockmaxx/certs/ca.crt \
  --client-cert /opt/lockmaxx/certs/client.crt --client-key /opt/lockmaxx/certs/client.key \
  --authorized $AUTH --min-score 0.6
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now lockmaxx-bridge
echo "=== lockmaxx setup complete ==="

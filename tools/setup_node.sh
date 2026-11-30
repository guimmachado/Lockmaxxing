#!/bin/bash
# Provision one LockMaxxing cluster node on Amazon Linux 2023 (run as root by EC2 user-data).
#
#   setup_node.sh broker <bucket> <region> <prefix>   Mosquitto (mTLS :8883) + gateway
#   setup_node.sh worker <bucket> <region> <prefix>   one MediaPipe worker
#
# Code, model, config (cluster.env) and, for the broker only, certificates are
# fetched from s3://<bucket>/<prefix>/, uploaded by tools/clusterctl.py.
# AL2023 notes: no 'mosquitto' package (use the official container); python3.12
# is needed for numpy 2.5.x; the mosquitto container runs as uid 1883.
set -xe
exec > /var/log/lockmaxx-setup.log 2>&1

ROLE="${1:?role}"; BUCKET="${2:?bucket}"; REGION="${3:?region}"; PREFIX="${4:?prefix}"
APP=/opt/lockmaxx

dnf install -y python3.12 python3.12-pip tar gzip
mkdir -p "$APP"
aws s3 cp "s3://$BUCKET/$PREFIX/backend.tar.gz" "$APP/backend.tar.gz" --region "$REGION"
tar xzf "$APP/backend.tar.gz" -C "$APP"
aws s3 cp "s3://$BUCKET/$PREFIX/cluster.env" "$APP/cluster.env" --region "$REGION"

IMDS_TOKEN=$(curl -sX PUT http://169.254.169.254/latest/api/token -H "X-aws-ec2-metadata-token-ttl-seconds: 300")
INSTANCE_ID=$(curl -s -H "X-aws-ec2-metadata-token: $IMDS_TOKEN" http://169.254.169.254/latest/meta-data/instance-id)

if [ "$ROLE" = "broker" ]; then
  dnf install -y docker
  systemctl enable --now docker
  mkdir -p "$APP/certs"
  aws s3 cp "s3://$BUCKET/$PREFIX/certs.tar.gz" "$APP/certs.tar.gz" --region "$REGION"
  tar xzf "$APP/certs.tar.gz" -C "$APP"
  chmod 644 "$APP"/certs/*.crt
  chmod 600 "$APP"/certs/*.key
  chown -R 1883:1883 "$APP/certs"

  cat > "$APP/mosquitto.conf" <<'EOF'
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
    -v "$APP/mosquitto.conf:/mosquitto/config/mosquitto.conf:ro" \
    -v "$APP/certs:/mosquitto/certs:ro" \
    eclipse-mosquitto:2.0.18

  python3.12 -m pip install --root-user-action=ignore boto3==1.43.109 paho-mqtt==2.1.0
  # The gateway (a separate process) reads the keys as root.
  cat > /etc/systemd/system/lockmaxx-gateway.service <<EOF
[Unit]
Description=LockMaxxing gateway (MQTT <-> worker queue)
After=docker.service network-online.target
[Service]
WorkingDirectory=$APP/backend
EnvironmentFile=$APP/cluster.env
ExecStart=/usr/bin/python3.12 -m cluster.gateway --broker localhost --port 8883 \
  --ca-cert $APP/certs/ca.crt --client-cert $APP/certs/client.crt --client-key $APP/certs/client.key
Restart=always
RestartSec=3
[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable --now lockmaxx-gateway

elif [ "$ROLE" = "worker" ]; then
  # MediaPipe dlopens the GL/EGL stack even for CPU inference.
  dnf install -y mesa-libGL mesa-libEGL mesa-libGLES libglvnd-glx libglvnd-egl libglvnd-gles libglvnd-opengl
  python3.12 -m pip install --root-user-action=ignore -r "$APP/backend/requirements.txt" boto3==1.43.109
  WORKER_ID="worker-${INSTANCE_ID: -6}"
  cat > /etc/systemd/system/lockmaxx-worker.service <<EOF
[Unit]
Description=LockMaxxing worker ($WORKER_ID)
After=network-online.target
[Service]
WorkingDirectory=$APP/backend
EnvironmentFile=$APP/cluster.env
Environment=MPLCONFIGDIR=/tmp
ExecStart=/usr/bin/python3.12 -m cluster.worker --worker-id $WORKER_ID
Restart=always
RestartSec=3
[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable --now lockmaxx-worker
else
  echo "unknown role: $ROLE"; exit 1
fi
echo "=== lockmaxx $ROLE setup complete ==="

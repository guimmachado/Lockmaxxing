#!/usr/bin/env bash
# Mint a broker (server) certificate the ESP32 firmware will trust.
#
# The device verifies the broker against the CA baked into its firmware, so the
# broker cert must be signed by that CA (hardwareFirmware/ca.key) AND its SAN
# must match the exact host the device connects to (the broker URI host).
#
# Usage, from the broker/ directory (or anywhere):
#   ./gen_server_cert.sh <host>
# where <host> is the broker's IP (e.g. 10.198.76.23) or DNS name as it appears
# in the device's broker URI.
#
# Outputs certs/server.crt and certs/server.key, signed by the firmware's CA.
# ca.key is read in place from hardwareFirmware/ and never copied.
#
# Uses OpenSSL config files (not -subj/-addext) and relative paths so it is
# robust on Git Bash / MSYS, which otherwise mangles slash-prefixed arguments.
set -euo pipefail

HOST="${1:?usage: ./gen_server_cert.sh <broker-ip-or-hostname>}"
HERE="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$HERE/certs"
cd "$HERE/certs"

CAKEY="../../hardwareFirmware/ca.key"   # relative: avoids MSYS path conversion
[ -f "$CAKEY" ] || { echo "ERROR: $CAKEY not found (ask for the firmware CA key)"; exit 1; }

# Reconstruct ca.crt from the CA key if absent (same DN the firmware embeds).
if [ ! -f ca.crt ]; then
  cat > ca.cnf <<'EOF'
[req]
distinguished_name = dn
prompt = no
[dn]
C = BR
O = LockMaxxing
CN = LockMaxxing-CA
EOF
  openssl req -x509 -new -key "$CAKEY" -sha256 -days 3650 -config ca.cnf -out ca.crt
  rm -f ca.cnf
fi

# SAN: the device's connect host, plus localhost so an on-box client (the
# analysis bridge) can also validate when it connects to 127.0.0.1.
if [[ "$HOST" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  SAN="IP:$HOST,IP:127.0.0.1,DNS:localhost"
else
  SAN="DNS:$HOST,IP:127.0.0.1,DNS:localhost"
fi

cat > server.cnf <<EOF
[req]
distinguished_name = dn
req_extensions = v3
prompt = no
[dn]
C = BR
O = LockMaxxing
CN = $HOST
[v3]
subjectAltName = $SAN
EOF

openssl genrsa -out server.key 2048
openssl req -new -key server.key -config server.cnf -out server.csr
openssl x509 -req -in server.csr -CA ca.crt -CAkey "$CAKEY" -CAcreateserial -days 3650 \
  -extfile server.cnf -extensions v3 -out server.crt
rm -f server.csr server.cnf

echo "Wrote $HERE/certs/server.crt (SAN=$SAN) and server.key"
openssl verify -CAfile ca.crt server.crt

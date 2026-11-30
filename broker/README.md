# broker — MQTT broker for the ESP32 firmware

The `hardwareFirmware/` device talks to a classic MQTT broker over mutual TLS
(mTLS) on port 8883. This directory holds the broker config and the certificate
material that lets the firmware trust it. The analysis service
([backend/bridge](../backend/bridge)) connects to the same broker as a client.

## Certificates

The device verifies the broker against a CA **baked into its firmware**, so the
broker's server cert must be signed by that CA (`hardwareFirmware/ca.key`) and
issued for the broker's exact host. `gen_server_cert.sh` does this; `ca.crt` is
reconstructed from the CA key (same DN the firmware embeds). The device's own
`client.crt`/`client.key` (also in `hardwareFirmware/`) authenticate it to the
broker.

Verified so far (with the certs the friend provided):
- `client.crt` chains to the CA (`openssl verify` → OK).
- A full mTLS handshake succeeds with the device cert (`openssl s_server`/`s_client`).
- A broker server cert for `localhost` is generated in `certs/`.

```bash
cd broker
./gen_server_cert.sh localhost          # local testing (already done)
./gen_server_cert.sh <ec2-ip-or-dns>    # for the real device / cloud broker
```

**`certs/` holds private keys and is gitignored. Never commit it.** The keys the
friend pasted into `hardwareFirmware/` (`ca.key`, `client.key`) are also secret —
keep them out of version control.

## Deployed on EC2 (live)

`tools/deploy_broker.py` stands the broker up in AWS for the real device:

```bash
python tools/deploy_broker.py --authorized Victory   # deploy
python tools/check_broker.py --host <elastic-ip>     # verify end-to-end (simulated device)
python tools/deploy_broker.py --teardown             # terminate + release the IP
```

It allocates an Elastic IP, mints the server cert for it, uploads the broker +
bridge + model + certs to the bootstrap S3 bucket, and launches an Amazon Linux
2023 instance that runs `tools/setup_broker.sh`. Verified: a simulated device
sends `Victory.jpg` over mTLS and gets `aprovado`; `Pointing_Up.jpg` gets
`reprovado`.

Point the real device at `mqtts://<elastic-ip>:8883` via its portal /
`/admin/config` (no reflash). Security group opens 8883 to `0.0.0.0/0`, gated by
mTLS client certs. The instance + Elastic IP bill while running — tear down when
idle.

AL2023 notes baked into `setup_broker.sh`: no `mosquitto` package (runs the
official `eclipse-mosquitto:2.0.18` Docker container instead); default `python3`
is 3.9 so the bridge uses `python3.12` (needed for numpy 2.5.4); the cert files
are owned by uid 1883 so the container's `mosquitto` user can read the key.

## Run the broker locally instead

Needs Mosquitto 2.x installed. From `broker/`:

```bash
mosquitto -c mosquitto-tls.conf -v
```

## Full loop with no hardware

Three terminals, from the repo root (device simulated by `firmware_sim`):

```bash
# 1. broker
cd broker && mosquitto -c mosquitto-tls.conf -v

# 2. analysis service (subscriber), from backend/
python -m bridge.service --broker localhost --port 8883 \
  --ca-cert ../broker/certs/ca.crt \
  --client-cert ../hardwareFirmware/client.crt --client-key ../hardwareFirmware/client.key \
  --authorized Victory --min-score 0.6

# 3. simulated device (publisher), from backend/
python -m bridge.firmware_sim --broker localhost --port 8883 \
  --ca-cert ../broker/certs/ca.crt \
  --client-cert ../hardwareFirmware/client.crt --client-key ../hardwareFirmware/client.key \
  tests/fixtures/public/Victory.jpg
# -> result: id=... -> aprovado
```

For the real device, run the broker where the device can reach it, regenerate
the server cert for that host, and set the device's broker URI to
`mqtts://<host>:8883` via its portal / `/admin/config` (no reflash). If the
firmware was built with an HMAC secret, pass `--hmac-secret <64hex>` to the
service.

"""Shared paho-mqtt client setup (TLS/mTLS) for the bridge, gateway, and simulators."""

from __future__ import annotations

import argparse


def add_tls_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--ca-cert", default=None, help="CA that signed the broker cert (enables TLS)")
    parser.add_argument("--client-cert", default=None, help="client cert (mTLS)")
    parser.add_argument("--client-key", default=None, help="client key (mTLS)")
    parser.add_argument("--insecure", action="store_true", help="skip broker hostname check (debug only)")


def make_client(client_id: str, *, ca_cert: str | None = None, client_cert: str | None = None,
                client_key: str | None = None, insecure: bool = False):
    """A paho v2-callback client, with TLS when ``ca_cert`` is given."""
    import paho.mqtt.client as mqtt

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id, clean_session=True)
    if ca_cert:
        client.tls_set(ca_certs=ca_cert, certfile=client_cert or None, keyfile=client_key or None)
        if insecure:
            client.tls_insecure_set(True)
    return client


def client_from_args(client_id: str, args: argparse.Namespace):
    return make_client(client_id, ca_cert=args.ca_cert, client_cert=args.client_cert,
                       client_key=args.client_key, insecure=args.insecure)

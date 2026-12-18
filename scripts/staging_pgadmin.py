"""Open a foreground staging PostgreSQL tunnel without reading database credentials."""

import argparse
import ipaddress
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import oci

ROOT = Path(__file__).resolve().parents[1] / ".local-dev" / "staging-pgadmin"
HOST = "host.bastion.us-ashburn-1.oci.oraclecloud.com"


# Wait only for this create receipt; never replay an ambiguous session creation.
def wait_for_session(client, receipt):
    for _ in range(60):
        status = client.get_work_request(receipt.headers["opc-work-request-id"]).data.status
        if status == "SUCCEEDED":
            return
        if status in {"FAILED", "CANCELED"}:
            break
        time.sleep(5)
    raise SystemExit("Session not confirmed. Inspect staging Bastion sessions before retrying.")


# An ACTIVE session can precede public-key propagation at the SSH endpoint. Retry only
# the exact initial rejection on this verified session. Never recreate it or retry a
# dropped tunnel, host-key failure, port conflict or user cancellation.
def open_tunnel(command):
    denial = f"{command[-1]}: Permission denied (publickey).".encode()
    for delay in (2, 4, 8, 16, None):
        result = subprocess.run(command, stderr=subprocess.PIPE, check=False)
        if result.returncode == 0:
            return
        if result.returncode != 255 or result.stderr.splitlines()[-1:] != [denial]:
            sys.stderr.buffer.write(result.stderr)
            raise SystemExit("SSH stopped. Check the host key, local port and network.")
        if delay is None:
            raise SystemExit(
                "Bastion rejected the session key after five attempts. "
                "Check the approved network and Bastion session before reconnecting."
            )
        print(f"Waiting for Bastion SSH readiness. Retrying in {delay}s.", flush=True)
        time.sleep(delay)


# Bind the tunnel and cleanup to the exact new public key, private endpoint and Bastion.
def forward(client, bastion, endpoint, key):
    public = key.with_suffix(".pub").read_text().strip()
    models = oci.bastion.models
    request = models.CreateSessionDetails(
        display_name="otm-staging-pgadmin",
        bastion_id=bastion.id,
        session_ttl_in_seconds=1800,
        key_details=models.PublicKeyDetails(public_key_content=public),
        target_resource_details=models.CreatePortForwardingSessionTargetResourceDetails(
            session_type="PORT_FORWARDING",
            target_resource_private_ip_address=endpoint.ip_address,
            target_resource_port=5432,
        ),
    )
    receipt = client.create_session(request)
    session_id = receipt.data.id
    if not session_id or receipt.data.bastion_id != bastion.id:
        raise SystemExit("Check the staging Bastion: unexpected session receipt.")
    try:
        wait_for_session(client, receipt)
        session = client.get_session(session_id).data
        target = session.target_resource_details
        if (
            session.id != session_id
            or session.lifecycle_state != "ACTIVE"
            or session.bastion_id != bastion.id
            or session.key_details.public_key_content.strip() != public
            or target.target_resource_private_ip_address != endpoint.ip_address
            or target.target_resource_port != 5432
            or HOST not in str(session.ssh_metadata)
        ):
            raise SystemExit("Unexpected session binding. Inspect the staging Bastion.")
        open_tunnel(
            [
                "ssh",
                "-F",
                "/dev/null",
                "-NT",
                "-o",
                "IdentitiesOnly=yes",
                "-o",
                "ExitOnForwardFailure=yes",
                "-o",
                "StrictHostKeyChecking=ask",
                "-o",
                f"UserKnownHostsFile={ROOT / 'known_hosts'}",
                "-i",
                str(key),
                "-L",
                f"127.0.0.1:15432:{endpoint.ip_address}:5432",
                f"{session.id}@{HOST}",
            ],
        )
    finally:
        client.delete_session(session_id)


# Mirror SSH's loopback bind so a recently closed connection does not block a new
# tunnel. Never use SO_REUSEPORT or displace an existing listener.
def check_listener(port):
    with socket.socket() as probe:
        try:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", port))
            probe.listen(1)
        except OSError:
            raise SystemExit(f"Port {port} unavailable. Check for an existing tunnel.") from None


# Require a named browser session and an operator-supplied compartment, never default auth.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--compartment", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    check_listener(15432)
    config = oci.config.from_file(profile_name=args.profile)
    config["region"] = "us-ashburn-1"
    signer = oci.auth.signers.SecurityTokenSigner(
        Path(config["security_token_file"]).expanduser().read_text().strip(),
        oci.signer.load_private_key_from_file(config["key_file"]),
    )
    options = {"signer": signer, "retry_strategy": oci.retry.NoneRetryStrategy()}
    pg = oci.psql.PostgresqlClient(config, **options)
    client = oci.bastion.BastionClient(config, **options)
    (db,) = (
        row
        for row in oci.pagination.list_call_get_all_results(
            pg.list_db_systems, compartment_id=args.compartment
        ).data
        if row.display_name == "otm-staging" and row.lifecycle_state == "ACTIVE"
    )
    (bastion,) = (
        row
        for row in oci.pagination.list_call_get_all_results(
            client.list_bastions, compartment_id=args.compartment
        ).data
        if row.name == "otm-staging-database" and row.lifecycle_state == "ACTIVE"
    )
    info = pg.get_connection_details(db.id).data
    endpoint = info.primary_db_endpoint
    if (
        not ipaddress.IPv4Address(endpoint.ip_address).is_private
        or endpoint.port != 5432
        or not re.fullmatch(r"[a-zA-Z0-9.-]+", endpoint.fqdn)
        or "BEGIN CERTIFICATE" not in info.ca_certificate
    ):
        raise SystemExit("Unexpected staging database connection details.")
    ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
        key = Path(tmp) / "session"
        subprocess.run(
            [
                "ssh-keygen",
                "-q",
                "-t",
                "rsa",
                "-b",
                "3072",
                "-C",
                "",
                "-N",
                "",
                "-f",
                str(key),
            ],
            check=True,
        )
        ca = ROOT / "postgres-ca.pem"
        key.with_name("ca").write_text(info.ca_certificate)
        key.with_name("ca").replace(ca)
        print(
            f"Host: {endpoint.fqdn}\nRoot certificate: {ca}\nOpening 127.0.0.1:15432 …",
            flush=True,
        )
        forward(client, bastion, endpoint, key)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except oci.exceptions.ServiceError as exc:
        sys.exit(f"OCI {exc.status} {exc.code}. Check session, permissions and Bastion status.")
    except Exception as exc:  # noqa: BLE001 - redact SDK and subprocess details
        sys.exit(f"{type(exc).__name__}: check profile, staging resources and session status.")

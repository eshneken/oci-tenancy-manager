"""Extract only the staging qualification coordinates from protected infrastructure outputs."""

import json
import sys
from pathlib import Path

import yaml
from staging_ingress import require, service


# Match the staging CA and endpoint without importing any kubeconfig user credentials.
def handoff(outputs, config):
    cluster = outputs["cluster"]["value"]
    ingress = outputs["ingress"]["value"]
    network = outputs["network"]["value"]
    require(
        all(v["environment"] == "staging" for v in [cluster, ingress, network]),
        "environment",
    )
    require(
        cluster["compartment_ocid"] == ingress["compartment_ocid"] == network["compartment_ocid"],
        "compartment",
    )
    endpoint = "https://" + cluster["endpoints"][0]["public_endpoint"]
    (entry,) = [i["cluster"] for i in config["clusters"] if i["cluster"]["server"] == endpoint]
    annotations = ingress["service"]["metadata"]["annotations"]
    binding = {
        "compartment": cluster["compartment_ocid"],
        "cluster": cluster["id"],
        "deployment_nsg": cluster["deployment_nsg_id"],
        "endpoint": endpoint,
        "ca": entry["certificate-authority-data"],
        "private_ip": annotations["oci.oraclecloud.com/reserved-private-ips"],
        "subnet": network["subnets"]["flb"]["id"],
        "flb_nsg": annotations["oci.oraclecloud.com/oci-network-security-groups"],
        "service": ingress["service"],
        "hostname": ingress["hostname"],
    }
    service(binding, cluster["compartment_ocid"])
    return binding


# Output is intended exclusively for a direct pipe into the staging environment secret setter.
if __name__ == "__main__":
    if sys.stdout.isatty() or len(sys.argv) != 2:
        raise SystemExit("Pipe Terraform outputs through this command into a private file.")
    try:
        value = handoff(json.load(sys.stdin), yaml.safe_load(Path(sys.argv[1]).read_text()))
    except Exception:
        raise SystemExit("Staging handoff validation failed.") from None
    print(json.dumps(value, separators=(",", ":")))

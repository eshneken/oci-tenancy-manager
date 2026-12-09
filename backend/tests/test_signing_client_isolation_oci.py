"""Offline real-SDK proof that candidate clients cannot retain the previous key or sessions."""

import base64
import json
import re
from types import SimpleNamespace
from urllib.parse import urlsplit

import oci
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from oci._vendor.requests import Response
from oci._vendor.requests.adapters import HTTPAdapter
from pydantic import SecretStr
from test_signing_key_rotation import rotation_case

from otm.providers.onboarding_access_oci import public_fingerprint
from otm.providers.onboarding_identity_oci import ChildIdentityScope
from otm.providers.signing_key_rotation import SigningKeyMaterial
from otm.tenancies.bootstrap_oci import generate_bootstrap_material
from otm.tenancies.credential_runtime_oci import OciCredentialRuntime


# Exercise real SDK signing and client/session construction, replacing only network egress.
def test_candidate_clients_have_fresh_sessions_and_sign_with_the_new_private_key(monkeypatch):
    monkeypatch.setenv("OCI_HEADER_PARSING_ERROR_MAX_RETRIES", "0")
    c = rotation_case()
    scope = ChildIdentityScope(
        parent_tenancy_ocid="ocid1.tenancy.oc1..syntheticparent",
        tenancy_ocid=c.a.tenancy_ocid,
        domain_ocid=c.a.domain_ocid,
    )
    endpoint = "https://idcs-" + "a" * 32 + ".identity.oraclecloud.com"
    sent = []

    # Requests prepares and signs each real SDK request before this synthetic adapter returns data.
    def offline_send(adapter, request, **kwargs):
        sent.append(request)
        assert request.method == "GET"
        value = (
            dict(
                id=scope.domain_ocid,
                compartmentId=scope.tenancy_ocid,
                lifecycleState="ACTIVE",
                url=endpoint,
            )
            if "/domains/" in request.url
            else dict(id="b" * 32)
        )
        response = Response()
        response.request, response.url, response.status_code = request, request.url, 200
        response.headers.update({"Content-Type": "application/json", "opc-request-id": "synthetic"})
        response._content = json.dumps(value).encode()
        return response

    monkeypatch.setattr(HTTPAdapter, "send", offline_send)
    proof = SimpleNamespace(
        signer=SimpleNamespace(
            child=SimpleNamespace(requested_home_region="us-phoenix-1"),
            subject=SimpleNamespace(scope=scope),
        )
    )
    # Client composition itself needs only selected material and provenance; no database is opened.
    runtime = OciCredentialRuntime.__new__(OciCredentialRuntime)
    runtime.oracle_mail = lambda: None
    materials = []
    for generation, template in ((1, c.version), (2, c.candidate)):
        pair = generate_bootstrap_material()
        version = template.model_copy(
            update={"generation": generation, "fingerprint": public_fingerprint(pair.public_pem)}
        )
        materials.append(SigningKeyMaterial(version, pair.private_pem, SecretStr(pair.public_pem)))
    clients = []
    for material in (materials[0], materials[1], materials[1]):
        writer = runtime.clients(
            material,
            proof,
            read_guard=lambda: None,
            candidate_auth_pending=material is materials[1],
        )
        assert (
            writer.client.get_user("b" * 32, retry_strategy=oci.retry.NoneRetryStrategy()).data.id
            == "b" * 32
        )
        clients.append(writer)
    assert len(sent) == 6
    identities, domains = [w.identity for w in clients], [w.client for w in clients]
    assert len({id(value) for value in identities + domains}) == 6
    assert len({id(value.base_client.session) for value in identities + domains}) == 6
    assert (
        len(
            {
                id(value.base_client.session.get_adapter(value.base_client.endpoint))
                for value in identities + domains
            }
        )
        == 6
    )
    assert len({id(value.base_client.signer) for value in identities}) == 3
    for index, (writer, material) in enumerate(
        zip(clients, (materials[0], materials[1], materials[1]), strict=True)
    ):
        assert writer.identity.base_client.signer is writer.client.base_client.signer
        assert "identity.us-phoenix-1." in writer.identity.base_client.endpoint
        assert writer.client.base_client.endpoint == endpoint
        expected_key = "/".join((c.a.tenancy_ocid, c.a.provider_ocid, material.version.fingerprint))
        public = serialization.load_pem_public_key(material.public_pem.get_secret_value().encode())
        for request in sent[index * 2 : index * 2 + 2]:
            fields = dict(re.findall(r'(\w+)="([^"]*)"', request.headers["authorization"]))
            assert fields["keyId"] == expected_key
            parts = []
            for header in fields["headers"].split():
                value = (
                    request.method.lower() + " " + request.path_url
                    if header == "(request-target)"
                    else request.headers.get(
                        header, urlsplit(request.url).netloc if header == "host" else ""
                    )
                )
                parts.append(header + ": " + value)
            public.verify(
                base64.b64decode(fields["signature"]),
                "\n".join(parts).encode(),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )

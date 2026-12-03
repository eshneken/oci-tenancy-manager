"""Bind permanent child authentication to existing receipts and immutable audit events."""

import json

from sqlalchemy import select, update

from otm.operations.contracts import canonical_hash
from otm.providers.onboarding_access_oci import canonical_public
from otm.providers.onboarding_signer_oci import (
    ChildSignerCandidate,
    ChildSignerProof,
    require_key_lifetime,
    require_permanent_writer,
)
from otm.providers.read_backoff_oci import retry_read
from otm.storage.tables import audit_event, operation
from otm.tenancies.setup_oci import ChildSetupBlocked
from otm.tenancies.setup_oci_policy import approved_context
from otm.tenancies.signer_oci_contracts import OciSignerEvidence


# Read-only authentication needs no mutation journal: existing receipts and audit own its bindings.
class OciAutomationSigner:
    # Share the existing authority, locks and exact child setup receipt authentication.
    def __init__(self, kernel):
        self.kernel, self.authority = kernel, kernel.authority
        self.engine, self.workspace = kernel.engine, kernel.workspace

    # Rebuild every selection from authenticated receipts, exact custody and current human approval.
    def selection(self, connection, row):
        receipts, plans = {}, {}
        for key in (
            "user:automation",
            "access:automation:group",
            "access:automation:role",
            "access:automation:key",
        ):
            step = self.kernel._step(connection, row["id"], "oci:" + key)
            if step is None or step["state"] != "verified" or step["effect_knowledge"] != "known":
                raise ChildSetupBlocked("OCI_AUTOMATION_NOT_VERIFIED")
            evidence = self.kernel.evidence(connection, step)
            if evidence.safe_code != "OCI_SETUP_VERIFIED":
                raise ChildSetupBlocked("OCI_AUTOMATION_NOT_VERIFIED")
            intent = self.kernel.authorize(connection, row, evidence.plan, writing=False)
            receipts[key], plans[key] = evidence.receipt, evidence.plan
        approval, handoff = approved_context(connection, self.workspace, row, intent)
        prepared = self.kernel.automation_preparation(connection, row["id"])
        candidate = ChildSignerCandidate(
            child=handoff.child,
            subject=receipts["user:automation"],
            request=plans["access:automation:key"].inputs.request,
            credential=prepared.reference,
            material_digest=prepared.preparation.material_digest,
            material_created_at=prepared.preparation.material_created_at,
            public_key=prepared.preparation.public_key.public_pem,
            **{kind: receipts["access:automation:" + kind] for kind in ("group", "role", "key")},
        )
        if (
            candidate.subject.user_ocid
            in {handoff.bootstrap_user_ocid, handoff.activation_user_ocid}
            or candidate.subject.scim_id in {handoff.bootstrap_scim_id, handoff.activation_scim_id}
            or canonical_public(candidate.public_key) == canonical_public(handoff.public_key)
        ):
            raise ChildSetupBlocked("OCI_AUTOMATION_TEMPORARY_IDENTITY")
        return candidate, canonical_hash(approval.model_dump(mode="json"))

    # The trusted internal probe runs outside SQL. Publish only if its revision and approval remain
    # current. Reconciliation only refreshes an already proven signer in a held setup phase;
    # it leaves operation state and unknown effects intact and does not resume a write.
    def run(self, identifier, *, inspect, reconcile=False):
        with self.engine.begin() as connection:
            row = dict(self.authority._locked(connection, identifier))
            candidate, approval_hash = self.selection(connection, row)
            resuming = (
                reconcile
                and row["state"] in {"running", "needs_attention"}
                and row.get("wait_reason") == "oci_setup"
                and (
                    row["stage"].startswith("oci:")
                    or row["stage"] == "Prepare OCI permanent credential"
                )
            )
            if resuming:
                if (
                    row["stage"] == "oci:access:automation:key"
                    and row["effect_knowledge"] == "known"
                ):
                    require_key_lifetime(candidate, self.authority.clock())
                else:
                    # A failed read can supersede success for writes, but cannot prevent a new
                    # read-only authentication probe over the same independently verified candidate.
                    self.require(connection, row, historical=True)
            elif row["state"] != "queued" or row["effect_knowledge"] == "unknown":
                raise ChildSetupBlocked("OCI_SIGNER_NOT_DISPATCHABLE")
            started = self.authority.clock()
        digest = canonical_hash(candidate.model_dump(mode="json"))
        proof, users = None, None

        # Delayed reads may access Vault only while the exact authority and selection are current.
        def inspect_current():
            with self.engine.begin() as connection:
                current = self.authority._locked(connection, identifier)
                selected, approved = self.selection(connection, current)
                if (
                    current["revision"] != row["revision"]
                    or current["state"] != row["state"]
                    or current["effect_knowledge"] != row["effect_knowledge"]
                    or current["current_intent_event_id"] != row["current_intent_event_id"]
                    or selected != candidate
                    or approved != approval_hash
                ):
                    raise ValueError("OCI_SIGNER_RESULT_CHANGED")

        try:
            proof, users = retry_read(lambda: inspect(candidate), guard=inspect_current)
            proof = ChildSignerProof.model_validate(proof)
            require_permanent_writer(candidate, users)
            if (
                proof.candidate_hash != digest
                or not started <= proof.checked_at <= self.authority.clock()
            ):
                raise ValueError("OCI_SIGNER_RESULT_CHANGED")
        except Exception:
            proof, users = None, None
        with self.engine.begin() as connection:
            current = self.authority._locked(connection, identifier)
            selected, approved = self.selection(connection, current)
            if (
                current["revision"] != row["revision"]
                or current["current_intent_event_id"] != row["current_intent_event_id"]
                or current["state"] != row["state"]
                or current["effect_knowledge"] != row["effect_knowledge"]
                or selected != candidate
                or approved != approval_hash
            ):
                raise ChildSetupBlocked("OCI_SIGNER_ATTEMPT_CHANGED")
            evidence = OciSignerEvidence(
                safe_code="OCI_AUTOMATION_VERIFIED" if proof else "OCI_AUTOMATION_UNVERIFIED",
                operation_id=identifier,
                intent_event_id=current["current_intent_event_id"],
                operation_revision=current["revision"] + 1,
                approval_hash=approval_hash,
                candidate_hash=digest,
                proof=proof,
            )
            self.authority._audit(connection, current, evidence)
            # Revision ordering makes the latest failure authoritative even if clocks coincide.
            connection.execute(
                update(operation)
                .where(operation.c.workspace_id == self.workspace, operation.c.id == identifier)
                .values(revision=current["revision"] + 1, updated_at=self.authority.clock())
            )
        if proof is None:
            raise ChildSetupBlocked("OCI_AUTOMATION_UNVERIFIED")
        return users

    # Authenticate the newest result for this intent; old success cannot mask a later failure.
    def require(self, connection, row, *, historical=False):
        candidate, approval_hash = self.selection(connection, row)
        require_key_lifetime(candidate, self.authority.clock())
        event = (
            connection.execute(
                select(audit_event)
                .where(
                    audit_event.c.workspace_id == self.workspace,
                    audit_event.c.operation_id == row["id"],
                    audit_event.c.kind == "onboarding_outcome",
                    audit_event.c.contract_version == "oci-signer-1",
                    *(
                        [audit_event.c.data["safe_code"].astext == "OCI_AUTOMATION_VERIFIED"]
                        if historical
                        else []
                    ),
                    audit_event.c.data["intent_event_id"].astext
                    == str(row["current_intent_event_id"]),
                )
                .order_by(
                    audit_event.c.data["operation_revision"]
                    .astext.cast(operation.c.revision.type)
                    .desc(),
                    audit_event.c.at.desc(),
                    audit_event.c.id.desc(),
                )
                .limit(1)
            )
            .mappings()
            .one_or_none()
        )
        if event is None:
            raise ChildSetupBlocked("OCI_AUTOMATION_NOT_VERIFIED")
        evidence = OciSignerEvidence.model_validate_json(json.dumps(event["data"]))
        if (
            canonical_hash(event["data"]) != event["data_hash"]
            or event["actor_subject"] != "otm-worker:oci-onboarding"
            or event["actor_snapshot"] != {"kind": "worker", "subject": "oci-onboarding"}
            or evidence.operation_id != row["id"]
            or evidence.intent_event_id != row["current_intent_event_id"]
            or evidence.operation_revision > row["revision"]
            or evidence.approval_hash != approval_hash
            or evidence.candidate_hash != canonical_hash(candidate.model_dump(mode="json"))
            or evidence.safe_code != "OCI_AUTOMATION_VERIFIED"
            or evidence.proof.checked_at > self.authority.clock()
        ):
            raise ChildSetupBlocked("OCI_AUTOMATION_NOT_VERIFIED")
        return evidence

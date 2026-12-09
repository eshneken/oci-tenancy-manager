"""Resumable replacement with durable checkpoints around provider calls and no secret data."""

from datetime import timedelta
from typing import Literal

from pydantic import Field, model_validator

from otm.contracts import Contract, UtcInstant
from otm.providers.automation_keys import AutomationKeyFacts
from otm.providers.signing_key_rotation import (
    ManagedSigningKey,
    SigningKeyMutation,
    SigningKeyReplacement,
    SigningKeyVersion,
    inventory_matches,
    qualified_signer,
    retired_inventory,
)


# One operation retains the old retirement obligation even after its current pointer changes.
class SigningRotationState(Contract):
    old: ManagedSigningKey
    phase: Literal["stage", "upload", "verify", "activate", "retire", "complete"] = "stage"
    candidate: SigningKeyVersion | None = None
    uploaded: ManagedSigningKey | None = None
    # Commit before custody egress; resumed attempts may discover an exact version but never stage.
    stage_dispatched: bool = False
    upload_dispatched: bool = False
    retire_dispatched: bool = False
    # Fence the one Vault CURRENT update; interrupted activation may only reconcile its pointer.
    promote_dispatched: bool = False
    # Keep one version-deletion dispatch tied to the previous verified rotation receipt.
    vault_cleanup_dispatched: bool = Field(default=False, exclude_if=lambda value: not value)
    # Metadata-only disposition cannot change the result of a verified signing-key rotation.
    vault_cleanup_result: Literal["scheduled", "unverified"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # One operation-wide budget survives process restart and all native duplicate deliveries.
    propagation_attempts: int = Field(default=0, ge=0, le=6)
    # UTC queue eligibility is sealed with the unchanged immutable rotation/write receipts.
    propagation_not_before: UtcInstant | None = None

    # Persisted phase data cannot invent a different candidate or lose the managed old identity.
    @model_validator(mode="after")
    def coherent(self):
        if (self.phase != "stage" and self.candidate is None) or (
            self.phase in {"verify", "activate", "retire", "complete"} and self.uploaded is None
        ):
            raise ValueError("SIGNING_ROTATION_STATE_INVALID")
        if (
            self.vault_cleanup_dispatched or self.vault_cleanup_result
        ) and self.phase != "complete":
            raise ValueError("SIGNING_ROTATION_STATE_INVALID")
        if self.uploaded is not None and self.uploaded.version != self.candidate:
            raise ValueError("SIGNING_ROTATION_STATE_INVALID")
        return self


# Fixed diagnostics carry no provider exceptions, secret references or private material.
class SigningRotationBlocked(ValueError):
    # Callers persist this allowlisted state with the unchanged owning operation and reservation.
    def __init__(self, code):
        super().__init__(code)
        self.code = code


# The durable host supplies checkpoint/CAS callbacks; this engine never opens a DB transaction.
class SigningKeyRotationEngine:
    # Explicit custody/provider composition forbids automatic old-key or recovery-user fallback.
    def __init__(
        self,
        custody,
        provider,
        clock,
        *,
        load_rotation_material=None,
        settle_rotation_inventory=None,
        promote_rotation=None,
        pause_candidate_auth=False,
    ):
        self.custody, self.provider, self.clock = custody, provider, clock
        self.load_rotation_material = load_rotation_material
        self.settle_rotation_inventory = settle_rotation_inventory
        self.promote_rotation = promote_rotation
        self.pause_candidate_auth = pause_candidate_auth

    # The OCI host can fence exact-version reads without changing simulated custody behavior.
    def material(self, version, context):
        if self.load_rotation_material is not None:
            return self.load_rotation_material(version, context)
        return self.custody.material(version)

    # Checkpoint callback must commit before returning; false means dispatch authority was lost.
    def save(self, state, checkpoint):
        state = SigningRotationState.model_validate(state)
        if not checkpoint(state):
            raise SigningRotationBlocked("SIGNING_KEY_CONTEXT_CHANGED")
        return state

    # Revalidate exact candidate scope after every restart, not merely after its initial creation.
    def replacement(self, state, context):
        if state.candidate is None:
            raise SigningRotationBlocked("SIGNING_KEY_CANDIDATE_UNAVAILABLE")
        return SigningKeyReplacement(context=context, old=state.old, candidate=state.candidate)

    # Complete independent subject coverage is required before interpreting any inventory row.
    def inventory(self, material, context):
        facts = AutomationKeyFacts.model_validate(self.provider.inventory(material, context))
        if not inventory_matches(facts, material.version.target):
            raise SigningRotationBlocked("SIGNING_KEY_INVENTORY_UNAVAILABLE")
        return facts

    # Unknown slots introduced during any rotation phase remain untouched and block completion.
    def rotation_inventory(self, material, context, state, *, settle=None):
        if settle is None or self.settle_rotation_inventory is None:
            facts = self.inventory(material, context)
        else:
            facts = AutomationKeyFacts.model_validate(
                self.settle_rotation_inventory(
                    material, context, self.replacement(state, context), settle
                )
            )
            if not inventory_matches(facts, material.version.target):
                raise SigningRotationBlocked("SIGNING_KEY_INVENTORY_UNAVAILABLE")
        expected = {state.old.version.fingerprint, state.candidate.fingerprint}
        if any(key.fingerprint not in expected for key in facts.keys) or len(facts.keys) > 2:
            raise SigningRotationBlocked("SIGNING_KEY_SLOT_REVIEW")
        return facts

    # Probe the exact private version only; public listing cannot establish signer readiness.
    def probe(self, version, context):
        material = self.material(version, context)
        if material.version != version:
            raise SigningRotationBlocked("SIGNING_KEY_CUSTODY_CHANGED")
        started = self.clock()
        observed = self.provider.probe(material, context)
        if not qualified_signer(observed, version, context, started, self.clock()):
            raise SigningRotationBlocked("SIGNING_KEY_PROBE_FAILED")
        return material

    # The confirmed CURRENT candidate signs one exact deletion and positive inventory readback.
    # A persisted dispatch permits readback only, even after a lost delete acknowledgement.
    def retirement(self, state, context, checkpoint):
        replacement = self.replacement(state, context)
        candidate = self.material(state.candidate, context)
        if candidate.version != state.candidate:
            raise SigningRotationBlocked("SIGNING_KEY_CUSTODY_CHANGED")
        if not state.retire_dispatched:
            if self.settle_rotation_inventory is not None:
                # The earlier proof hits a different endpoint. Establish that native key
                # inventory accepts the candidate before committing a one-send delete fence.
                before = self.rotation_inventory(
                    candidate, context, state, settle="retire_preflight"
                )
                if retired_inventory(before, replacement, self.clock()):
                    return self.save(state.model_copy(update={"phase": "complete"}), checkpoint)
                expected = {
                    replacement.old.provider_key_id: replacement.old.version.fingerprint,
                    state.uploaded.provider_key_id: state.uploaded.version.fingerprint,
                }
                if (
                    len(before.keys) != 2
                    or {
                        key.provider_key_id: key.fingerprint
                        for key in before.keys
                        if key.state == "active"
                    }
                    != expected
                    or len(expected) != 2
                ):
                    raise SigningRotationBlocked("SIGNING_KEY_RETIREMENT_UNVERIFIED")
            state = self.save(state.model_copy(update={"retire_dispatched": True}), checkpoint)
            result = SigningKeyMutation.model_validate(
                self.provider.retire(state.old, candidate, context)
            )
            if result.effect == "none":
                # The adapter attests it never entered the SDK mutation. Unknown stays fenced.
                self.save(state.model_copy(update={"retire_dispatched": False}), checkpoint)
                raise SigningRotationBlocked("SIGNING_KEY_RETIREMENT_UNVERIFIED")
        facts = self.rotation_inventory(candidate, context, state, settle="retire")
        if not retired_inventory(facts, replacement, self.clock()):
            raise SigningRotationBlocked("SIGNING_KEY_RETIREMENT_UNVERIFIED")
        return self.save(state.model_copy(update={"phase": "complete"}), checkpoint)

    # One state transition is replayable; the host decides bounded scheduling and human resumption.
    def step(self, state, context, checkpoint, activate):
        state = SigningRotationState.model_validate(state)
        if context.workspace_id != state.old.version.target.workspace_id:
            raise SigningRotationBlocked("SIGNING_KEY_CONTEXT_CHANGED")
        if state.phase == "complete":
            return state
        if state.phase == "stage":
            if state.stage_dispatched:
                reconcile = getattr(self.custody, "reconcile_stage", None)
                candidate = reconcile(state.old, context) if reconcile is not None else None
                if candidate is None:
                    raise SigningRotationBlocked("SIGNING_KEY_CANDIDATE_UNAVAILABLE")
            else:
                state = self.save(state.model_copy(update={"stage_dispatched": True}), checkpoint)
                candidate = self.custody.stage(state.old, context)
            SigningKeyReplacement(context=context, old=state.old, candidate=candidate)
            if candidate.material_created_at > self.clock():
                raise SigningRotationBlocked("SIGNING_KEY_CANDIDATE_UNAVAILABLE")
            return self.save(
                state.model_copy(update={"phase": "upload", "candidate": candidate}), checkpoint
            )
        self.replacement(state, context)
        if state.phase == "upload":
            return self.upload(state, context, checkpoint)
        if state.phase == "verify":
            started = self.clock()
            self.probe(state.candidate, context)
            # Keep the successful proof in this attempt; no queue hop repeats its OCI reads.
            state = self.save(state.model_copy(update={"phase": "activate"}), checkpoint)
            return self.activation(
                state,
                context,
                checkpoint,
                activate,
                proof_expires_at=started + timedelta(seconds=30),
            )
        if state.phase == "activate":
            return self.activation(state, context, checkpoint, activate)
        return self.retirement(state, context, checkpoint)

    # A fresh proof is required only before the first promotion send, never pointer reconciliation.
    def activation(self, state, context, checkpoint, activate, *, proof_expires_at=None):
        if self.promote_rotation is not None and state.promote_dispatched:
            # A fenced write reconciles only CURRENT; the earlier proof is not renewed.
            self.promote_rotation(self.replacement(state, context), reconcile_only=True)
        else:
            if proof_expires_at is None:
                started = self.clock()
                self.probe(state.candidate, context)
                proof_expires_at = started + timedelta(seconds=30)
            if self.promote_rotation is not None:
                state = self.save(state.model_copy(update={"promote_dispatched": True}), checkpoint)
                # The provider confirms the exact pointer before database activation/retirement.
                self.promote_rotation(
                    self.replacement(state, context),
                    reconcile_only=False,
                    proof_expires_at=proof_expires_at,
                )
        next_state = state.model_copy(update={"phase": "retire"})
        # The host atomically publishes the new head and retiring phase while retaining old due.
        if not activate(next_state):
            raise SigningRotationBlocked("SIGNING_KEY_CONTEXT_CHANGED")
        return next_state

    # Reconcile the persisted fingerprint first; an uncertain dispatch never creates another pair.
    def upload(self, state, context, checkpoint):
        old = self.material(state.old.version, context)
        if old.version != state.old.version:
            raise SigningRotationBlocked("SIGNING_KEY_CUSTODY_CHANGED")
        facts = self.rotation_inventory(
            old, context, state, settle="upload" if state.upload_dispatched else None
        )
        match = next(
            (key for key in facts.keys if key.fingerprint == state.candidate.fingerprint), None
        )
        if match is not None:
            if (
                match.state != "active"
                or match.created_at is None
                or not (state.candidate.material_created_at <= match.created_at <= self.clock())
            ):
                raise SigningRotationBlocked("SIGNING_KEY_UPLOAD_UNRECONCILED")
            uploaded = ManagedSigningKey(
                version=state.candidate,
                provider_key_id=match.provider_key_id,
                uploaded_at=match.created_at,
            )
            updates = {"phase": "verify", "uploaded": uploaded}
            if self.pause_candidate_auth:
                # Start the 300-second minimum after independent upload readback.
                updates["propagation_not_before"] = self.clock() + timedelta(seconds=300)
            return self.save(state.model_copy(update=updates), checkpoint)
        if state.upload_dispatched:
            raise SigningRotationBlocked("SIGNING_KEY_UPLOAD_UNRECONCILED")
        original = next(
            (key for key in facts.keys if key.provider_key_id == state.old.provider_key_id), None
        )
        if (
            original is None
            or original.fingerprint != state.old.version.fingerprint
            or original.state != "active"
        ):
            raise SigningRotationBlocked("SIGNING_KEY_CURRENT_UNVERIFIED")
        material = self.material(state.candidate, context)
        if material.version != state.candidate:
            raise SigningRotationBlocked("SIGNING_KEY_CUSTODY_CHANGED")
        # This dispatch fence survives death after the provider accepted the upload.
        state = self.save(state.model_copy(update={"upload_dispatched": True}), checkpoint)
        mutation = SigningKeyMutation.model_validate(self.provider.upload(material, old, context))
        if mutation.effect == "none":
            state = self.save(state.model_copy(update={"upload_dispatched": False}), checkpoint)
            raise SigningRotationBlocked("SIGNING_KEY_UPLOAD_UNRECONCILED")
        # The next transition reads independent provider facts; mutation success alone is not proof.
        return state

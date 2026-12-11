"""Observe exact Default-domain identities and positively recognized OCI policy scopes."""

import re
from time import monotonic

import oci

from otm.operations.contracts import canonical_hash
from otm.providers.onboarding_identity_oci import USER_EXTENSION
from otm.providers.read_backoff_oci import retry_refresh_read
from otm.providers.shared_compartments_oci import child_compartments
from otm.tenancies.import_contracts import (
    ExistingAccessInventory,
    ExistingIdentity,
    ExistingScope,
    import_hash,
)

# Only unambiguous grants establish selectable resource scope. Other statements remain in the hash.
_GRANT = re.compile(
    r"allow group (?P<group>[A-Za-z0-9_.-]+) to (?:inspect|read|use|manage) "
    r"[A-Za-z0-9_-]+ in (?P<scope>tenancy|compartment(?: id)? [A-Za-z0-9_.:-]+)",
    re.IGNORECASE,
)
_PRINCIPAL = re.compile(r"\ballow group (?P<group>[A-Za-z0-9_.-]+)\b", re.IGNORECASE)
_ADMIN = re.compile(
    r"allow group (?:Default/)?Administrators to manage all-resources in tenancy", re.IGNORECASE
)


# Each page has one retry owner and positive completion is required for the observed inventory.
def _pages(call, target, guard):
    token, seen, values = None, set(), []
    for _ in range(8):
        # Keep the already successful prefix when a later OCI page is throttled.
        def get_page(token=token):
            return call(target, page=token, limit=100, retry_strategy=oci.retry.NoneRetryStrategy())

        response = retry_refresh_read(get_page, guard)
        values.extend(response.data)
        token = response.headers.get("opc-next-page")
        if not token:
            return values
        if token in seen:
            break
        seen.add(token)
    raise ValueError("IMPORT_INVENTORY_UNVERIFIED")


# SCIM list reads return effective group and role projections without a call per user.
def _scim_users(client, guard, *, include_names=False):
    offset, total, seen, users = 1, None, set(), []
    for _ in range(5):
        # Request the full User extension. OCI omits effective roles for the nested projection.
        def page(offset=offset):
            return client.list_users(
                start_index=offset,
                count=50,
                attributes="id,ocid,userName,active,tenancyOcid,domainOcid,deleteInProgress,emails,groups,"
                + ("name," if include_names else "")
                + USER_EXTENSION,
                retry_strategy=oci.retry.NoneRetryStrategy(),
            ).data

        response = retry_refresh_read(page, guard)
        current, records = response.total_results, response.resources or []
        if (
            type(current) is not int
            or not 0 <= current <= 200
            or total not in (None, current)
            or (records and response.start_index != offset)
        ):
            break
        total = current
        for user in records:
            if not user.id or user.id in seen:
                raise ValueError("IMPORT_INVENTORY_UNVERIFIED")
            seen.add(user.id)
            users.append(user)
        if len(users) == total:
            return users
        if not records or len(users) > total:
            break
        offset += len(records)
    raise ValueError("IMPORT_INVENTORY_UNVERIFIED")


# Match only known group principals and exact root or compartment IDs or unique compartment names.
def _access_for_user(user, proof, statements, scopes, scope_names, reviewed_hash):
    groups = user.groups or []
    extension = user.urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user
    roles = extension.app_roles or [] if extension is not None else []
    group_names = {group.display.casefold() for group in groups if group.display}
    bounds, relevant, without_baseline = {}, set(), set()
    root = proof.scope.tenancy_ocid
    builtin = proof.administrator_targets
    full_root = False
    for attachment, statement, is_baseline in statements:
        clean = " ".join(statement.split())
        # Only simple Default-domain group names establish scope; ambiguous statements stay hashed.
        normalized = re.sub(r"^allow group Default/", "allow group ", clean, flags=re.I)
        principal = _PRINCIPAL.match(normalized)
        if (
            not principal
            or principal["group"].casefold() in group_names
            or "group id " in normalized.casefold()
        ):
            relevant.add((attachment, clean))
            if not is_baseline:
                without_baseline.add((attachment, clean))
        if attachment == root and _ADMIN.fullmatch(clean):
            full_root = True
        parsed = _GRANT.fullmatch(normalized)
        if not parsed or parsed["group"].casefold() not in group_names:
            continue
        condition = parsed["scope"]
        if condition.casefold() == "tenancy":
            scope = root if attachment == root else None
        elif condition.casefold().startswith("compartment id "):
            scope = condition.split()[-1]
        else:
            candidates = scope_names.get(condition.split()[-1].casefold(), ())
            scope = candidates[0] if len(candidates) == 1 and attachment == root else None
        if scope in scopes and attachment in {root, scope}:
            bounds[scope] = scopes[scope]
    administrator = (
        full_root
        and any(group.value == builtin.group_id for group in groups)
        and any(
            role.value == builtin.role_id and role.admin_role is True and role.app_id == "IDCSAppId"
            for role in roles
        )
    )
    if administrator:
        bounds[root] = scopes[root]
    emails = [email.value for email in user.emails or [] if email.primary and email.value]
    policy_hash = import_hash({"statements": sorted(relevant)})
    if reviewed_hash is not None and policy_hash != reviewed_hash:
        # Only the exact verified baseline may explain a fingerprint delta. Effective access still
        # comes from every policy, including the baseline.
        if import_hash({"statements": sorted(without_baseline)}) == reviewed_hash:
            policy_hash = reviewed_hash
    return ExistingIdentity(
        user_ocid=user.ocid,
        scim_id=user.id,
        user_name=user.user_name,
        email=emails[0] if len(emails) == 1 else None,
        administrator=administrator,
        groups=tuple(group.value for group in groups),
        roles=tuple(role.value for role in roles),
        scopes=tuple(bounds.values()),
        policy_hash=policy_hash,
    )


# Bind the whole scan to the verified signer/domain and omit only already proven operation subjects.
# Optionally collect display names from the same pages, outside access fingerprints.
def observe_import_access(
    users,
    proof,
    guard,
    *,
    protected=(),
    baseline_policy=None,
    reviewed=None,
    account_names=None,
    elapsed=monotonic,
):
    if users.scope != proof.scope:
        raise ValueError("IMPORT_INVENTORY_UNVERIFIED")
    deadline = elapsed() + 45

    # Stop pagination on authority change or overall expiry before another signed request.
    def current():
        guard()
        if elapsed() >= deadline:
            raise ValueError("IMPORT_INVENTORY_UNVERIFIED")

    root = proof.scope.tenancy_ocid
    inventory = child_compartments(users.identity, root, proof.child.observed_name, current)
    if len(inventory) > 51:
        raise ValueError("IMPORT_INVENTORY_UNVERIFIED")
    scopes = {
        scope.ocid: ExistingScope(
            ocid=scope.ocid, name=scope.name, kind="root" if scope.ocid == root else "compartment"
        )
        for scope, _ in inventory
    }
    names, statements = {}, []
    matched_baseline = False
    if baseline_policy is not None:
        binding, marker = baseline_policy
        if binding.logical_key != "policy" or binding.tenancy_ocid != root or reviewed is None:
            raise ValueError("IMPORT_BASELINE_POLICY_UNVERIFIED")
    reviewed_hashes = (
        {user.user_ocid: user.policy_hash for user in reviewed.users} if reviewed else {}
    )
    for identifier, scope in scopes.items():
        names.setdefault(scope.name.casefold(), []).append(identifier)
        for policy in _pages(users.identity.list_policies, identifier, current):
            if policy.compartment_id != identifier:
                raise ValueError("IMPORT_INVENTORY_UNVERIFIED")
            is_baseline = baseline_policy is not None and policy.id == binding.object_ocid
            if is_baseline:
                if (
                    matched_baseline
                    or identifier != root
                    or policy.lifecycle_state != "ACTIVE"
                    or (policy.freeform_tags or {}).get("otm-binding") != marker
                    or canonical_hash({"name": policy.name, "statements": policy.statements})
                    != binding.payload_hash
                ):
                    raise ValueError("IMPORT_BASELINE_POLICY_UNVERIFIED")
                matched_baseline = True
            if policy.lifecycle_state == "ACTIVE":
                statements.extend((identifier, value, is_baseline) for value in policy.statements)
    if baseline_policy is not None and not matched_baseline:
        raise ValueError("IMPORT_BASELINE_POLICY_UNVERIFIED")
    excluded = {proof.bootstrap_user_ocid, *protected}
    observed = []
    for user in _scim_users(users.client, current, include_names=account_names is not None):
        if (
            user.domain_ocid != proof.scope.domain_ocid
            or user.tenancy_ocid != root
            or not user.ocid
        ):
            raise ValueError("IMPORT_INVENTORY_UNVERIFIED")
        if user.active is True and not user.delete_in_progress and user.ocid not in excluded:
            observed.append(
                _access_for_user(
                    user, proof, statements, scopes, names, reviewed_hashes.get(user.ocid)
                )
            )
            if account_names is not None and (name := getattr(user, "name", None)):
                parts = (name.given_name, name.family_name)
                label = " ".join(part.strip() for part in parts if part and part.strip())
                if label:
                    account_names[user.ocid] = label[:256].rstrip()
    current()
    return ExistingAccessInventory(
        tenancy_ocid=root, domain_ocid=proof.scope.domain_ocid, complete=True, users=tuple(observed)
    )

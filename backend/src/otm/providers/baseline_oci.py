"""Structural publication of an OCI-bound recipe without cloud grammar or currency claims."""

import re
from decimal import Decimal

from otm.configuration.contracts import BaselineContent, SaveBaselineDraft


# Check OCI tag-key syntax and permit only Oracle's three documented defined-tag variables.
# Atlas never evaluates expressions; OCI retains the template in a default until resource creation.
def qualify_oci_tag_keys(content):
    if any(
        not 1 <= len(tag.key) <= 100
        or any(not 33 <= ord(c) <= 126 or c == "." for c in tag.key)
        or tag.key.casefold().startswith(("oci", "orcl"))
        for tag in content.tag_defaults
    ):
        raise ValueError("OCI_TAG_KEY_NOT_SUPPORTED")
    if any(
        "${" in re.sub(r"\$\{(?:iam\.principal\.(?:name|type)|oci\.datetime)\}", "_", tag.value)
        for tag in content.tag_defaults
    ):
        raise ValueError("OCI_TAG_VARIABLE_NOT_SUPPORTED")


# Restrict OCI override budgets to the documented maximum of 999,999,999,999 whole units.
def qualify_oci_override(content):
    OciBaselineQualifier().qualify(content)
    if content.monthly_budget_amount > 999_999_999_999:
        raise ValueError("OCI_BUDGET_AMOUNT_OUT_OF_RANGE")


# Publication freezes author intent only; onboarding must independently apply and read back OCI.
class OciBaselineQualifier:
    # Check the shared closed recipe and whole-unit budget, without creating test cloud resources.
    def qualify(self, content: BaselineContent) -> str:
        SaveBaselineDraft(content=content)
        qualify_oci_tag_keys(content)
        if Decimal(str(float(content.monthly_budget_amount))) != content.monthly_budget_amount:
            raise ValueError("BUDGET_AMOUNT_NOT_REPRESENTABLE")
        return "baseline-structure-oci-1"

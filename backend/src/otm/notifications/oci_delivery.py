"""One signed OCI Email Delivery submission per committed outbox attempt."""

import oci
from oci.email_data_plane import EmailDPClient, models

from otm.notifications.contracts import DeliveryResult
from otm.operations.contracts import canonical_hash
from otm.providers.oci_write_transport import harden_write_transport, write_retry_authority


# API and worker pin the same delivery scope. Only the worker receives signing authority.
class OciEmailTransport:
    unknown_code = "OCI_EMAIL_UNKNOWN"

    # Bind queued mail to its environment, approved sender and regional endpoint.
    def __init__(self, settings, compartment, signer, guard):
        self.config = settings.notifications
        self.region = settings.oci.region if settings.oci else None
        self.compartment = compartment
        self.signer = signer
        self.guard = guard
        self.profile_hash = canonical_hash(
            {
                "transport": "oci-https",
                "environment": settings.environment,
                "region": self.region,
                "compartment": compartment,
                "sender": self.config.sender_email,
                "name": self.config.sender_name,
            }
        )

    # Never replay a submit, including throttled requests or lost acknowledgements.
    def send(self, envelope):
        failed = DeliveryResult(state="failed", safe_code="OCI_EMAIL_REJECTED")
        unknown = DeliveryResult(state="uncertain", safe_code=self.unknown_code)
        if not self.signer or not self.compartment or not self.region or not self.guard:
            return failed
        try:
            once = oci.retry.NoneRetryStrategy()
            client = harden_write_transport(
                EmailDPClient(
                    {"region": self.region},
                    signer=self.signer,
                    retry_strategy=once,
                    timeout=(5, 15),
                    circuit_breaker_strategy=oci.circuit_breaker.NoCircuitBreakerStrategy(),
                )
            )
            details = models.SubmitEmailDetails(
                sender=models.Sender(
                    compartment_id=self.compartment,
                    sender_address=models.EmailAddress(
                        email=self.config.sender_email, name=self.config.sender_name
                    ),
                ),
                recipients=models.Recipients(to=[models.EmailAddress(email=envelope.recipient)]),
                subject=envelope.subject,
                body_text=envelope.body,
            )
            self.guard()
        except Exception:
            return failed
        try:
            with write_retry_authority(self.guard):
                result = client.submit_email(details, retry_strategy=once)
            if result.data.suppressed_recipients:
                return DeliveryResult(state="failed", safe_code="OCI_EMAIL_SUPPRESSED")
            if result.status in (200, 202) and result.data.message_id:
                return DeliveryResult(state="accepted", safe_code="OCI_EMAIL_ACCEPTED")
        except oci.exceptions.ServiceError as error:
            if 400 <= error.status < 500 and error.status != 408:
                return failed
        except Exception:
            # No response body, recipient or provider exception may enter operation evidence.
            return unknown
        return unknown

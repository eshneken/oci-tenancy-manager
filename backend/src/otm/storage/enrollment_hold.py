"""Cross-replica reservations for uncertain identity-domain writes."""

from uuid import uuid4

from sqlalchemy import text


# Match the adapter's exclusive local hold operations. Persist the reservation independently
# of the API transaction so a rollback cannot silently authorize another OCI write.
class EnrollmentHold:
    # A new owner token prevents late readback from clearing another replica's reservation.
    def __init__(self, engine, key):
        self.engine, self.key, self.owner = engine, key, uuid4()

    # A visible reservation always blocks a new account creation until reconciliation.
    def exists(self):
        with self.engine.connect() as db:
            return db.scalar(
                text("SELECT EXISTS (SELECT FROM public.otm_enrollment_hold WHERE key=:key)"),
                dict(key=self.key),
            )

    # Admit one sender. Acknowledged and uncertain writes both retain the unique key.
    def touch(self, *, mode, exist_ok):
        if mode != 0o600 or exist_ok:
            raise ValueError("EXCLUSIVE_RESERVATION_REQUIRED")
        self.owner = uuid4()
        with self.engine.begin() as db:
            if not db.scalar(
                text(
                    "INSERT INTO public.otm_enrollment_hold(key,owner) VALUES (:key,:owner) "
                    "ON CONFLICT DO NOTHING RETURNING true"
                ),
                dict(key=self.key, owner=self.owner),
            ):
                raise FileExistsError

    # Read the exact prior receipt before checking the recorded direction in both OCI views.
    def read_text(self):
        with self.engine.connect() as db:
            self.owner, action = db.execute(
                text("SELECT owner,action FROM public.otm_enrollment_hold WHERE key=:key"),
                dict(key=self.key),
            ).one()
            return action

    # Record only acknowledged membership changes. Ambiguous sends keep a null direction.
    def write_text(self, action):
        with self.engine.begin() as db:
            if not db.scalar(
                text(
                    "UPDATE public.otm_enrollment_hold SET action=:action "
                    "WHERE key=:key AND owner=:owner AND action IS NULL RETURNING true"
                ),
                dict(action=action, key=self.key, owner=self.owner),
            ):
                raise ValueError("RESERVATION_CHANGED")

    # Compare the owner on completion, including after a restart and concurrent reconciliation.
    def unlink(self):
        with self.engine.begin() as db:
            if not db.scalar(
                text(
                    "DELETE FROM public.otm_enrollment_hold "
                    "WHERE key=:key AND owner=:owner RETURNING true"
                ),
                dict(key=self.key, owner=self.owner),
            ):
                raise ValueError("RESERVATION_CHANGED")

"""Pass-local OCI metadata reads; responses and write-capable clients never share cached state."""

from copy import copy, deepcopy


# Only ordinary SDK read arguments participate; retry policy cannot change a resource projection.
# Unknown argument types fail closed rather than collapsing distinct queries into the same key.
def read_key(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return (type(value).__name__, value)
    if isinstance(value, (list, tuple)):
        return (type(value).__name__, tuple(read_key(item) for item in value))
    if isinstance(value, dict):
        return ("dict", tuple(sorted((key, read_key(item)) for key, item in value.items())))
    raise ValueError("OCI_VERIFICATION_QUERY_UNSUPPORTED")


# SDK resources can contain mutable dictionaries; each validator receives its own data and ETag.
# This view is created for one bounded pass and must never be returned to a mutation adapter.
class VerificationReadClient:
    # Exact client identity retains its endpoint, signer and resource scope without global caches.
    def __init__(self, client, *, base=False):
        self.client, self.base = client, base
        self.responses = {}
        self.base_view = None

    # A successful HTTP response may still contain stale state; retry must obtain fresh metadata.
    def invalidate(self):
        self.responses.clear()
        if self.base_view is not None:
            self.base_view.invalidate()

    # Expose only SDK reads and the minimum metadata needed by scope/client validation.
    def __getattr__(self, name):
        if name == "base_client" and not self.base:
            if self.base_view is None:
                self.base_view = VerificationReadClient(self.client.base_client, base=True)
            return self.base_view
        if self.base and name in {"endpoint", "config", "signer"}:
            return getattr(self.client, name)
        if not name.startswith(("get_", "list_")) and not (self.base and name == "call_api"):
            raise ValueError("OCI_VERIFICATION_READ_ONLY")
        original = getattr(self.client, name)

        # Cache only identical successful GET/projection results within this one client view.
        def read(*args, **kwargs):
            if name == "call_api":
                method = args[1] if len(args) > 1 else kwargs.get("method")
                if method != "GET":
                    raise ValueError("OCI_VERIFICATION_READ_ONLY")
            key = (
                name,
                read_key(args),
                read_key(
                    {
                        key: value
                        for key, value in kwargs.items()
                        if name == "call_api" or key != "retry_strategy"
                    }
                ),
            )
            if key not in self.responses:
                self.responses[key] = original(*args, **kwargs)
            result = copy(self.responses[key])
            result.data = deepcopy(self.responses[key].data)
            result.headers = deepcopy(self.responses[key].headers)
            return result

        return read


# Clone only the writer's read context. The original clients still perform independent preflight,
# conditional mutations and absence reads; no verification response survives into that path.
def verification_users(users):
    view = copy(users)
    view.identity = VerificationReadClient(users.identity)
    view.client = VerificationReadClient(users.client)
    return view


# Evict only pass-local metadata after semantic propagation failures; never touch mutation clients.
def invalidate_verification(users, detail):
    if detail["read_failure"] not in {"http", "network"}:
        for client in (users.identity, users.client):
            if isinstance(client, VerificationReadClient):
                client.invalidate()

"""Per-thread operation budget and provider session shared with the HTTP clients."""

import threading

request_context = threading.local()

"""Trace step of the chain: every external request gets a brand new ``trace_id``."""

from starlette.middleware import Middleware
from vehicle_debts_common.tracing import TraceMiddleware


def trace_middleware() -> Middleware:
    """Returns the trace middleware configured for the public edge.

    The incoming ``traceparent`` is ignored (``accept_incoming=False``): a client must not choose
    the trace id of our logs. The id is sent back in ``X-Trace-Id`` and forwarded to the APIs in
    ``traceparent`` by the proxy.
    """

    return Middleware(TraceMiddleware, accept_incoming=False)

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

REGISTRY = CollectorRegistry()
REQUESTS = Counter("mgw_http_requests_total", "HTTP requests", ["route", "status"], registry=REGISTRY)
TURN_SECONDS = Histogram(
    "mgw_turn_seconds",
    "Muse turn duration",
    ["kind", "outcome"],
    registry=REGISTRY,
    buckets=(1, 2, 3, 5, 8, 12, 20, 30, 45, 60, 90, 120, 180, 300),
)
FIRST_TEXT_SECONDS = Histogram(
    "mgw_first_text_seconds",
    "Time to first text",
    ["kind"],
    registry=REGISTRY,
    buckets=(0.5, 1, 2, 3, 5, 8, 12, 20, 30, 60),
)
QUEUE_SECONDS = Histogram(
    "mgw_queue_wait_seconds",
    "Queue wait",
    registry=REGISTRY,
    buckets=(0.01, 0.1, 0.5, 1, 2, 5, 10, 20, 40, 60, 120),
)
INFLIGHT = Gauge("mgw_turns_inflight", "Muse turns in flight", registry=REGISTRY)
QUEUED = Gauge("mgw_turns_queued", "Turns waiting for a slot", registry=REGISTRY)
LINK_UP = Gauge("mgw_link_up", "LinkSession ready (1/0)", registry=REGISTRY)
LINK_RECONNECTS = Counter("mgw_link_reconnects_total", "LinkSession re-creations", ["reason"], registry=REGISTRY)
AUTH_FAIL = Counter("mgw_auth_failures_total", "Missing/invalid/revoked tokens", ["reason"], registry=REGISTRY)
RATE_LIMITED = Counter("mgw_rate_limited_total", "Requests rejected by the rate limit", registry=REGISTRY)
TOKENS_ACTIVE = Gauge("mgw_tokens_active", "Active tokens", registry=REGISTRY)
HISTORY_RECOVER = Counter("mgw_history_recoveries_total", "Answers recovered from /chat/history", registry=REGISTRY)

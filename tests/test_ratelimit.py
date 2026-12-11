from muse_gateway.ratelimit import TokenBucket


def test_bucket_burst_then_refill():
    now = [0.0]
    b = TokenBucket(60, 3, clock=lambda: now[0])
    assert [b.allow("k")[0] for _ in range(4)] == [True, True, True, False]
    ok, wait = b.allow("k")
    assert not ok and 0 < wait <= 1.0
    now[0] += 1.0
    assert b.allow("k")[0]
    assert b.allow("other")[0]


def test_per_token_rate_override():
    now = [0.0]
    b = TokenBucket(60, 1, clock=lambda: now[0])
    assert b.allow("k", 6)[0]
    now[0] += 5
    assert not b.allow("k", 6)[0]
    now[0] += 6
    assert b.allow("k", 6)[0]

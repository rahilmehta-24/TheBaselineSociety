import pytest


@pytest.fixture(autouse=True)
def _clear_rate_limiter_between_tests():
    from app.services.utils import rate_limiter

    with rate_limiter._lock:
        rate_limiter._attempts.clear()
    yield
    with rate_limiter._lock:
        rate_limiter._attempts.clear()

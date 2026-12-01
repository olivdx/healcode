import os
import uuid

import pytest

from healcode.worker.job import RedisLocker

URL = os.environ.get("HEALCODE_TEST_REDIS_URL")
pytestmark = pytest.mark.skipif(not URL, reason="HEALCODE_TEST_REDIS_URL not set")


@pytest.fixture
async def redis():
    from redis.asyncio import Redis

    client = Redis.from_url(URL)
    try:
        yield client
    finally:
        await client.aclose()


async def test_acquire_release_and_refuse_reacquire(redis):
    key = f"healcode-test:{uuid.uuid4()}"
    a, b = RedisLocker(redis), RedisLocker(redis)
    assert await a.acquire(key, 30) is True
    assert await b.acquire(key, 30) is False  # held by another instance
    assert await a.acquire(key, 30) is False  # same instance, no re-entry
    await a.release(key)
    assert await redis.get(key) is None
    assert await b.acquire(key, 30) is True
    await b.release(key)


async def test_release_is_compare_and_delete(redis):
    key = f"healcode-test:{uuid.uuid4()}"
    a = RedisLocker(redis)
    assert await a.acquire(key, 30) is True
    await redis.set(key, "someone-else")  # lock expired and was re-taken
    await a.release(key)
    assert await redis.get(key) == b"someone-else"
    await redis.delete(key)

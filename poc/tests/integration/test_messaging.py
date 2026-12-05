"""TC-09 (poison message -> retries -> DLQ) and TC-10 (consumer down, then restarted).
Needs `docker compose up -d` running."""
import subprocess
import time
import uuid

import httpx

import helpers
from helpers import NOTIFY, POC, RABBIT, RABBIT_AUTH, psql, queue_depth, rabbit_publish


def wait_for(pred, timeout=60.0, step=0.1):
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout:
        if pred():
            return time.perf_counter() - t0
        time.sleep(step)
    return None


def compose(*args):
    return subprocess.run(["docker", "compose", *args], cwd=POC, capture_output=True, text=True, check=True)


def test_tc09_poison_retried_then_dlq():
    mid = "tc09-" + uuid.uuid4().hex
    t0 = time.perf_counter()
    rabbit_publish("booking.test", {"poison": True, "test": "tc09"}, mid)
    failures = lambda: psql(f"SELECT count(*) FROM notification.failures WHERE message_id = '{mid}'") == "4"
    waited = wait_for(failures, timeout=15)
    assert waited is not None, "expected 4 failure rows within 15 s"
    to_dlq = time.perf_counter() - t0

    attempts = [int(x) for x in psql(
        f"SELECT attempt FROM notification.failures WHERE message_id = '{mid}' ORDER BY attempt").split()]
    assert attempts == [0, 1, 2, 3], attempts
    retries = attempts[-1]

    found = None
    deadline = time.perf_counter() + 10
    while found is None and time.perf_counter() < deadline:
        r = httpx.post(f"{RABBIT}/queues/%2F/notification.dlq/get", auth=RABBIT_AUTH, timeout=10,
                       json={"count": 100, "ackmode": "ack_requeue_false", "encoding": "auto"})
        r.raise_for_status()
        found = next((m for m in r.json() if m["properties"].get("message_id") == mid), None)
        if found is None:
            time.sleep(0.3)
    assert found is not None, "message not found in notification.dlq"
    assert found["properties"]["headers"]["x-retry"] == 3, found["properties"]

    assert psql(f"SELECT count(*) FROM notification.deliveries WHERE message_id = '{mid}'") == "0"
    print(f"TC-09 retries={retries} attempts={attempts} time_to_dlq_s={to_dlq:.2f} dlq_x-retry=3 delivered=0")


def test_tc10_consumer_down_then_restarted():
    n = 100
    run_id = uuid.uuid4().hex
    ids = []
    t_recovery = None
    try:
        compose("stop", "notification")
        for i in range(n):
            mid = f"tc10-{run_id}-{i}"
            ids.append(mid)
            rabbit_publish("booking.test", {"seq": i, "test": "tc10", "run": run_id}, mid)
        # Management API queue stats are sampled (~5 s interval): poll until they catch up.
        deadline = time.perf_counter() + 15
        depth = queue_depth("notification.q")
        while depth < n and time.perf_counter() < deadline:
            time.sleep(0.5)
            depth = queue_depth("notification.q")
        assert depth >= n, f"queue depth {depth} < {n} while consumer down"

        t0 = time.perf_counter()
        compose("start", "notification")
        count = lambda: int(psql(
            f"SELECT count(*) FROM notification.deliveries WHERE payload->>'run' = '{run_id}'"))
        assert wait_for(lambda: count() == n, timeout=60) is not None, f"only {count()}/{n} delivered in 60 s"
        t_recovery = time.perf_counter() - t0
        delivered = count()
        lost = n - delivered
        assert delivered == n and lost == 0
        print(f"TC-10 published={n} delivered={delivered} lost={lost} recovery_s={t_recovery:.2f}")
    finally:
        subprocess.run(["docker", "compose", "start", "notification"], cwd=POC, capture_output=True, text=True)

        def healthy():
            try:
                return httpx.get(f"{NOTIFY}/health", timeout=2).status_code == 200
            except httpx.HTTPError:
                return False
        assert wait_for(healthy, timeout=60, step=0.5) is not None, "notification did not become healthy"

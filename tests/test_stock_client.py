import importlib.util
import json
import threading
from http.server import HTTPServer

import httpx
import pytest

from app.stock_client import RetryPolicy, StockClient
from tests.conftest import DATA

FIXTURE = json.loads((DATA / "stock_fixture.json").read_text(encoding="utf-8"))


def fixture_response(request: httpx.Request) -> httpx.Response:
    parts = request.url.params["part_numbers"].split(",")
    return httpx.Response(200, json={
        "items": [FIXTURE[p] for p in parts if p in FIXTURE],
        "not_found": [p for p in parts if p not in FIXTURE],
    })


UNAVAILABLE = httpx.Response(503, json={"error": "service_unavailable", "retry_after_seconds": 2})


class Scripted:
    """Mock transport: replays a list of responses/exceptions, then serves the fixture."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls = []

    def __call__(self, request):
        self.calls.append(request)
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, Exception):
                raise step
            return step
        return fixture_response(request)


def make_client(handler, policy=None):
    sleeps = []
    client = StockClient("http://stock.test", policy, transport=httpx.MockTransport(handler),
                         sleep=sleeps.append, jitter=lambda: 1.0)
    return client, sleeps


def test_parses_readings_and_not_found():
    client, sleeps = make_client(Scripted())
    result = client.get_stock(["RL104165", "RL120374"])
    assert result.readings["RL104165"].warehouses == {"DAL": 25, "PHX": 28, "ATL": 0}
    assert result.readings["RL104165"].total == 53
    assert result.not_found == {"RL120374"}
    assert result.unavailable == set()
    assert result.attempts == 1 and sleeps == []


def test_retries_503_then_succeeds_honouring_retry_after():
    handler = Scripted(UNAVAILABLE, UNAVAILABLE)
    client, sleeps = make_client(handler)
    result = client.get_stock(["RL104165"])
    assert "RL104165" in result.readings
    assert result.attempts == 3
    assert sleeps == [2.0, 2.0]  # retry_after_seconds beats the 0.5s / 1s backoff


def test_exponential_backoff_without_retry_after():
    bare_503 = httpx.Response(503)
    client, sleeps = make_client(Scripted(bare_503, bare_503, bare_503))
    client.get_stock(["RL104165"])
    assert sleeps == [0.5, 1.0, 2.0]


def test_retries_timeouts_and_connection_errors():
    handler = Scripted(httpx.ReadTimeout("slow"), httpx.ConnectError("refused"))
    client, _ = make_client(handler)
    result = client.get_stock(["RL104165"])
    assert "RL104165" in result.readings and result.attempts == 3


def test_exhausted_retries_mark_parts_unavailable_not_guessed():
    handler = Scripted(*[UNAVAILABLE] * 10)
    client, sleeps = make_client(handler)
    result = client.get_stock(["RL104165", "RL107944"])
    assert result.unavailable == {"RL104165", "RL107944"}
    assert result.readings == {} and result.not_found == set()
    assert result.attempts == 4 and len(handler.calls) == 4
    assert len(sleeps) == 3


def test_total_wait_is_capped():
    long_wait = httpx.Response(503, json={"retry_after_seconds": 60})
    handler = Scripted(*[long_wait] * 10)
    client, sleeps = make_client(handler, RetryPolicy(max_total_wait_seconds=10))
    result = client.get_stock(["RL104165"])
    assert result.unavailable == {"RL104165"}
    assert sleeps == [] and len(handler.calls) == 1  # never sleeps past the budget


@pytest.mark.parametrize("status", [400, 404, 500])
def test_non_transient_errors_are_not_retried(status):
    handler = Scripted(httpx.Response(status, json={"error": "nope"}))
    client, sleeps = make_client(handler)
    result = client.get_stock(["RL104165"])
    assert result.unavailable == {"RL104165"}
    assert len(handler.calls) == 1 and sleeps == []


def test_malformed_body_is_unavailable():
    handler = Scripted(httpx.Response(200, text="<html>oops</html>"))
    client, _ = make_client(handler)
    assert client.get_stock(["RL104165"]).unavailable == {"RL104165"}


def test_requests_are_chunked_at_50_parts_and_deduplicated():
    handler = Scripted()
    client, _ = make_client(handler)
    parts = [f"RLX{i:05d}" for i in range(120)]
    result = client.get_stock(parts + parts[:10])
    assert [len(c.url.params["part_numbers"].split(",")) for c in handler.calls] == [50, 50, 20]
    assert len(result.not_found) == 120


def test_one_failed_chunk_does_not_hide_the_others():
    handler = Scripted(*[UNAVAILABLE] * 4)  # first chunk exhausts, second succeeds
    client, _ = make_client(handler)
    parts = [f"RLX{i:05d}" for i in range(49)] + ["RL104165"]
    result = client.get_stock(parts + ["RL107944"])
    assert len(result.unavailable) == 50
    assert "RL107944" in result.readings


def test_part_missing_from_both_lists_is_unavailable_not_not_found():
    handler = Scripted(httpx.Response(200, json={"items": [], "not_found": []}))
    client, _ = make_client(handler)
    result = client.get_stock(["RL104165"])
    assert result.unavailable == {"RL104165"} and result.not_found == set()


# -- integration: the real mock server from the data pack, over HTTP ------------------

@pytest.fixture
def mock_stock_server():
    spec = importlib.util.spec_from_file_location("mock_stock_api", DATA / "mock_stock_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.LAT = 0
    module.FAIL = 0.5  # half the requests fail with 503: retries must cope
    server = HTTPServer(("127.0.0.1", 0), module.H)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}", module
    server.shutdown()
    server.server_close()


def test_against_real_mock_server(mock_stock_server):
    url, module = mock_stock_server
    module.random.seed(7)  # deterministic failure pattern
    policy = RetryPolicy(max_attempts=10, max_total_wait_seconds=60)
    with StockClient(url, policy, sleep=lambda s: None) as client:
        result = client.get_stock(["RL104165", "RL110322", "RL120374"])
    assert result.readings["RL110322"].total == 0
    assert result.not_found == {"RL120374"}
    assert result.unavailable == set()


def test_mock_server_down_marks_everything_unavailable():
    with StockClient("http://127.0.0.1:9", RetryPolicy(timeout_seconds=0.5),
                     sleep=lambda s: None) as client:
        result = client.get_stock(["RL104165"])
    assert result.unavailable == {"RL104165"} and result.attempts == 4

"""Changing a flattened result must not change what another caller gets.

Polling a server often returns equal responses. Each call still has to return its
own data, because workers empty lists and set fields on what they receive.
"""

import http.server
import threading

import orjson
import pytest

from pygqlc import GraphQLClient
from pygqlc.GraphQLClient import data_flatten

QUERY = "query { orders { id status } }"
ANSWER = {"data": {"orders": [{"id": 1, "status": "NEW"}, {"id": 2, "status": "NEW"}]}}


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        body = orjson.dumps(ANSWER)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture
def client():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    # A fresh GraphQLClient (bypassing the process-wide singleton cache).
    client = object.__new__(GraphQLClient)
    client.__init__()
    client.addEnvironment(
        "test", url=f"http://127.0.0.1:{server.server_port}/api", default=True
    )
    yield client
    client._close()
    server.shutdown()
    thread.join(timeout=5)
    server.server_close()


def test_emptying_a_result_leaves_the_next_query_alone(client):
    first, _ = client.query(QUERY)
    first.clear()

    second, errors = client.query(QUERY)

    assert not errors
    assert second == ANSWER["data"]["orders"]


def test_changing_a_query_one_result_leaves_the_next_one_alone(client):
    first, _ = client.query_one(QUERY)
    first[0]["status"] = "DONE"

    second, _ = client.query_one(QUERY)

    assert second[0]["status"] == "NEW"


@pytest.mark.asyncio
async def test_emptying_an_async_result_leaves_the_next_query_alone(client):
    first, _ = await client.async_query(QUERY)
    first.clear()

    second, errors = await client.async_query(QUERY)
    await client.async_cleanup()

    assert not errors
    assert second == ANSWER["data"]["orders"]


def test_equal_messages_give_each_subscription_its_own_data(client):
    message = {"type": "next", "payload": ANSWER}
    first = client._clean_sub_message({"flatten": True}, message)
    first.clear()

    second = client._clean_sub_message({"flatten": True}, message)

    assert second == ANSWER["data"]["orders"]


def test_changing_a_result_leaves_the_response_alone():
    response = {"orders": [{"id": 1}]}
    data_flatten(response).clear()

    assert response == {"orders": [{"id": 1}]}

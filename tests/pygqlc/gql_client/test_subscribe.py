from . import subscriptions as subs
from . import mutations as muts
import errno
import itertools
import json
import os
import queue
import socket
import types
import time

import threading
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
import websocket
from websockets.sync.server import serve

from pygqlc import GraphQLClient
from pygqlc.helper_modules.Singleton import Singleton
from pygqlc.logging import LogLevel, get_logger, set_logger


def on_author_updated(msg):
    if msg["successful"]:
        author = msg["result"]
        print(f"author {author['name']} was updated successfully")
    else:
        print(f"error creating author: {msg['messages']}")


def on_author_created(msg):
    if msg["successful"]:
        author = msg["result"]
        print(f"author {author['name']} was created successfully")
    else:
        print(f"error creating author: {msg['messages']}")


def test_subscribe_success(gql):
    sub_id = str(gql.sub_counter + 1)
    unsub_1 = gql.subscribe(subs.sub_author_created, callback=on_author_created)
    assert type(unsub_1) == types.FunctionType, (
        "subscribe should return an unsubscribe function"
    )
    assert len(gql.subs.items()) > 0, "There should be at least ONE subscription active"
    assert gql.subs.get(sub_id) is not None, (
        "The subscription did not start with the correct ID"
    )


def test_sub_routing_loop_message(gql):
    sub_id = str(gql.sub_counter + 1)
    _ = gql.subscribe(subs.sub_author_updated, callback=on_author_updated)
    runs = gql.subs[sub_id]["runs"]
    # * This should activate the subscription at least once:
    _ = gql.mutate(
        muts.update_any_author_active,
        {"name": "Elon", "lastname": "Musk", "active": True},
    )
    _ = gql.mutate(
        muts.update_any_author_active,
        {"name": "Elon", "lastname": "Musk", "active": False},
    )
    # ! We don't know how long will it take for the server to respond to the subscription:
    sub_triggered = False
    elapsed = 0
    timeout = 5.0  # * Max seconds to wait
    startTime = time.time()
    while not sub_triggered and elapsed < timeout:
        new_runs = gql.subs[sub_id]["runs"]
        sub_triggered = new_runs > runs
        time.sleep(0.01)  # * Give time to de server to react to the request
        elapsed = time.time() - startTime
    assert sub_triggered, "Subscription should be triggered at least once"


def test_sub_default_callback(gql):
    sub_id = str(gql.sub_counter + 1)
    # * This adds coverage into the default callback
    _ = gql.subscribe(subs.sub_author_updated)
    runs = gql.subs[sub_id]["runs"]
    # * This should activate the subscription at least once:
    _ = gql.mutate(
        muts.update_any_author_active,
        {"name": "Elon", "lastname": "Musk", "active": True},
    )
    _ = gql.mutate(
        muts.update_any_author_active,
        {"name": "Elon", "lastname": "Musk", "active": False},
    )
    # ! We don't know how long will it take for the server to respond to the subscription:
    sub_triggered = False
    elapsed = 0
    timeout = 5.0  # * Max seconds to wait
    startTime = time.time()
    while not sub_triggered and elapsed < timeout:
        new_runs = gql.subs[sub_id]["runs"]
        sub_triggered = new_runs > runs
        time.sleep(0.01)  # * Give time to de server to react to the request
        elapsed = time.time() - startTime
    assert new_runs > runs, (
        "Subscription should be triggered at least once with default callback"
    )


# from pygqlc import GraphQLClient
# from tests.pygqlc import subscriptions as subs
# from tests.pygqlc import mutations as muts
# gql = GraphQLClient()

# unsub_1 = gql.subscribe(subs.sub_author_updated, callback=on_author_updated)
# unsub_2 = gql.subscribe(subs.sub_author_created, callback=on_author_created)

# ! To trigger subscription:
# data, errors = gql.mutate(muts.update_any_author_active, {'name': 'Baruc', 'active': True})
# data, errors = gql.mutate(muts.update_any_author_active, {'name': 'Baruc', 'active': False})
# data, errors = gql.mutate(muts.create_author, {'name': 'Juanito', 'lastName': 'Saldi'})

# ! to exit:
# >> gql.close()
# >> exit()


@contextmanager
def _capture_logs():
    """Record (level, message) tuples emitted via pygqlc's log() during the block."""
    records = []
    previous = get_logger()
    set_logger(lambda level, message, extra=None: records.append((level, message)))
    try:
        yield records
    finally:
        set_logger(previous)


def _run_routing_loop(gql, timeout=5.0):
    """Run _sub_routing_loop in a daemon thread; fail (not hang) if it doesn't exit."""
    thread = threading.Thread(target=gql._sub_routing_loop, daemon=True)
    thread.start()
    thread.join(timeout)
    assert not thread.is_alive(), "routing loop did not terminate"


def _stop_loop_on(gql):
    """Return a _new_conn replacement that halts the loop after one reconnect attempt."""

    def _stop():
        gql.closing = True
        return False

    return _stop


def _text(payload):
    """What websocket-client's recv_data() returns for a text message."""
    return websocket.ABNF.OPCODE_TEXT, payload


def _stop_ping_after(gql, done):
    """Return a time.sleep stand-in that stops _ping_pong once `done` is true.

    The patch reaches every thread in the process, and subscriptions left over from
    the integration tests sleep too. Only the ping thread may stop the loop: another
    one could set `closing` while the ping handler is still classifying the error,
    which would then be ignored as part of our own shutdown.
    """
    real_sleep = time.sleep

    def sleepy(seconds):
        if threading.current_thread() is not gql.sub_pingpong_thread:
            real_sleep(seconds)
        elif done():
            gql.closing = True

    return sleepy


def _run_ping_pong(gql, timeout=1.0):
    """Run _ping_pong in a daemon thread; fail (not hang) if it doesn't exit."""
    thread = threading.Thread(target=gql._ping_pong, daemon=True)
    gql.sub_pingpong_thread = thread
    thread.start()
    thread.join(timeout)
    alive = thread.is_alive()
    if alive:
        # Stop it so a stuck loop can't leak into later tests.
        gql.closing = True
        thread.join(timeout)
    assert not alive, "ping pong loop did not terminate"


@pytest.fixture
def routing_client():
    """A fresh GraphQLClient (bypassing the process-wide singleton cache) wired to a mock
    websocket connection, with the routing loop's sleeps disabled for determinism."""
    Singleton._instances.pop(GraphQLClient, None)
    gql = GraphQLClient()
    gql.addEnvironment("routing-test", url="http://ex", wss="ws://ex", default=True)
    conn = MagicMock()
    conn.settimeout.return_value = None
    conn.close.return_value = None
    gql._conn = conn
    gql.subs = {}
    gql.poll_interval = 0
    yield gql
    gql.closing = True
    for sub in gql.subs.values():
        sub["kill"] = True  # its thread would keep a failed test run from finishing
    Singleton._instances.pop(GraphQLClient, None)


def test_sub_routing_loop_non_dict_message_triggers_reconnect(routing_client):
    """OPS-3485: a non-dict payload (orjson.loads(b'null') -> None) must not crash the
    router on `.get`; it should log a WARNING and halt to trigger reconnection."""
    gql = routing_client
    gql._conn.recv_data.return_value = _text(b"null")

    with (
        patch.object(gql, "_new_conn", side_effect=_stop_loop_on(gql)) as new_conn,
        _capture_logs() as records,
    ):
        _run_routing_loop(gql)

    assert gql.wss_conn_halted is True
    assert new_conn.called
    assert any(
        level == LogLevel.WARNING and "invalid WSS message" in msg
        for level, msg in records
    )
    assert not any(level == LogLevel.ERROR for level, msg in records)


def test_sub_routing_loop_connection_reset_logged_as_warning(routing_client):
    """OPS-3485: ConnectionResetError from recv is transient — log at WARNING (not
    ERROR+traceback) and halt for reconnection."""
    gql = routing_client
    gql._conn.recv_data.side_effect = ConnectionResetError(
        104, "Connection reset by peer"
    )

    with (
        patch.object(gql, "_new_conn", side_effect=_stop_loop_on(gql)) as new_conn,
        _capture_logs() as records,
    ):
        _run_routing_loop(gql)

    assert gql.wss_conn_halted is True
    assert new_conn.called
    assert any(
        level == LogLevel.WARNING and "reset or closed by peer" in msg
        for level, msg in records
    )
    assert not any(
        level == LogLevel.ERROR and "Some error trying to receive WSS" in msg
        for level, msg in records
    )


@pytest.mark.parametrize("errno_code", [errno.EBADF, errno.ENOTCONN])
def test_sub_routing_loop_dead_socket_oserror_logged_as_warning(
    routing_client, errno_code
):
    """FEMSA-80: a peer close makes websocket-client's recv reply with a close
    frame on an already-dead socket, raising a bare OSError (Errno 9 / EBADF,
    or ENOTCONN). Python does not promote those to a Connection* subclass, so
    they must be classified as a transient teardown — WARNING and reconnect,
    not ERROR with a traceback. ECONNRESET is already ConnectionResetError."""
    gql = routing_client
    gql._conn.recv_data.side_effect = OSError(errno_code, "Bad file descriptor")

    with (
        patch.object(gql, "_new_conn", side_effect=_stop_loop_on(gql)) as new_conn,
        _capture_logs() as records,
    ):
        _run_routing_loop(gql)

    assert gql.wss_conn_halted is True
    assert new_conn.called
    assert any(
        level == LogLevel.WARNING and "reset or closed by peer" in msg
        for level, msg in records
    )
    assert not any(
        level == LogLevel.ERROR and "Some error trying to receive WSS" in msg
        for level, msg in records
    )


def test_sub_routing_loop_unrelated_oserror_logged_as_error(routing_client):
    """A bare OSError that is not a dead-socket errno must still surface at
    ERROR. Blanket-catching OSError would hide real bugs (EACCES, etc.)."""
    gql = routing_client
    gql._conn.recv_data.side_effect = OSError(errno.EACCES, "Permission denied")

    with (
        patch.object(gql, "_new_conn", side_effect=_stop_loop_on(gql)) as new_conn,
        _capture_logs() as records,
    ):
        _run_routing_loop(gql)

    assert gql.wss_conn_halted is True
    assert new_conn.called
    assert any(
        level == LogLevel.ERROR and "Some error trying to receive WSS" in msg
        for level, msg in records
    )
    assert not any(
        level == LogLevel.WARNING and "reset or closed by peer" in msg
        for level, msg in records
    )


def test_sub_routing_loop_unexpected_error_logged_as_error(routing_client):
    """A non-transient error (not in TRANSIENT_WS_ERRORS) must still surface at ERROR
    level and halt for reconnection."""
    gql = routing_client
    gql._conn.recv_data.side_effect = ValueError("unexpected wire failure")

    with (
        patch.object(gql, "_new_conn", side_effect=_stop_loop_on(gql)) as new_conn,
        _capture_logs() as records,
    ):
        _run_routing_loop(gql)

    assert gql.wss_conn_halted is True
    assert new_conn.called
    assert any(
        level == LogLevel.ERROR and "Some error trying to receive WSS" in msg
        for level, msg in records
    )


def test_sub_routing_loop_own_close_does_not_warn(routing_client):
    """close() sets `closing` before the server's CLOSE frame comes back. That is our
    own shutdown, not a peer reset: it must not log a warning or reconnect."""
    gql = routing_client

    def _recv_during_close():
        gql.closing = True
        return websocket.ABNF.OPCODE_CLOSE, b"\x03\xe8"

    gql._conn.recv_data.side_effect = _recv_during_close

    with patch.object(gql, "_new_conn") as new_conn, _capture_logs() as records:
        _run_routing_loop(gql)

    assert gql.wss_conn_halted is False
    new_conn.assert_not_called()
    assert not any(
        level == LogLevel.WARNING and "reset or closed by peer" in msg
        for level, msg in records
    )


def test_sub_routing_loop_malformed_json_still_halts(routing_client):
    """A non-empty payload that is not JSON is still a protocol error: log ERROR
    and halt. Only a zero-length frame is skipped (LAMGTO-59)."""
    gql = routing_client
    gql._conn.recv_data.return_value = _text(b"{not-json")

    with (
        patch.object(gql, "_new_conn", side_effect=_stop_loop_on(gql)) as new_conn,
        _capture_logs() as records,
    ):
        _run_routing_loop(gql)

    assert gql.wss_conn_halted is True
    assert new_conn.called
    assert any(
        level == LogLevel.ERROR and "Some error trying to receive WSS" in msg
        for level, msg in records
    )


def test_sub_routing_loop_valid_message_does_not_halt(routing_client):
    """Regression: a well-formed dict message routes normally without halting or
    triggering reconnection."""
    gql = routing_client

    def _recv_then_close():
        gql.closing = True
        return _text(b'{"type":"pong"}')

    gql._conn.recv_data.side_effect = _recv_then_close

    with patch.object(gql, "_new_conn") as new_conn, _capture_logs() as records:
        _run_routing_loop(gql)

    assert gql.wss_conn_halted is False
    new_conn.assert_not_called()
    assert not any(level == LogLevel.ERROR for level, msg in records)
    assert not any("invalid WSS message" in msg for level, msg in records)


@contextmanager
def _ws_server(*scripts):
    """A REAL local graphql-transport-ws server: its n-th connection runs the n-th
    script, then stays open until the client closes it."""
    pending = iter(scripts)

    def handle(ws):
        next(pending)(ws)
        for _ in ws:
            pass

    with serve(handle, "127.0.0.1", 0, subprotocols=["graphql-transport-ws"]) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"ws://127.0.0.1:{server.socket.getsockname()[1]}"


def _next_subscription(ws):
    """Wait for the client's next subscribe message. Returns its id."""
    while (message := json.loads(ws.recv()))["type"] != "subscribe":
        pass
    return message["id"]


def _message_soon(ws):
    """The client's next message, or None if it stays quiet for a moment."""
    try:
        return ws.recv(timeout=0.3)
    except TimeoutError:
        return None


def _accept(ws):
    """The server's side up to the client's first subscription. Returns its id."""
    ws.recv()  # connection_init
    ws.send('{"type":"connection_ack"}')
    return _next_subscription(ws)


def _send_event(ws, sub_id, thing):
    payload = {"data": {"thing": {"id": thing}}}
    ws.send(json.dumps({"id": sub_id, "type": "next", "payload": payload}))


@contextmanager
def _subscribed_client(*scripts, callback=None, on_error_callback=None):
    """A real client with one subscription to `_ws_server(*scripts)`. Yields the
    client and the queue its events arrive in, unless they go to `callback`."""
    events = queue.Queue()
    Singleton._instances.pop(GraphQLClient, None)
    gql = GraphQLClient()
    with _ws_server(*scripts) as url:
        gql.addEnvironment("local", url="http://ex", wss=url, default=True)
        gql.subscribe(
            "subscription { thing { id } }",
            callback=callback or events.put,
            on_error_callback=on_error_callback,
        )
        try:
            yield gql, events
            gql.close()
        finally:
            # After a failure, end the client's threads: they aren't daemons, and
            # would keep the test run from ever finishing.
            gql.closing = True
            for sub in gql.subs.values():
                sub["kill"] = True
            gql._close_conn()
            Singleton._instances.pop(GraphQLClient, None)


def test_empty_message_keeps_the_subscription():
    """LAMGTO-59: an empty message is not JSON, so the router used to log an ERROR
    and reconnect, missing every event until it had subscribed again."""

    def send_empty_messages_then_an_event(ws):
        sub_id = _accept(ws)
        ws.send("")
        ws.send(b"")
        _send_event(ws, sub_id, "after the empty ones")

    with _subscribed_client(send_empty_messages_then_an_event) as (_, events):
        assert events.get(timeout=5) == "after the empty ones"


def test_server_close_reconnects_and_says_why():
    """FEMSA-79: a CLOSE frame used to be parsed as an empty JSON message, an ERROR
    that hid why the server closed. The old socket also stayed open: after a CLOSE
    frame, websocket-client's own close() does nothing."""
    close_now = threading.Event()

    def shut_down(ws):
        _accept(ws)
        close_now.wait(5)
        ws.close(1001, "Server shutting down")

    def send_an_event(ws):
        _send_event(ws, _accept(ws), "after reconnecting")

    with (
        _capture_logs() as records,
        _subscribed_client(shut_down, send_an_event) as (gql, events),
    ):
        old_conn = gql._conn
        close_now.set()
        assert events.get(timeout=5) == "after reconnecting"

    assert old_conn.sock is None, "the old socket must be closed on reconnect"
    assert any(
        level == LogLevel.WARNING and "close frame 1001: Server shutting down" in msg
        for level, msg in records
    )
    assert not any(
        level == LogLevel.ERROR and "Some error trying to receive WSS" in msg
        for level, msg in records
    )


def test_connection_lost_while_resubscribing_is_retried():
    """A server that goes away again before the client has resubscribed makes the
    subscribe fail. That used to end the router thread: nothing reconnected after
    that, and every subscription stayed silent until the process restarted."""
    close_now = threading.Event()

    def shut_down(ws):
        _accept(ws)
        close_now.wait(5)
        ws.close(1001, "Server shutting down")

    def acknowledge_only(ws):
        ws.recv()  # connection_init
        ws.send('{"type":"connection_ack"}')

    def send_an_event_to_each(ws):
        _send_event(ws, _accept(ws), "first")
        _send_event(ws, _next_subscription(ws), "second")

    with _subscribed_client(shut_down, acknowledge_only, send_an_event_to_each) as (
        gql,
        events,
    ):
        gql.subscribe("subscription { other { id } }", callback=events.put)
        send_subscribe = gql._start
        failures = iter([websocket.WebSocketTimeoutException("timed out")])

        def fail_once(sub, conn):
            for failure in failures:
                raise failure
            send_subscribe(sub, conn)

        with patch.object(gql, "_start", fail_once):
            close_now.set()
            assert {events.get(timeout=5), events.get(timeout=5)} == {"first", "second"}


@contextmanager
def _client_waiting_to_reconnect(*scripts_after_that, server_is_down=False):
    """A client whose connection the server closed, and whose first attempt to
    reconnect failed: the next one is at least a second away. Yields it, its events
    and the function that lets it subscribe again."""
    close_now = threading.Event()
    attempt_failed = threading.Event()

    def shut_down(ws):
        _accept(ws)
        close_now.wait(5)
        ws.close(1001, "Server shutting down")

    def acknowledge_only(ws):
        ws.recv()  # connection_init
        ws.send('{"type":"connection_ack"}')

    def fail(sub, conn):
        raise ConnectionResetError(104, "Connection reset by peer")

    def notice_failure(level, message, extra=None):
        if "Failed connecting" in message or "lost while subscribing" in message:
            attempt_failed.set()

    scripts = [shut_down] if server_is_down else [shut_down, acknowledge_only]
    previous = get_logger()
    set_logger(notice_failure)
    try:
        with _subscribed_client(*scripts, *scripts_after_that) as (gql, events):
            gql.subscribe("subscription { other { id } }", callback=events.put)
            url = gql.environments["local"]["wss"]
            if server_is_down:
                gql.addEnvironment("local", wss="ws://127.0.0.1:1")
            failing = patch.object(gql, "_start", fail)
            failing.start()

            def recover():
                failing.stop()
                gql.addEnvironment("local", wss=url)

            close_now.set()
            assert attempt_failed.wait(5)
            yield gql, events, recover
    finally:
        set_logger(previous)


@contextmanager
def _slow_connections():
    """Hold every new connection until told to go on. Yields the event that says one is
    being opened, and the one that lets it through."""
    connecting, let_it_connect = threading.Event(), threading.Event()
    connect = websocket.create_connection

    def connect_slowly(*args, **kwargs):
        connecting.set()
        let_it_connect.wait(5)
        return connect(*args, **kwargs)

    with patch.object(websocket, "create_connection", connect_slowly):
        yield connecting, let_it_connect


@pytest.mark.parametrize("server_is_down", [False, True])
def test_close_while_waiting_to_reconnect(server_is_down):
    """close() used to raise here, and left the other subscriptions' threads running.
    After it, the client must work again."""

    def send_an_event(ws):
        _send_event(ws, _accept(ws), "after closing")

    with _client_waiting_to_reconnect(send_an_event, server_is_down=server_is_down) as (
        gql,
        events,
        recover,
    ):
        threads = [gql.sub_router_thread, gql.sub_pingpong_thread]
        threads += [sub["thread"] for sub in gql.subs.values()]

        gql.close()

        assert gql._conn is None
        assert not any(thread.is_alive() for thread in threads)

        recover()
        gql.subscribe("subscription { thing { id } }", callback=events.put)
        assert events.get(timeout=5) == "after closing"


def test_server_that_never_answers_is_given_up():
    """Connecting had no limit, so a hung server kept the client from ever reaching a
    healthy one behind the same address."""
    close_now = threading.Event()

    def shut_down(ws):
        _accept(ws)
        close_now.wait(5)
        ws.close(1001, "Server shutting down")

    def send_an_event(ws):
        _send_event(ws, _accept(ws), "from the healthy one")

    with (
        _subscribed_client(shut_down, send_an_event) as (gql, events),
        socket.create_server(("127.0.0.1", 0)) as hung_server,
    ):
        healthy = gql.environments["local"]["wss"]
        hung = f"ws://127.0.0.1:{hung_server.getsockname()[1]}"
        gql.addEnvironment("local", wss=hung, timeoutWebsocket=0.3)
        close_now.set()
        hung_server.settimeout(5)
        connection, _ = hung_server.accept()  # and nothing answers on it
        with connection:
            gql.addEnvironment("local", wss=healthy)
            assert events.get(timeout=5) == "from the healthy one"


def test_close_does_not_wait_long_for_a_server_that_stopped_answering():
    """Kubernetes kills a worker that takes half a minute to stop."""
    stopped_answering, closed = threading.Event(), threading.Event()

    def stop_answering(ws):
        _accept(ws)
        with ws.protocol_mutex:  # its own thread can't answer the close frame now
            stopped_answering.set()
            closed.wait(8)

    with _subscribed_client(stop_answering) as (gql, _):
        assert stopped_answering.wait(5)
        start = time.monotonic()
        gql.close()
        took = time.monotonic() - start
        closed.set()

        assert took < 6


def test_close_while_a_connection_is_being_opened():
    """The router finished opening it after close() had cleaned up, so it stayed open."""
    with _subscribed_client(_accept, _accept) as (gql, _):
        with _slow_connections() as (connecting, let_it_connect):
            gql.resetSubsConnection()
            assert connecting.wait(5)
            closing = threading.Thread(target=gql.close, daemon=True)
            closing.start()
            closing.join(0.2)
            let_it_connect.set()
            closing.join(5)

        assert not closing.is_alive()
        assert gql._conn is None


def test_unsubscribing_while_disconnected_is_final():
    """It used to raise, and the subscription came back with the next connection."""

    def send_an_event(ws):
        _send_event(ws, _accept(ws), "for the one that is left")

    with _client_waiting_to_reconnect(send_an_event) as (gql, events, recover):
        gql._conn.shutdown()
        gql.subs["1"]["unsub"]()
        recover()

        assert events.get(timeout=5) == "for the one that is left"
        assert list(gql.subs) == ["2"]


def test_unsubscribing_during_a_reconnect_is_final():
    """The router had already noted which subscriptions to restore, so one cancelled
    right then came back."""

    def send_an_event(ws):
        _send_event(ws, _accept(ws), "for the first one")

    with _subscribed_client(_accept, send_an_event) as (gql, events):
        gql.subscribe("subscription { other { id } }", callback=events.put)
        send_subscribe = gql._start

        def cancel_the_second_one_first(sub, conn):
            gql.subs["2"]["unsub"]()
            send_subscribe(sub, conn)

        with patch.object(gql, "_start", cancel_the_second_one_first):
            gql.resetSubsConnection()
            assert events.get(timeout=5) == "for the first one"

        assert list(gql.subs) == ["1"]


def test_unsubscribing_while_it_is_requested_again_reaches_the_server():
    """The cancellation goes out just before the new request, which would leave the
    server sending events that nobody receives."""
    after_the_request = queue.Queue()

    def read_on(ws):
        _accept(ws)
        after_the_request.put(json.loads(ws.recv()))

    with _subscribed_client(_accept, read_on) as (gql, _):
        send_subscribe = gql._start

        def cancel_it_first(sub, conn):
            sub["unsub"]()
            send_subscribe(sub, conn)

        with patch.object(gql, "_start", cancel_it_first):
            gql.resetSubsConnection()
            assert after_the_request.get(timeout=5) == {"id": "1", "type": "complete"}


def test_reconnecting_keeps_pending_events_and_one_callback_at_a_time():
    """Each reconnect used to start a new thread per subscription. A slow callback then
    ran twice at once, and the events waiting behind it were lost."""
    callback_started, let_it_finish = threading.Event(), threading.Event()
    received = queue.Queue()

    def send_two_and_close(ws):
        sub_id = _accept(ws)
        _send_event(ws, sub_id, "slow")
        _send_event(ws, sub_id, "waiting")
        callback_started.wait(5)
        ws.close(1001, "Server shutting down")

    def send_another(ws):
        _send_event(ws, _accept(ws), "after reconnecting")
        let_it_finish.set()

    def slow_callback(event):
        callback_started.set()
        let_it_finish.wait(5)
        received.put((event, threading.current_thread()))

    with _subscribed_client(send_two_and_close, send_another, callback=slow_callback):
        events, threads = zip(*(received.get(timeout=5) for _ in range(3)))

    assert events == ("slow", "waiting", "after reconnecting")
    assert len(set(threads)) == 1


def test_subscribing_during_a_reconnect_waits_for_it():
    """It used to open a connection of its own, and the two cut each other off."""

    def send_an_event_to_each(ws):
        _send_event(ws, _accept(ws), "first")
        _send_event(ws, _next_subscription(ws), "second")

    with _subscribed_client(_accept, send_an_event_to_each) as (gql, events):
        with _slow_connections() as (connecting, let_it_connect):
            gql.resetSubsConnection()
            assert connecting.wait(5)
            gql.subscribe("subscription { other { id } }", callback=events.put)
            let_it_connect.set()

            assert {events.get(timeout=5), events.get(timeout=5)} == {"first", "second"}


def test_subscribing_before_the_server_acknowledges_waits_for_it():
    """The protocol lets a server drop a client that asks for something that early."""
    handshake_started, subscribed = threading.Event(), threading.Event()
    asked_early = queue.Queue()

    def acknowledge_late(ws):
        ws.recv()  # connection_init
        handshake_started.set()
        subscribed.wait(5)
        asked_early.put(_message_soon(ws))
        ws.send('{"type":"connection_ack"}')
        _send_event(ws, _next_subscription(ws), "first")
        _send_event(ws, _next_subscription(ws), "second")

    with _subscribed_client(_accept, acknowledge_late) as (gql, events):
        gql.resetSubsConnection()
        assert handshake_started.wait(5)
        gql.subscribe("subscription { other { id } }", callback=events.put)
        subscribed.set()

        assert asked_early.get(timeout=5) is None
        assert {events.get(timeout=5), events.get(timeout=5)} == {"first", "second"}


def test_losing_the_connection_during_a_subscribe_is_retried():
    """subscribe() used to raise, although the subscription stayed registered."""

    def send_an_event_to_each(ws):
        _send_event(ws, _accept(ws), "first")
        _send_event(ws, _next_subscription(ws), "second")

    with _subscribed_client(_accept, send_an_event_to_each) as (gql, events):
        with patch.object(gql._conn, "send", side_effect=BrokenPipeError(32, "pipe")):
            gql.subscribe("subscription { other { id } }", callback=events.put)

        assert {events.get(timeout=5), events.get(timeout=5)} == {"first", "second"}


def test_late_failure_on_a_replaced_connection_is_ignored():
    """The client reconnected while the request was still going out on the old
    connection. Its failure used to make a healthy client reconnect once more."""

    def send_an_event_to_each(ws):
        _send_event(ws, _accept(ws), "first")
        _send_event(ws, _next_subscription(ws), "second")

    with _subscribed_client(_accept, send_an_event_to_each) as (gql, events):

        def fail_once_replaced(sub, conn):
            gql.resetSubsConnection()
            deadline = time.time() + 5
            while gql._conn in (conn, None) or gql.wss_conn_halted:
                assert time.time() < deadline, "the client did not reconnect"
                time.sleep(0.01)
            raise BrokenPipeError(32, "Broken pipe")

        with patch.object(gql, "_start", fail_once_replaced):
            gql.subscribe("subscription { other { id } }", callback=events.put)

        assert gql.wss_conn_halted is False
        assert {events.get(timeout=5), events.get(timeout=5)} == {"first", "second"}


def test_request_sent_before_its_thread_started_is_restored():
    let_it_start = threading.Event()
    subscription_loop = GraphQLClient._subscription_loop

    def start_late(self, *args):
        let_it_start.wait(5)
        subscription_loop(self, *args)

    def send_an_event(ws):
        _send_event(ws, _accept(ws), "after reconnecting")
        let_it_start.set()

    with patch.object(GraphQLClient, "_subscription_loop", start_late):
        with _subscribed_client(_accept, send_an_event) as (gql, events):
            gql.resetSubsConnection()
            assert events.get(timeout=5) == "after reconnecting"


def test_subscription_ended_by_the_server_is_not_requested_again():
    """Its last message can still be waiting behind a slow callback when the client
    reconnects. Requesting it again would leave the server sending to nobody."""
    callback_started, let_it_finish = threading.Event(), threading.Event()
    received, asked_again = queue.Queue(), queue.Queue()

    def send_one_complete_and_close(ws):
        sub_id = _accept(ws)
        _send_event(ws, sub_id, "last one")
        ws.send(json.dumps({"id": sub_id, "type": "complete"}))
        callback_started.wait(5)
        ws.close(1001, "Server shutting down")

    def note_the_next_request(ws):
        ws.recv()  # connection_init
        ws.send('{"type":"connection_ack"}')
        asked_again.put(_message_soon(ws))

    def slow_callback(event):
        callback_started.set()
        let_it_finish.wait(5)
        received.put(event)

    with _subscribed_client(
        send_one_complete_and_close, note_the_next_request, callback=slow_callback
    ):
        assert asked_again.get(timeout=5) is None
        let_it_finish.set()
        assert received.get(timeout=5) == "last one"


def test_failing_error_callback_does_not_silence_the_subscription():
    """It used to end the subscription's thread."""

    def send_an_error_then_an_event(ws):
        sub_id = _accept(ws)
        payload = {"data": None, "errors": [{"message": "one bad event"}]}
        ws.send(json.dumps({"id": sub_id, "type": "next", "payload": payload}))
        _send_event(ws, sub_id, "after the error")

    def fail(message):
        raise ValueError("bug in the error callback")

    with _subscribed_client(send_an_error_then_an_event, on_error_callback=fail) as (
        _,
        events,
    ):
        assert events.get(timeout=5) == "after the error"


def test_subscribing_again_after_a_failed_connection():
    """The connection that failed stayed in place, so the next subscribe() used it."""

    def reject(ws):
        ws.recv()  # connection_init
        ws.close(4403, "Forbidden")

    def send_an_event(ws):
        _send_event(ws, _accept(ws), "second time lucky")

    with _subscribed_client(reject, send_an_event) as (gql, events):
        assert gql.subs == {}
        gql.subscribe("subscription { thing { id } }", callback=events.put)
        assert events.get(timeout=5) == "second time lucky"


def test_unsubscribing_from_its_own_callback_leaves_the_others_running():
    """The router waits while a subscription is being cancelled. Here it used to wait
    forever, so no subscription received anything again."""

    def send_to_both(ws):
        first, second = _accept(ws), _next_subscription(ws)
        _send_event(ws, second, "the only one it wants")
        ws.recv()  # its cancellation
        _send_event(ws, first, "still receiving")

    with _subscribed_client(send_to_both) as (gql, events):
        gql.subscribe(
            "subscription { other { id } }",
            callback=lambda _: gql.subs["2"]["unsub"](),
        )
        assert events.get(timeout=5) == "still receiving"


def test_variables_that_cannot_be_sent_leave_nothing_registered():
    """The subscription stayed registered, and crashed the router on the next reconnect."""
    with _subscribed_client(_accept) as (gql, _):
        with pytest.raises(TypeError):
            gql.subscribe("subscription { other { id } }", variables={"x": object()})
        assert list(gql.subs) == ["1"]


def test_subscribing_with_an_id_in_use_replaces_that_subscription():
    """Its thread used to go on, and the server got two requests for the same id. The
    old one's cancel function must not touch the one that took its place."""
    messages = queue.Queue()

    def send_to_the_new_one(ws):
        _accept(ws)
        messages.put(json.loads(ws.recv()))
        sub_id = _next_subscription(ws)
        messages.put(_message_soon(ws))
        _send_event(ws, sub_id, "to the new one")

    with _subscribed_client(send_to_the_new_one) as (gql, events):
        old = gql.subs["1"]
        gql.subscribe("subscription { other { id } }", callback=events.put, _id="1")
        old["unsub"]()
        old["thread"].join(2)
        still_running = old["thread"].is_alive()
        old["kill"] = True  # its thread would keep a failed test run from finishing

        assert not still_running
        assert messages.get(timeout=5) == {"id": "1", "type": "complete"}
        assert messages.get(timeout=5) is None
        assert events.get(timeout=5) == "to the new one"


def test_replaced_subscription_whose_thread_starts_late_takes_no_events():
    """It used to look its subscription up by id, and found the new one."""
    replaced = threading.Event()
    taken = queue.Queue()
    subscription_loop = GraphQLClient._subscription_loop

    def start_the_first_one_late(self, _cb, *args):
        if _cb == taken.put:
            replaced.wait(5)
        subscription_loop(self, _cb, *args)

    def send_many_to_the_new_one(ws):
        _accept(ws)
        sub_id = _next_subscription(ws)
        for n in range(20):
            _send_event(ws, sub_id, n)

    with patch.object(GraphQLClient, "_subscription_loop", start_the_first_one_late):
        with _subscribed_client(send_many_to_the_new_one, callback=taken.put) as (
            gql,
            events,
        ):
            old = gql.subs["1"]
            query = "subscription { other { id } }"
            gql.subscribe(query, callback=events.put, _id="1")
            replaced.set()
            received = [events.get(timeout=5) for _ in range(20)]
            old["kill"] = True  # its thread would keep a failed test run from finishing

            assert received == list(range(20))
            assert taken.empty()


def test_sub_routing_loop_keeps_the_subscription_that_took_a_cancelled_ones_id(
    routing_client,
):
    """Workers cancel a subscription and subscribe again with the same id. The router
    may be cleaning up after the old one right then."""
    gql = routing_client
    new = {"kill": False, "running": True, "starting": False}
    old_thread = MagicMock()
    old_thread.join.side_effect = lambda _: gql.subs.update({"listener": new})
    old = {"kill": True, "running": True, "starting": False, "thread": old_thread}
    gql.subs = {"listener": old}

    def _recv_then_close():
        gql.closing = True
        return _text(b'{"type":"pong"}')

    gql._conn.recv_data.side_effect = _recv_then_close
    _run_routing_loop(gql)

    assert gql.subs == {"listener": new}


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
@pytest.mark.filterwarnings("ignore:.*fork.*:DeprecationWarning")
def test_child_of_a_fork_during_a_subscribe_can_subscribe(routing_client):
    """Planner workers fork while the client is live. The child would wait forever for
    a thread that only its parent has."""
    gql = routing_client
    subscribing, forked = threading.Event(), threading.Event()

    def hold_the_lock():
        with gql._sub_lock:
            subscribing.set()
            forked.wait(5)

    thread = threading.Thread(target=hold_the_lock, daemon=True)
    thread.start()
    assert subscribing.wait(5)

    child = os.fork()
    if child == 0:
        os._exit(0 if gql._sub_lock.acquire(timeout=2) else 1)
    forked.set()

    assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 0


def test_closing_a_connection_leaves_its_replacement_alone(routing_client):
    """The router can finish reconnecting while close() is still closing the old one."""
    gql = routing_client
    replacement = MagicMock()
    gql._conn.shutdown.side_effect = lambda: setattr(gql, "_conn", replacement)

    gql._close_conn()

    assert gql._conn is replacement


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.parametrize("router_stopped", [False, True])
def test_reset_reconnects_and_restores_the_subscriptions(router_stopped):
    """With the router stopped, resetSubsConnection() used to start the same thread
    again, which Python does not allow: it logged "Failed connecting" however healthy
    the server was."""

    def stay_quiet(ws):
        _accept(ws)

    def send_an_event(ws):
        _send_event(ws, _accept(ws), "after the reset")

    with _subscribed_client(stay_quiet, send_an_event) as (gql, events):
        if router_stopped:
            with patch.object(gql, "_recv", side_effect=SystemExit):
                gql.sub_router_thread.join(5)
            assert not gql.sub_router_thread.is_alive()

        assert gql.resetSubsConnection() is True
        assert events.get(timeout=5) == "after the reset"


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_subscribing_starts_another_router_if_it_stopped():
    """It used to log "Failed connecting" and return None, with a healthy server. The
    subscriptions it already had must come back too."""

    def send_an_event_to_each(ws):
        _send_event(ws, _accept(ws), "the one it had")
        _send_event(ws, _next_subscription(ws), "the new one")

    with _subscribed_client(_accept, send_an_event_to_each) as (gql, events):
        with patch.object(gql, "_recv", side_effect=SystemExit):
            gql.sub_router_thread.join(5)
        gql._close_conn()

        gql.subscribe("subscription { other { id } }", callback=events.put)
        received = {events.get(timeout=5), events.get(timeout=5)}
        assert received == {"the one it had", "the new one"}


def test_closing_during_a_subscribe_closes_it_too():
    """close() found nothing to close yet, and the client was running after it."""
    with _subscribed_client(_accept, _accept) as (gql, events):
        gql.close()
        with _slow_connections() as (connecting, let_it_connect):
            query = "subscription { thing { id } }"
            subscribing = threading.Thread(target=gql.subscribe, args=(query,))
            subscribing.start()
            assert connecting.wait(5)
            closing = threading.Thread(target=gql.close, daemon=True)
            closing.start()
            closing.join(0.2)
            let_it_connect.set()
            subscribing.join(5)
            closing.join(5)

        assert not closing.is_alive()
        assert gql._conn is None and gql.sub_router_thread is None and gql.subs == {}


def test_subscribing_while_closing_is_refused(routing_client):
    """Its thread would have nobody to serve it, and would keep the process alive."""
    gql = routing_client
    gql.closing = True

    assert gql.subscribe("subscription { thing { id } }") is None
    assert gql.subs == {}


def test_reset_during_a_reconnect_does_not_fail(routing_client):
    """Between closing the old socket and opening the new one, self._conn is None."""
    gql = routing_client
    gql._conn = None
    gql.sub_router_thread = threading.current_thread()  # alive, busy reconnecting

    assert gql.resetSubsConnection() is True


def test_handshake_closed_by_the_server_says_why():
    """A server that closes instead of acknowledging the connection must not look
    like one that sent invalid JSON."""

    def reject(ws):
        ws.recv()  # connection_init
        ws.close(4403, "Forbidden")

    Singleton._instances.pop(GraphQLClient, None)
    gql = GraphQLClient()
    with _ws_server(reject) as url:
        gql.addEnvironment("local", url="http://ex", wss=url, default=True)
        gql._conn = websocket.create_connection(
            url, subprotocols=["graphql-transport-ws"]
        )
        with pytest.raises(
            websocket.WebSocketConnectionClosedException,
            match="close frame 4403: Forbidden",
        ):
            gql._conn_init()
        gql._close_conn()
    Singleton._instances.pop(GraphQLClient, None)


def test_ping_pong_connection_reset_logged_as_warning(routing_client):
    """OPS-3616: ConnectionResetError from send in _ping_pong is transient — log at
    WARNING (not ERROR+traceback) and set wss_conn_halted to trigger reconnection.
    The send error must be classified like recv transient errors (OPS-3485)."""
    gql = routing_client
    gql.pingIntervalTime = -1  # ping every iteration, independent of the clock

    send_called = [0]

    def send_effect(data):
        send_called[0] += 1
        if send_called[0] == 1:
            raise ConnectionResetError(104, "Connection reset by peer")
        return None

    gql._conn.send.side_effect = send_effect

    with (
        patch(
            "time.sleep",
            side_effect=_stop_ping_after(gql, lambda: send_called[0] >= 1),
        ),
        _capture_logs() as records,
    ):
        _run_ping_pong(gql)

    assert gql.wss_conn_halted is True
    assert send_called[0] == 1
    assert any(
        level == LogLevel.WARNING
        and "WSS ping send failed" in msg
        and "ConnectionResetError" in msg
        for level, msg in records
    )
    assert not any(
        level == LogLevel.ERROR and "error trying to send ping" in msg
        for level, msg in records
    )


def test_ping_pong_bad_file_descriptor_logged_as_warning(routing_client):
    """FEMSA-80: OSError(EBADF) from a ping send is the same dead socket as on
    recv — WARNING and halt, not ERROR."""
    gql = routing_client
    gql.pingIntervalTime = -1  # ping every iteration, independent of the clock

    sent = [0]

    def send_effect(data):
        sent[0] += 1
        raise OSError(errno.EBADF, "Bad file descriptor")

    gql._conn.send.side_effect = send_effect

    with (
        patch("time.sleep", side_effect=_stop_ping_after(gql, lambda: sent[0] >= 1)),
        _capture_logs() as records,
    ):
        _run_ping_pong(gql)

    assert gql.wss_conn_halted is True
    assert any(
        level == LogLevel.WARNING and "WSS ping send failed" in msg
        for level, msg in records
    )
    assert not any(
        level == LogLevel.ERROR and "error trying to send ping" in msg
        for level, msg in records
    )


def test_ping_pong_unexpected_error_logged_as_error(routing_client):
    """A non-transient error from _ping_pong send must still surface at ERROR
    level (and halt)."""
    gql = routing_client
    gql.pingIntervalTime = -1  # ping every iteration, independent of the clock

    sent = [0]

    def send_effect(data):
        sent[0] += 1
        raise ValueError("unexpected ping send failure")

    gql._conn.send.side_effect = send_effect

    with (
        patch("time.sleep", side_effect=_stop_ping_after(gql, lambda: sent[0] >= 1)),
        _capture_logs() as records,
    ):
        _run_ping_pong(gql)

    assert gql.wss_conn_halted is True
    assert any(
        level == LogLevel.ERROR and "error trying to send ping" in msg
        for level, msg in records
    )


def test_ping_pong_send_failure_on_replaced_socket_does_not_halt(routing_client):
    """A ping send that fails on a socket the router already replaced (reconnect
    finished mid-send) must not halt the new connection or log anything."""
    gql = routing_client
    gql.pingIntervalTime = -1  # ping every iteration, independent of the clock
    old_conn = gql._conn
    new_conn = MagicMock()

    def send_effect(data):
        gql._conn = new_conn  # router's reconnect swaps the socket mid-send
        raise websocket.WebSocketConnectionClosedException("socket is already closed.")

    old_conn.send.side_effect = send_effect

    with (
        patch(
            "time.sleep",
            side_effect=_stop_ping_after(gql, lambda: new_conn.send.call_count >= 1),
        ),
        _capture_logs() as records,
    ):
        _run_ping_pong(gql)

    assert gql.wss_conn_halted is False
    assert old_conn.send.call_count == 1
    assert new_conn.send.call_count >= 1
    assert not any("ping" in msg for level, msg in records)


def test_ping_pong_skips_while_socket_is_cleared(routing_client):
    """Between closing the old socket and opening a new one, self._conn is None;
    the ping thread must skip rather than log an AttributeError at ERROR."""
    gql = routing_client
    gql.pingIntervalTime = -1  # ping every iteration, independent of the clock
    gql._conn = None
    turns = itertools.count(1)

    with (
        patch("time.sleep", side_effect=_stop_ping_after(gql, lambda: next(turns) > 2)),
        _capture_logs() as records,
    ):
        _run_ping_pong(gql)

    assert gql.wss_conn_halted is False
    assert not any(level == LogLevel.ERROR for level, msg in records)


def test_addenvironment_reregister_preserves_wss():
    """OPS-3496: re-registering an existing environment without `wss` (as a library
    configuring the shared Singleton client does) must NOT wipe the previously-set
    wss/url/headers/post_timeout. The clobber is what reset ws_url to None and crashed
    the live reconnect loop. Provided fields still override; omitted fields are kept."""
    Singleton._instances.pop(GraphQLClient, None)
    gql = GraphQLClient()
    gql.addEnvironment(
        "prod",
        url="http://api",
        wss="ws://live",
        headers={"Authorization": "Bearer host"},
        post_timeout=120,
        default=True,
    )
    # A second consumer re-registers the same env without wss (the OPS-3496 trigger):
    gql.addEnvironment(
        "prod", url="http://api", headers={"Authorization": "Bearer other"}
    )
    env = gql.environments["prod"]
    assert env["wss"] == "ws://live", "wss must survive re-registration"
    assert env["post_timeout"] == 120, "post_timeout must survive re-registration"
    assert env["headers"]["Authorization"] == "Bearer other", (
        "explicitly provided fields must still override"
    )
    Singleton._instances.pop(GraphQLClient, None)


def test_new_conn_returns_false_when_wss_missing():
    """OPS-3496: _new_conn must fail gracefully (log ERROR, return False) instead of
    raising TypeError inside websocket.create_connection when wss is None."""
    Singleton._instances.pop(GraphQLClient, None)
    gql = GraphQLClient()
    gql.addEnvironment("no-wss", url="http://api", wss=None, default=True)
    with _capture_logs() as records:
        result = gql._new_conn()
    assert result is False
    assert any(level == LogLevel.ERROR for level, _ in records)
    Singleton._instances.pop(GraphQLClient, None)


def test_new_conn_returns_false_when_no_environment():
    """OPS-3496: _new_conn must not raise AttributeError when no environment is set;
    it returns False and logs an ERROR so the router thread survives."""
    Singleton._instances.pop(GraphQLClient, None)
    gql = GraphQLClient()
    with _capture_logs() as records:
        result = gql._new_conn()
    assert result is False
    assert any(level == LogLevel.ERROR for level, _ in records)
    Singleton._instances.pop(GraphQLClient, None)


def test_new_conn_closes_previous_connection_on_reconnect():
    """A reconnect must cleanly close the previous socket before opening a new one,
    so the stitchex server receives a FIN and tears down the stale subscription.
    Previously _new_conn abandoned the old self._conn (half-open socket leak) and
    the server kept fanning subscription data into it until it OOMed."""
    Singleton._instances.pop(GraphQLClient, None)
    gql = GraphQLClient()
    gql.addEnvironment("reconnect-test", url="http://ex", wss="ws://ex", default=True)
    old_conn = MagicMock()
    gql._conn = old_conn
    new_conn = MagicMock()

    with (
        patch(
            "pygqlc.GraphQLClient.websocket.create_connection",
            return_value=new_conn,
        ),
        patch.object(gql, "_conn_init"),
    ):
        result = gql._new_conn()

    assert result is True
    old_conn.close.assert_called_once()
    assert gql._conn is new_conn, "the new connection must replace the old one"
    Singleton._instances.pop(GraphQLClient, None)


def test_multiple_subscriptions_share_one_connection():
    """graphql-transport-ws multiplexes every subscription over a SINGLE socket,
    keyed by id. subscribe() opens the connection only when self._conn is unset
    (the `if not self._conn` guard), so the 2nd/3rd/... subscriptions reuse it and
    never call _new_conn. This guards the close-on-reconnect fix: _close_conn must
    never tear down a live connection that still has active subscriptions on it."""
    Singleton._instances.pop(GraphQLClient, None)
    gql = GraphQLClient()
    gql.addEnvironment("multisub-test", url="http://ex", wss="ws://ex", default=True)
    gql.subs = {}
    gql.poll_interval = 0
    created = []

    def make_conn(*_args, **_kwargs):
        conn = MagicMock(name=f"conn{len(created)}")
        created.append(conn)
        return conn

    with (
        patch(
            "pygqlc.GraphQLClient.websocket.create_connection", side_effect=make_conn
        ) as create_connection,
        # Keep it hermetic: don't spawn the router/ping/per-sub threads or send frames.
        patch.object(gql, "_conn_init"),
        patch.object(gql, "_subscription_loop"),
        patch.object(gql, "_start"),
    ):
        gql.subscribe("subscription { a }", callback=lambda _m: None)
        gql.subscribe("subscription { b }", callback=lambda _m: None)
        gql.subscribe("subscription { c }", callback=lambda _m: None)

    assert create_connection.call_count == 1, "all subscriptions share ONE socket"
    assert len(gql.subs) == 3, "all three subscriptions must be active"
    assert created[0].close.call_count == 0, (
        "the live shared connection must not be closed while subscriptions are active"
    )
    gql.closing = True
    Singleton._instances.pop(GraphQLClient, None)

"""GraphQL client implementation

This module has the general purpose of defining the GraphQLClient class
and all its methods.

GQLResponse (type variable): [data[field(string)], errors[message(string),
 field?(string)]
"""

import asyncio
import errno
import os
import traceback
import weakref
import time
import threading
from functools import lru_cache
import websocket
import httpx
import pydash as py_
import orjson
import logging
from pygqlc.helper_modules.Singleton import Singleton
from pygqlc.logging import log, LogLevel
from pygqlc.hooks import notify_subscription_message, observed_operation
from tenacity import retry, retry_if_result, stop_after_attempt, wait_random
from .MutationBatch import MutationBatch

# Set httpx logger to WARNING level to reduce HTTP request logs
logging.getLogger("httpx").setLevel(logging.WARNING)

GQL_WS_SUBPROTOCOL = "graphql-transport-ws"

# Sentinel for addEnvironment: an argument left unset keeps the environment's
# previous value on re-registration instead of overwriting it. (OPS-3496)
_KEEP = object()

# Transient websocket errors that should trigger a calm reconnect (WARNING), not an ERROR+traceback.
TRANSIENT_WS_ERRORS = (
    ConnectionResetError,
    BrokenPipeError,
    ConnectionAbortedError,
    websocket.WebSocketConnectionClosedException,
)

# Errnos Python leaves as a bare OSError (no Connection* subclass). They mean
# the fd is already gone: the peer closed, or another thread closed it, and
# websocket-client's close-frame reply then fails in sock.send. ECONNRESET is
# usually promoted to ConnectionResetError; a bare OSError with that errno
# (copied or assigned after construction) is the same teardown. (FEMSA-80)
_DEAD_SOCKET_ERRNOS = frozenset({errno.EBADF, errno.ENOTCONN, errno.ECONNRESET})


def _is_transient_ws_error(exc):
    if isinstance(exc, TRANSIENT_WS_ERRORS):
        return True
    return isinstance(exc, OSError) and exc.errno in _DEAD_SOCKET_ERRNOS


def _close_reason(payload):
    """What a CLOSE frame says: a 2-byte code, then an optional text."""
    if not payload:
        return "close frame without a code"
    code = int.from_bytes(payload[:2], "big")
    reason = payload[2:].decode("utf-8")
    return f"close frame {code}: {reason}" if reason else f"close frame {code}"


class _RequestSentTrace:
    """httpcore `trace` callback that records whether the request was written
    in full (the end of the body for HTTP/1.1, END_STREAM for HTTP/2). A server
    cannot run a request whose last bytes never left the client, so a transport
    failure before that point is safe to send again, even for a mutation. After
    it, the server may have committed the request, so the failure is raised."""

    def __init__(self):
        self.sent = False

    def __call__(self, name, _info):
        if name.endswith(".send_request_body.complete"):
            self.sent = True


class _AsyncRequestSentTrace(_RequestSentTrace):
    """The same callback for `httpx.AsyncClient`, which awaits it."""

    async def __call__(self, name, info):
        super().__call__(name, info)


# * Custom Exception class for GraphQL responses


class GQLResponseException(Exception):
    """Custom GraphQL exception for query/mutation execution errors.

    Attributes:
        status_code (int): HTTP status code of the response
        query (str): GraphQL query or mutation that caused the error
        variables (dict): Variables used in the query/mutation
        response_body (str): Raw response body from the server
    """

    def __init__(
        self,
        message: str,
        status_code: int,
        query: str,
        variables: dict | None = None,
        response_body: str = "",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.query = query
        self.variables = variables
        self.response_body = response_body


def is_ws_payloadErrors_msg(message):
    return bool(py_.get(message, "payload.errors"))


def is_ws_connection_init_msg(message):
    data = py_.get(message, "payload.data", {})
    if not data:
        return False  # may have an error, but is not connection init message
    keys = list(data.keys())
    if keys and data[keys[0]] is None:
        # this message is a connection init one,
        # with the shape: {data: {datumCreatedOrSomething: None}}
        return True
    return False


def has_errors(result):
    """This function checks if a GqlResponse has any errors.

    Args:
        result (GqlResponse):  [data, errors]

    Returns:
        (boolean): Returns `True` if a transaction has at least one error.
    """
    _, errors = result
    return bool(errors)


def request_body(
    query: str, variables: dict | None, operation_name: str | None
) -> dict:
    """POST body for a GraphQL request. `operationName` is sent only when given,
    so single-operation requests keep the body servers have always received."""
    body = {"query": query, "variables": variables}
    if operation_name is not None:
        body["operationName"] = operation_name
    return body


def exception_errors(error: Exception) -> list[dict]:
    """Build the `errors` payload for an exception raised while executing.

    Some transport failures carry an empty message, so `str(error)` is "".
    httpx timeouts and connection resets are the common ones —
    `str(httpx.ReadTimeout(""))` is "". Reporting those as `[{"message": ""}]`
    hides what actually failed, so fall back to `repr(error)` (which keeps the
    exception class name) whenever the message is blank.
    """
    return [{"message": str(error) or repr(error)}]


@lru_cache(maxsize=128)
def _data_flatten_cacheable(data_str, single_child):
    """Internal cacheable version of data_flatten using string representation of data.

    Args:
        data_str (str): String representation of data object
        single_child (bool): Whether to flatten if data has only one child

    Returns:
        The flattened data structure
    """
    data = orjson.loads(data_str)
    return _data_flatten_impl(data, single_child)


def _data_flatten_impl(data, single_child=False):
    """Implementation of data_flatten that works on data structures directly.

    Args:
        data (dict, list): The data of a GqlResponse.
        single_child (bool): Checks if the data has only one element.

    Returns:
        (dict): Returns a formatted data.
    """
    if isinstance(data, dict):
        keys = list(data.keys())
        if len(keys) == 1:
            return _data_flatten_impl(data[keys[0]], single_child)
        else:
            return data  # ! various elements, nothing to flatten
    elif single_child and isinstance(data, list):
        if len(data) == 1:
            return _data_flatten_impl(data[0], single_child)
        elif len(data) == 0:
            return None  # * Return none if no child was found
        else:
            return data
    else:
        return data  # ! not a dict, nothing to flatten


def data_flatten(data, single_child=False):
    """This function formats the data structure of a GqlResponse.

    Args:
        data (dict, list): The data of a GqlResponse.
        single_child (bool, optional): Checks if the data has only one element.
        Defaults to False.

    Returns:
        (dict): Returns a formatted data.
    """
    if data is None:
        return None

    # For simple types or non-serializable objects, use direct implementation
    if isinstance(data, (str, int, float, bool)) or not isinstance(data, (dict, list)):
        return data

    try:
        # For cacheable data structures, use the cached version with orjson
        # orjson doesn't have sort_keys parameter, but has OPT_SORT_KEYS option
        data_str = orjson.dumps(data, option=orjson.OPT_SORT_KEYS).decode("utf-8")
        return _data_flatten_cacheable(data_str, single_child)
    except (TypeError, ValueError):
        # Fall back to direct implementation for non-serializable data
        return _data_flatten_impl(data, single_child)


def safe_pop(data, index=0, default=None):
    """This function pops safetly a GqlResponse from a subscription queue.

    Args:
        data (list): Is the list of GqlResponse that caught the subscription.
        index (int, optional): Index of the subscription queue. Defaults to 0.
        default (None, optional): Define the default message. Defaults to None.

    Returns:
        [GqlResponse]: Returns the GqlResponse. If the subscription queue is
         empty, it returns the default message.
    """
    if data:
        return data.pop(index)
    else:
        return default


# Prepare common JSON structures for reuse
PING_JSON = orjson.dumps({"type": "ping"}).decode("utf-8")
CONNECTION_ACK_TYPE = "connection_ack"
PONG_TYPE = "pong"
NEXT_TYPE = "next"
ERROR_TYPE = "error"
COMPLETE_TYPE = "complete"


class GraphQLClient(metaclass=Singleton):
    """The GraphQLClient class follows the singleton design pattern. It can
    make a query, mutation or subscription from an api.

    Attributes:
        environments (dict): Dictonary with all envieroments. Defaults to
          empty dict.
        environment (dict): Dictionary with the data of the actual enviroment.
          Defaults to None.
        ws_url (string): String with the WSS url. Defaults to None.
        subs (dict): Dictionary with all active subscriptions in the instance.
          Defaults to empty dict.
        sub_counter (int): Count of active subscriptions in the instance.
          Defaults to 0.
        sub_router_thread (thread): Thread with all subscription logic.
          Defaults to None.
        wss_conn_halted (boolean): Checks if the wss connection is halted.
          Defaults to False.
        closing (boolean): Checks if all subscriptions were successfully closed.
          Defaults to False.
        unsubscribing (boolean): Checks if all subscriptions were successfully
          canceled. Defaults to False.
        websocket_timeout (int): seconds to wait for the server when connecting for
          subscriptions. Defaults to 60.

    Examples:
        >>> <With> clause:
          '''
          client = GraphQLClient()
          with client.enterEnvironment('dev') as gql:
              data, errors = gql.query('{lines(limit:2){id}}')
              # Process data and errors here
          '''
        >>> setEnvironment:
          '''
          client = GraphQLClient()
          client.addEnvironment('dev', "https://heineken.valiot.app/")
          client.addHeader(
              environment='dev',
              header={'Authorization': dev_token})
          data, errors = gql.query('{lines(limit:2){id}}')
          # Process data and errors here
          '''
    """

    # Reusable headers
    DEFAULT_HEADERS = {"Accept": "application/json", "Content-Type": "application/json"}

    def __init__(self):
        """Constructor of the GraphQlClient object."""
        # * query/mutation related attributes
        self.environments = {}
        self.environment = None
        # * wss/subscription related attributes:
        self.ws_url = None
        self._conn = None
        self.ack_timeout = 5
        self._subscription_running = False
        self.subs = {}  # * subscriptions running
        self.sub_counter = 0
        # Subscribing, requesting and resetting happen one at a time. Once the router
        # runs, only the router replaces the connection.
        self._sub_lock = threading.RLock()
        if hasattr(os, "register_at_fork"):  # not on Windows
            # A fork copies the lock as it is, maybe held by a thread the child lacks.
            os.register_at_fork(after_in_child=self._sub_lock._at_fork_reinit)
        self.sub_router_thread = None
        self.sub_pingpong_thread = None
        self.wss_conn_halted = False
        self.closing = False
        self.unsubscribing = False
        self.websocket_timeout = 60
        self.pingIntervalTime = 15
        self.pingTimer = time.time()

        # Setup common client parameters
        self.client_params = {"http2": True}
        self.async_client_params = {"http2": True}

        # Reuse HTTP client for better performance
        self._http_client = None
        self._thread_local = threading.local()
        # One async client PER EVENT LOOP: httpx.AsyncClient's pool primitives bind to
        # the loop that first uses them, so a client shared across loops fails with
        # "<asyncio.locks.Event ...> is bound to a different event loop" (e.g. a worker's
        # main loop plus a subscription thread running asyncio.run per callback).
        # Weak keys: a GC'd loop drops its client reference with it.
        self._async_clients = weakref.WeakKeyDictionary()

        # Configure sleep time for polling loops
        self.poll_interval = 0.005  # reduced from 0.01 for faster response

    # * with <Object> implementation
    def __enter__(self):
        return self

    def __exit__(self, type, value, traceback):
        self.environment = self.save_env  # restores environment
        return

    def enterEnvironment(self, name):
        """This function makes a safe access to an environment.

        Args:
            name (string): Name of the environment.

        Returns:
            (self): Returns self instance for the use with `with` keyword.
        """
        self.save_env = self.environment
        self.environment = name
        return self  # * for use with "with" keyword

    # * HIGH LEVEL METHODS ---------------------------------
    # TODO: Implement tenacity in query, mutation and subscription methods
    # @retry(
    #   retry=(retry_if_result(has_errors)),
    #   stop=stop_after_attempt(5),
    #   wait=wait_random(min=0.25, max=0.5))
    # def query_wrapper(self, query, variables=None):
    #   data = None
    #   errors = []
    #   try:
    #     result = self.execute(query, variables)
    #     data = result.get('data', None)
    #     errors = result.get('errors', [])
    #   except Exception as e:
    #     errors = [{'message': str(e)}]
    #   return data, errors

    # * Query high level implementation
    def query(
        self,
        query: str,
        variables: dict | None = None,
        flatten: bool = True,
        single_child: bool = False,
    ) -> tuple:
        """This function makes a query transaction to the actual environment.

        Args:
            query (string): GraphQL query instructions.
            variables (string, optional): Query variables. Defaults to None.
            flatten (bool, optional): Check if GraphQLResponse should be flatten or
             not. Defaults to True.
            single_child (bool, optional): Check if GraphQLResponse only has one
             element. Defaults to False.

        Returns:
            tuple: Tuple containing (data, errors) from the GraphQL response.
        """
        data = None
        errors = []
        try:
            response = self.execute(query, variables)
            if flatten:
                data = response.get("data", None)
            else:
                data = response
            errors = response.get("errors", [])
            if flatten and data is not None:
                data = data_flatten(data, single_child=single_child)
        except Exception as e:
            errors = exception_errors(e)
        return data, errors

    # * Query high level implementation
    def query_one(self, query: str, variables: dict | None = None) -> tuple:
        """This function makes a single child query.

        Args:
            query (string): GraphQL query instructions.
            variables (string, optional): Query variables. Defaults to None.


        Returns:
            tuple: Tuple containing (data, errors) from the GraphQL response.
        """
        return self.query(query, variables, flatten=True, single_child=True)

    def _get_messages(self, data: dict | None) -> list[dict]:
        """Gets the messages in a mutation. It normally simply takes the
        'messages' key, but if it is a mutation with labels it joins all
        """
        if not isinstance(data, dict):
            return []
        if "messages" in data:
            return data["messages"] or []
        messages = []
        for datum in data.values():
            if isinstance(datum, dict):
                messages.extend(datum.get("messages") or [])
        return messages

    # * Mutation high level implementation
    def mutate(
        self,
        mutation: str,
        variables: dict | None = None,
        flatten: bool = True,
        operation_name: str | None = None,
    ) -> tuple:
        """This function makes a mutation transaction to the actual environment.

        Args:
            mutation (string): GraphQL mutation instructions.
            variables (string, optional): Mutation variables. Defaults to None.
            flatten (bool, optional): Check if GraphQLResponse should be flatten or
             not. Defaults to True.
            operation_name (string, optional): Operation to run when the document
             defines several, e.g. a transaction's entry point. Defaults to None.

        Returns:
            tuple: Tuple containing (data, errors) from the GraphQL response.
        """
        response = {}
        data = None
        errors = []
        try:
            response = self.execute(mutation, variables, operation_name)
        except Exception as e:
            errors = exception_errors(e)
        finally:
            response_errors = response.get("errors", [])
            if response_errors:
                errors.extend(response_errors)
            if not errors:
                data = response.get("data", None)
                if flatten and data:
                    data = data_flatten(data)
                    data_messages = self._get_messages(data)
                    if data_messages:
                        errors.extend(data_messages)
        return data, errors

    # * Subscription high level implementation ******************

    def subscribe(
        self,
        query,
        variables=None,
        callback=None,
        flatten=True,
        _id=None,
        on_error_callback=None,
    ):
        """This functions makes a subscription to the actual environment.

        Args:
            query (string): Graphql subscription instructions.
            variables (string, optional): Subscription variables. Defaults to None.
            callback (function, optional): Trigger function of the subscription.
             Defaults to None.
            flatten (bool, optional): Check if GraphqlResponse should be flatten or
             not. Defaults to True.
            _id (int, optional): Subscription id. Defaults to None.

        Returns:
            (function): Cancels the subscription. None if it couldn't connect, or if
             the client is closing.
        """
        with self._sub_lock:
            if self.closing:
                log(LogLevel.WARNING, "The client is closing, not subscribing")
                return None
            # ! initialize websocket only once
            if self._conn or self._reconnecting():
                self._start_threads()  # in case one stopped for some reason
            elif not self._new_conn():
                log(LogLevel.ERROR, "Error creating WSS connection for subscription")
                return None
            if not _id:
                self.sub_counter += 1
                _id = str(self.sub_counter)
            replaced = self.subs.get(_id)
            if replaced and not replaced["kill"]:
                self._cancel(_id, replaced)
            unsubscribe = self._register(
                _id, query, variables, callback, flatten, on_error_callback
            )
            if not self._reconnecting():  # otherwise the router requests it
                self._request_all()
            return unsubscribe

    def _register(self, _id, query, variables, callback, flatten, on_error_callback):
        """Add a subscription and start its thread. Returns the function to cancel it."""
        _cb = callback if callback is not None else self._on_message
        payload = {"query": query, "variables": variables}
        request = {"id": _id, "type": "subscribe", "payload": payload}
        sub = {
            "running": False,
            "kill": False,
            "starting": True,
            "ended": False,  # the server sent its last message
            # Built here, so that variables that can't be sent fail before it's added
            "request": orjson.dumps(request).decode("utf-8"),
            "requested_on": None,  # the connection its request went out on
            "flatten": flatten,
            "queue": [],
            "runs": 0,
            "query": query,
            "variables": variables,
            "callback": callback,
            "on_error_callback": on_error_callback,
        }

        # ! Create unsubscribe function for this specific thread:
        # Both get the subscription itself, because another one can take its id.
        def unsubscribe():
            return self._unsubscribe(_id, sub)

        sub["unsub"] = unsubscribe
        sub["thread"] = threading.Thread(
            target=self._subscription_loop, args=(_cb, _id, on_error_callback, sub)
        )
        # Added once it's complete: the router may be going through them right now.
        self.subs[_id] = sub
        sub["thread"].start()
        return unsubscribe

    def _reconnecting(self):
        router = self.sub_router_thread
        return self.wss_conn_halted and router is not None and router.is_alive()

    def _unsubscribe(self, _id, sub):
        if self.subs.get(_id) is not sub:
            log(LogLevel.WARNING, "Subscription already cleared")
            return
        self.unsubscribing = True
        self._cancel(_id, sub)
        if sub["thread"] is not threading.current_thread():  # not its own callback
            sub["thread"].join()
        sub["running"] = False
        self.unsubscribing = False

    def _cancel(self, _id, sub):
        with self._sub_lock:
            sub["kill"] = True  # ends its thread
            try:
                self._stop(_id, sub)
            except (OSError, websocket.WebSocketException):
                log(LogLevel.WARNING, "WSS Pipe broken, nothing to stop")

    def _sub_routing_loop(self):
        log(LogLevel.SUCCESS, "first subscription, starting routing loop")
        last_reconnect_attempt = 0
        reconnect_delay = 1.0

        while not self.closing:
            if self.wss_conn_halted:
                # Rate limit reconnection attempts
                current_time = time.time()
                if current_time - last_reconnect_attempt >= reconnect_delay:
                    log(
                        LogLevel.WARNING,
                        "Connection halted, attempting reconnection...",
                    )
                    if self._new_conn():
                        self.wss_conn_halted = False
                        log(
                            LogLevel.SUCCESS,
                            "WSS Reconnection succeeded, attempting resubscription to lost subs",
                        )
                        if self._request_all():
                            log(LogLevel.INFO, "finished resubscriptions")
                        reconnect_delay = 1.0  # Reset delay on success
                    else:
                        # Use exponential backoff for reconnection attempts (up to 5 seconds)
                        reconnect_delay = min(reconnect_delay * 1.5, 5.0)
                    last_reconnect_attempt = current_time
                time.sleep(self.poll_interval)
                continue

            if self.unsubscribing:
                time.sleep(self.poll_interval)
                continue

            # Process terminated subscriptions
            for sub_id, sub in list(self.subs.items()):
                if (sub["kill"] or not sub["running"]) and not sub["starting"]:
                    # Don't block if thread is already dead
                    if sub["thread"].is_alive():
                        # Use timeout to avoid blocking indefinitely
                        sub["thread"].join(0.1)
                    with self._sub_lock:
                        # Another one may have taken its id in the meantime
                        if self.subs.get(sub_id) is sub:
                            del self.subs[sub_id]

            try:
                # Short, so this loop still notices a halt or an unsubscribe
                # while no message arrives.
                payload = self._recv(timeout=0.5)
                if not payload:
                    # Halting here would drop every subscription over a message
                    # that carries nothing.
                    log(LogLevel.DEBUG, "ignoring zero-length WSS frame")
                    continue
                message = orjson.loads(payload)
            except (TimeoutError, websocket.WebSocketTimeoutException):
                time.sleep(self.poll_interval)
                continue
            except Exception as e:
                if not self.closing:
                    if _is_transient_ws_error(e):
                        log(
                            LogLevel.WARNING,
                            f"WSS connection reset or closed by peer: {e!r}",
                        )
                    else:
                        log(LogLevel.ERROR, "Some error trying to receive WSS")
                    self.wss_conn_halted = True
                continue

            if not isinstance(message, dict):
                if not self.closing:
                    log(LogLevel.WARNING, "invalid WSS message, reconnecting")
                    self.wss_conn_halted = True
                continue

            message_type = message.get("type")
            if "id" in message:
                # if the message has an ID request, it will be handled by the _subscription_loop
                _id = message["id"]
                active_sub = self.subs.get(_id)
                # the connection may not be active due to:
                # 1. server error (incorrect ID sent)
                # 2. race condition (we closed connection, but a message was already on its way)
                if active_sub:
                    if message_type in (COMPLETE_TYPE, ERROR_TYPE):
                        active_sub["ended"] = True  # its thread may take a while
                    active_sub["queue"].append(message)
            elif message_type == CONNECTION_ACK_TYPE:
                pass  # Connection Ack with the server
            elif message_type == PONG_TYPE:
                pass
            else:
                log(LogLevel.WARNING, f"unknown msg type: {message}")

            # Use non-blocking sleep
            time.sleep(self.poll_interval)

    def _request_all(self):
        """Request every subscription that the current connection doesn't carry yet.

        Only the request depends on the connection. When it changes, the threads and
        the events they haven't processed yet stay as they are.

        Returns False if the connection was lost, so the next one has to start over.
        """
        with self._sub_lock:
            conn = self._conn
            for sub_id, sub in list(self.subs.items()):
                if sub["kill"] or sub["ended"] or sub["requested_on"] is conn:
                    continue
                try:
                    self._start(sub, conn)
                    if sub["kill"]:  # cancelled just now
                        self._stop(sub_id, sub)
                except (OSError, websocket.WebSocketException) as e:
                    # Raising would end the router thread, and nothing else reconnects.
                    if conn is self._conn:  # or it says nothing about the new one
                        log(
                            LogLevel.WARNING,
                            f"WSS connection lost while subscribing: {e!r}",
                        )
                        self.wss_conn_halted = True
                    return False
            return True

    def _subscription_loop(self, _cb, _id, _ecb, sub):
        sub.update({"running": True, "starting": False})
        while sub["running"]:
            if sub["kill"]:
                log(LogLevel.INFO, f"stopping subscription id={_id} on Unsubscribe")
                break

            # Get message without copying the queue
            message = safe_pop(sub["queue"])
            if not message:
                time.sleep(self.poll_interval)
                continue

            # Message type handling
            message_type = message.get("type")
            if message_type == NEXT_TYPE:
                pass  # continue with payload handling
            elif message_type == ERROR_TYPE:
                if _ecb:
                    self._run_error_callback(_ecb, message)
                log(
                    LogLevel.WARNING,
                    f"stopping subscription id={_id} on {message_type}",
                )
                break
            elif message_type == COMPLETE_TYPE:
                log(LogLevel.INFO, f"stopping subscription id={_id} on {message_type}")
                break
            else:
                log(LogLevel.WARNING, f"unknown msg type: {message}")
                continue

            # Payload handling
            if is_ws_payloadErrors_msg(message):
                if _ecb:
                    self._run_error_callback(_ecb, message)
                    continue
                log(LogLevel.ERROR, "Subscription message has payload Errors")
                log(LogLevel.ERROR, f"{message}")
            elif is_ws_connection_init_msg(message):
                # Subscription successfully initialized
                pass
            else:
                # Process message more efficiently
                notify_subscription_message(
                    sub.get("query"),
                    sub.get("variables"),
                    self.environment,
                    message.get("payload"),
                )
                gql_msg = self._clean_sub_message(sub, message)
                try:
                    _cb(gql_msg)  # execute callback function
                    # Increment counter without locking
                    sub["runs"] += 1
                except Exception as _e:
                    log(LogLevel.ERROR, f"Error on subscription callback")
                    sub_query = sub.get("query")
                    sub_variables = sub.get("variables")
                    if sub_query:
                        log(LogLevel.ERROR, f"subscription document: \n\t{sub_query}")
                    if sub_variables:
                        log(
                            LogLevel.ERROR,
                            f"subscription variables: \n\t{sub_variables}",
                        )
                    log(LogLevel.ERROR, traceback.format_exc())

        # Subscription stopped, update state atomically
        sub.update({"running": False, "kill": True})
        log(LogLevel.INFO, f"Subscription id={_id} stopped")

    def _run_error_callback(self, _ecb, message):
        try:
            _ecb(message)
        except Exception:
            # Raising would end the subscription's thread, and silence it.
            log(LogLevel.ERROR, "Error on subscription error callback")

    def _clean_sub_message(self, sub, message):
        data = py_.get(message, "payload", {})
        return data_flatten(data) if sub["flatten"] else data

    def _close_conn(self):
        """Best-effort close of the current WSS connection and clear the handle.

        Swallows errors because the socket may already be broken/half-open; the
        point is to send a FIN so the server tears down any stale subscription
        rather than orphaning the socket on reconnect.
        """
        conn = self._conn
        if conn is None:
            return
        try:
            conn.close()
            # close() does nothing once the server has sent a CLOSE frame, and the
            # socket would stay open until the garbage collector ran.
            conn.shutdown()
        except Exception as e:
            # Expected on an already-broken/half-open socket; the close is
            # best-effort, so log at debug and continue clearing the handle.
            log(LogLevel.DEBUG, f"Ignoring error closing stale WSS connection: {e}")
        if self._conn is conn:  # another thread may have replaced it meanwhile
            self._conn = None

    def _new_conn(self):
        # Close any previous connection before reconnecting; otherwise the old
        # socket lingers half-open on the server, which keeps pushing
        # subscription data into it forever.
        self._close_conn()
        if not self.environment:
            log(LogLevel.ERROR, "No environment set; cannot establish WSS connection")
            return False
        env = self.environments.get(self.environment)
        if not env:
            log(
                LogLevel.ERROR,
                f"Environment {self.environment} not registered; cannot establish WSS connection",
            )
            return False
        self.ws_url = env.get("wss")
        if not self.ws_url:
            log(
                LogLevel.ERROR,
                f"No WSS URL configured for environment {self.environment}; cannot establish WSS connection",
            )
            return False
        try:
            self._conn = websocket.create_connection(
                self.ws_url,
                timeout=self.websocket_timeout,
                subprotocols=[GQL_WS_SUBPROTOCOL],
            )
            self._conn_init()
            return True
        except Exception:
            log(LogLevel.ERROR, f"Failed connecting to {self.ws_url}")
            self._close_conn()
            return False

    def close(self):
        """This function ends and resets all subscriptions and related attributes
        to their default values.
        """
        # ! ask subscription message router to stop
        self.closing = True
        self._close_conn()  # wakes the router if it's waiting for a message
        with self._sub_lock:
            pass  # let a subscribe() under way finish: it's closed too, later ones fail
        # Kept here, because a signal handler may call close() again in the meantime
        router, pingpong = self.sub_router_thread, self.sub_pingpong_thread
        if not router:
            log(LogLevel.INFO, "connection not stablished, nothing to close")
            self.closing = False
            self._close()
            return
        router.join()
        pingpong.join()
        # Only now: the router may have been opening another connection, or restoring
        # the subscriptions on it.
        for sub in self.subs.values():
            sub["unsub"]()
        self._close_conn()
        self.sub_router_thread = None
        self.sub_pingpong_thread = None
        self.sub_counter = 0
        self.subs = {}
        self.wss_conn_halted = False
        self.closing = False
        self._close()

    def _on_message(self, message):
        """Dummy callback for subscription"""
        # Message handling happens elsewhere - no need to print here
        pass

    def _conn_init(self):
        env = self.environments.get(self.environment, None)
        headers = env.get("headers", {})
        payload = {"type": "connection_init", "payload": headers}
        self._conn.send(orjson.dumps(payload).decode("utf-8"))
        self._waiting_connection_ack()

        self._start_threads()

    def _start_threads(self):
        # A finished thread can't be started again, so it's replaced.
        if not (self.sub_router_thread and self.sub_router_thread.is_alive()):
            self.sub_router_thread = threading.Thread(target=self._sub_routing_loop)
            self.sub_router_thread.start()
        if not (self.sub_pingpong_thread and self.sub_pingpong_thread.is_alive()):
            self.sub_pingpong_thread = threading.Thread(target=self._ping_pong)
            self.sub_pingpong_thread.start()

    def _waiting_connection_ack(self):
        # raises websocket.WebSocketTimeoutException if the server doesn't answer
        message = orjson.loads(self._recv(timeout=self.ack_timeout))
        if message["type"] == CONNECTION_ACK_TYPE:
            pass  # Connection Ack with the server

    def _recv(self, timeout):
        """Next message from the server, as bytes, waiting up to `timeout` seconds.

        websocket-client's recv() returns "" both for an empty message and for a
        CLOSE frame. Raising on the latter tells them apart, and carries the
        server's reason for closing into the log.
        """
        conn = self._conn
        # Not put back afterwards: close() may be waiting for the server's answer by
        # then, with a shorter limit of its own.
        conn.settimeout(timeout)
        opcode, payload = conn.recv_data()
        if opcode == websocket.ABNF.OPCODE_CLOSE:
            raise websocket.WebSocketConnectionClosedException(_close_reason(payload))
        return payload

    def _ping_pong(self):
        self.pingTimer = time.time()
        ping_count = 0

        while not self.closing:
            time.sleep(0.1)
            if self.wss_conn_halted:
                continue

            current_time = time.time()
            if (current_time - self.pingTimer) > self.pingIntervalTime:
                self.pingTimer = current_time
                # The router thread may swap self._conn mid-send while reconnecting;
                # pin the socket so a failure on a replaced one is recognizable.
                conn = self._conn
                if conn is None:
                    continue
                try:
                    conn.send(PING_JSON)
                    ping_count += 1
                    # No need to log normal ping operations
                except Exception as e:
                    # A failed send on a socket the router already replaced says nothing
                    # about the new connection; halting would force a needless reconnect.
                    if not self.closing and conn is self._conn:
                        if _is_transient_ws_error(e):
                            log(
                                LogLevel.WARNING,
                                f"WSS ping send failed, connection closed by peer: {e!r}",
                            )
                        else:
                            log(
                                LogLevel.ERROR,
                                "error trying to send ping, WSS Pipe is broken",
                            )
                        self.wss_conn_halted = True

    def _start(self, sub, conn):
        if conn is None:
            raise websocket.WebSocketConnectionClosedException("not connected")
        sub["requested_on"] = conn
        conn.send(sub["request"])

    def _stop(self, _id, sub):
        conn = self._conn
        if conn is None or sub["requested_on"] is not conn:
            return  # the server has nothing to stop
        if self.subs.get(_id) is not sub:
            return  # the server would stop the one that took its id
        payload = {"id": _id, "type": "complete"}
        conn.send(orjson.dumps(payload).decode("utf-8"))

    def resetSubsConnection(self):
        """This function resets all subscriptions connections.

        The router thread reconnects and resubscribes in the background, and keeps
        trying until it succeeds.

        Returns:
            (boolean): False if there was no connection to reset.
        """
        with self._sub_lock:
            if self.closing or not self.sub_router_thread:
                log(LogLevel.INFO, "connection not stablished, nothing to reset")
                return False
            # The router may be replacing the connection right now, so ask it to
            # reconnect instead of closing the connection from here.
            self.wss_conn_halted = True
            self._start_threads()  # in case one stopped for some reason
            return True

    # * END SUBSCRIPTION functions ******************************

    # * BATCH functions *****************************************
    def batchMutate(self, label="mutation"):
        """This fuction makes a batchs of mutation transactions.

        Args:
            label (str, optional): Name of the mutation batch. Defaults to 'mutation'.

        Returns:
            (MutationBatch): Returns a MutationBatch Object.
        """
        return MutationBatch(client=self, label=label)

    def batchQuery(self, label="query"):
        """This fuction makes a batchs of query transactions.

        Args:
            label (str, optional): Name of the query batch. Defaults to 'query'.

        Returns:
            (MutationBatch): Returns a MutationBatch Object.
        """
        return MutationBatch(client=self, label=label)

    # * END BATCH function **************************************
    # * helper methods
    def addEnvironment(
        self,
        name,
        url=_KEEP,
        wss=_KEEP,
        headers=_KEEP,
        default=False,
        timeoutWebsocket=_KEEP,
        post_timeout=_KEEP,
        ipv4_only=_KEEP,
    ):
        """This fuction adds (or re-registers) an environment on the instance.

        Re-registering an already-known environment MERGES: any argument left
        unset keeps the environment's previous value instead of overwriting it.
        This prevents a second ``addEnvironment(name, url=..., headers=...)`` on
        the shared (Singleton) client — e.g. a library configuring its own
        environment — from silently wiping a configured ``wss`` and breaking the
        live subscription connection. (OPS-3496)

        Args:
            name (string): Name of the environment.
            url (string, optional): URL of the environmet. Kept unchanged if omitted.
            wss (string, optional): URL of the WSS of the environment. Kept unchanged if omitted.
            headers (dict, optional): A dictionary with the headers
             (like authorization). Kept unchanged if omitted.
            default (bool, optional): Checks if the new environment will be the
             default one of the instance. Defaults to False.
            timeoutWebsocket (int, optional): Seconds of the timeout of the
             websocket. Left unchanged if omitted.
            post_timeout (int, optional): Timeout in seconds for each post.
             Kept unchanged if omitted (defaults to 60 on first registration).
            ipv4_only (bool, optional): Forces connections to use IPv4 only.
             Helps with slow connections on networks with problematic IPv6.
             Kept unchanged if omitted (defaults to False on first registration).
        """
        existing = self.environments.get(name, {})
        self.environments[name] = {
            "url": existing.get("url") if url is _KEEP else url,
            "wss": existing.get("wss") if wss is _KEEP else wss,
            "headers": dict(
                existing.get("headers", {}) if headers is _KEEP else headers
            ),
            "post_timeout": existing.get("post_timeout", 60)
            if post_timeout is _KEEP
            else post_timeout,
            "ipv4_only": existing.get("ipv4_only", False)
            if ipv4_only is _KEEP
            else ipv4_only,
        }

        if self.environments[name]["ipv4_only"]:
            self._update_client_params(self.environments[name]["ipv4_only"])

        if default:
            self.setEnvironment(name)
        if timeoutWebsocket is not _KEEP:
            self.setTimeoutWebsocket(timeoutWebsocket)

    def _update_client_params(self, ipv4_only):
        """Update HTTP client parameters based on IPv4 setting"""
        if ipv4_only:
            # Binding the local egress address to 0.0.0.0 forces httpx to use an
            # IPv4 source socket (the standard idiom for IPv4-only egress). This is
            # not a listening socket, so the bind-all-interfaces concern does not apply.
            self.client_params["transport"] = httpx.HTTPTransport(
                local_address="0.0.0.0"  # nosec B104
            )
            self.async_client_params["transport"] = httpx.AsyncHTTPTransport(
                local_address="0.0.0.0"  # nosec B104
            )
        else:
            # Remove transport if it exists
            self.client_params.pop("transport", None)
            self.async_client_params.pop("transport", None)

    def setUrl(self, environment=None, url=None):
        """This function sets a new url to an existing environment.

        Args:
            environment (string, optional): Name of the environment. Defaults to None.
            url (string, optional): New URL for the enviroment. Defaults to None.
        """
        # if environment is not selected, use current environment
        if not environment:
            environment = self.environment
        self.environments[environment]["url"] = url

    def setWss(self, environment=None, url=None):
        """This function sets a new WSS to an existing environment.

        Args:
            environment (string, optional): Name of the environment. Defaults to None.
            url (string, optional): New WSS URL for the environment. Defaults to None.
        """
        # if environment is not selected, use current environment
        if not environment:
            environment = self.environment
        self.environments[environment]["wss"] = url

    def addHeader(self, environment=None, header={}):
        """This function updates the header of an existing environment.

        Args:
            environment (string, optional): Name of the environment. Defaults to None.
            header (dict, optional): New headers to add. Defaults to {}.
        """
        # if environment is not selected, use current environment
        if not environment:
            environment = self.environment
        self.environments[environment]["headers"].update(header)

    def setEnvironment(self, name):
        """This functions sets the actual environment of the instance.

        Args:
            name (string): Name of the environment.

        Raises:
            Exception: The environment's name doesn't exists in the environment list.
        """
        env = self.environments.get(name)
        if not env:
            raise Exception(f"selected environment not set ({name})")
        self.environment = name

        # Update client parameters based on environment settings
        ipv4_only = env.get("ipv4_only", False)
        self._update_client_params(ipv4_only)

    def setPostTimeout(self, environment=None, post_timeout=60):
        """This function sets the post's timeout.

        Args:
            seconds (int): Time for the timeout.
        """
        # if environment is not selected, use current environment
        if not environment:
            environment = self.environment
        self.environments[environment]["post_timeout"] = post_timeout

    def setTimeoutWebsocket(self, seconds):
        """This function sets how long to wait for the server when connecting for
        subscriptions.

        Args:
            seconds (int): Time for the timeout.
        """
        self.websocket_timeout = seconds

    # * LOW LEVEL METHODS ----------------------------------
    def _get_http_client(self):
        """Get a thread-local HTTP client to improve performance with connection pooling"""
        client = getattr(self._thread_local, "client", None)
        if client is None or client.is_closed:
            client = httpx.Client(**self.client_params)
            self._thread_local.client = client
        return client

    def execute(
        self,
        query: str,
        variables: dict | None = None,
        operation_name: str | None = None,
    ) -> dict:
        """This function executes the intructions of a query or mutation.

        Args:
            query (string): GraphQL instructions.
            variables (string, optional): Variables of the transaction. Defaults
             to None.
            operation_name (string, optional): Operation to run when the document
             defines several. Defaults to None.

        Raises:
            Exception: There is not setted a main environment.
            GQLResponseException: Raised when the GraphQL query fails.

        Returns:
            dict: Raw GraphQLResponse.
        """
        with observed_operation(
            query, variables, operation_name, self.environment
        ) as outcome:
            outcome.response = self._post_operation(query, variables, operation_name)
            return outcome.response

    def _post_operation(
        self, query: str, variables: dict | None, operation_name: str | None
    ) -> dict:
        """The POST behind `execute`, without the operation hooks."""
        data = request_body(query, variables, operation_name)
        env = self.environments.get(self.environment)
        if not env:
            raise Exception(f"cannot execute query without setting an environment")

        headers = self.DEFAULT_HEADERS.copy()
        env_headers = env.get("headers")
        if env_headers:
            headers.update(env_headers)

        # Use thread-local client for better connection pooling
        client = self._get_http_client()
        trace = _RequestSentTrace()
        try:
            response = client.post(
                env["url"],
                json=data,
                headers=headers,
                timeout=float(env.get("post_timeout", 60)),
                extensions={"trace": trace},
            )
        except (httpx.RequestError, RuntimeError) as e:
            if not self._should_retry_on_fresh_connection(e, trace.sent):
                raise
            # A closed client is replaced; otherwise httpx opens a fresh
            # connection on the same pool.
            client = self._get_http_client()
            response = client.post(
                env["url"],
                json=data,
                headers=headers,
                timeout=float(env.get("post_timeout", 60)),
            )

        if response.status_code == 200:
            return orjson.loads(response.content)
        else:
            body = response.text
            error_message = (
                f"Query failed to run by returning code of "
                f"{response.status_code}.\n{body}\n{query}"
            )
            raise GQLResponseException(
                message=error_message,
                status_code=response.status_code,
                query=query,
                variables=variables,
                response_body=body,
            )

    # * ASYNC METHODS ----------------------------------
    async def _get_async_client(self):
        """Return the RUNNING loop's async client, rebuilding only when missing or closed.

        One client per event loop (never shared): the client's connection-pool
        primitives bind to the loop that first awaits them, so reuse from another
        loop raises "is bound to a different event loop". Within a loop the client
        is reused as before. No per-call liveness probe — a dead event loop is
        recovered lazily by async_execute's retry.
        """
        loop = asyncio.get_running_loop()
        client = self._async_clients.get(loop)
        if client is None or client.is_closed:
            client = httpx.AsyncClient(**self.async_client_params)
            self._async_clients[loop] = client
        return client

    async def _drop_async_client(self):
        """Best-effort aclose() of the RUNNING loop's async client before dropping it.

        Closing may fail when the client's original event loop is gone; transports
        are then unavoidably left to GC, but every avoidable path closes promptly
        so socket finalizers don't pile up for the cyclic GC (TMPRL1101 fallout in
        Temporal workers — see valiot/python-tooling#151).
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        client = self._async_clients.pop(loop, None)
        if client is None:
            return
        try:
            await client.aclose()
        except Exception as e:  # pylint: disable=broad-except
            # Loop gone / client partially torn down — nothing more we can do
            log(LogLevel.WARNING, f"Warning: Error closing async client: {str(e)}")

    @staticmethod
    def _should_retry_on_fresh_connection(error: Exception, request_sent: bool) -> bool:
        """True only when the request provably never reached the server, so
        sending it again cannot run a mutation twice: a closed client, a dead or
        foreign event loop, or a transport failure before the request was
        written in full (refused or timed-out connect, pool timeout, or a pooled
        connection the server had already closed)."""
        msg = str(error)
        if (
            "Event loop is closed" in msg
            or "client has been closed" in msg
            # Defensive: cannot arise with per-loop clients, but if stale cross-loop
            # state ever surfaces, drop-and-rebuild self-heals instead of failing.
            or "is bound to a different event loop" in msg
        ):
            return True
        return isinstance(error, httpx.TransportError) and not request_sent

    async def async_execute(
        self,
        query: str,
        variables: dict | None = None,
        operation_name: str | None = None,
    ) -> dict:
        """Async version of execute method that executes instructions of a query or mutation.

        Args:
            query (string): GraphQL instructions.
            variables (string, optional): Variables of the transaction. Defaults
             to None.
            operation_name (string, optional): Operation to run when the document
             defines several. Defaults to None.

        Raises:
            Exception: There is not setted a main environment.
            GQLResponseException: Raised when the GraphQL query fails.

        Returns:
            dict: Raw GraphQLResponse.
        """
        with observed_operation(
            query, variables, operation_name, self.environment
        ) as outcome:
            outcome.response = await self._async_post_operation(
                query, variables, operation_name
            )
            return outcome.response

    async def _async_post_operation(
        self, query: str, variables: dict | None, operation_name: str | None
    ) -> dict:
        """The POST behind `async_execute`, without the operation hooks."""
        data = request_body(query, variables, operation_name)
        env = self.environments.get(self.environment)
        if not env:
            raise Exception(f"cannot execute query without setting an environment")

        headers = self.DEFAULT_HEADERS.copy()
        env_headers = env.get("headers")
        if env_headers:
            headers.update(env_headers)

        # Get a client that we know is connected to a valid event loop
        client = await self._get_async_client()

        trace = _AsyncRequestSentTrace()
        try:
            # Make the actual request
            response = await client.post(
                env["url"],
                json=data,
                headers=headers,
                timeout=float(env.get("post_timeout", 60)),
                extensions={"trace": trace},
            )
        except (httpx.RequestError, RuntimeError) as e:
            if not self._should_retry_on_fresh_connection(e, trace.sent):
                raise
            # Retry on the SAME shared client (httpx opens a fresh connection).
            # Only a closed client or event loop needs a full rebuild — the only
            # RuntimeErrors the predicate admits. Dropping the shared pool per
            # connect failure would churn connections.
            if isinstance(e, RuntimeError):
                await self._drop_async_client()
                client = await self._get_async_client()
            response = await client.post(
                env["url"],
                json=data,
                headers=headers,
                timeout=float(env.get("post_timeout", 60)),
            )

        if response.status_code == 200:
            return orjson.loads(response.content)
        else:
            body = response.text
            error_message = (
                f"Query failed to run by returning code of "
                f"{response.status_code}.\n{body}\n{query}"
            )
            raise GQLResponseException(
                message=error_message,
                status_code=response.status_code,
                query=query,
                variables=variables,
                response_body=body,
            )

    async def async_query(
        self,
        query: str,
        variables: dict | None = None,
        flatten: bool = True,
        single_child: bool = False,
    ) -> tuple:
        """Async version of query method that makes a query transaction to the actual environment.

        Args:
            query (string): GraphQL query instructions.
            variables (string, optional): Query variables. Defaults to None.
            flatten (bool, optional): Check if GraphQLResponse should be flatten or
             not. Defaults to True.
            single_child (bool, optional): Check if GraphQLResponse only has one
             element. Defaults to False.

        Returns:
            tuple: Tuple containing (data, errors) from the GraphQL response.
        """
        data = None
        errors = []
        try:
            response = await self.async_execute(query, variables)
            if flatten:
                data = response.get("data", None)
            else:
                data = response
            errors = response.get("errors", [])
            if flatten and data is not None:
                data = data_flatten(data, single_child=single_child)
        except Exception as e:
            errors = exception_errors(e)
        return data, errors

    async def async_query_one(self, query: str, variables: dict | None = None) -> tuple:
        """Async version of query_one method that makes a single child query.

        Args:
            query (string): GraphQL query instructions.
            variables (string, optional): Query variables. Defaults to None.

        Returns:
            tuple: Tuple containing (data, errors) from the GraphQL response.
        """
        return await self.async_query(query, variables, flatten=True, single_child=True)

    async def async_mutate(
        self,
        mutation: str,
        variables: dict | None = None,
        flatten: bool = True,
        operation_name: str | None = None,
    ) -> tuple:
        """Async version of mutate method that makes a mutation transaction
        to the current environment.

        Args:
            mutation (string): GraphQL mutation instructions.
            variables (string, optional): Mutation variables. Defaults to None.
            flatten (bool, optional): Check if GraphQLResponse should be flatten or
             not. Defaults to True.
            operation_name (string, optional): Operation to run when the document
             defines several, e.g. a transaction's entry point. Defaults to None.

        Returns:
            tuple: Tuple containing (data, errors) from the GraphQL response.
        """
        response = {}
        data = None
        errors = []
        try:
            response = await self.async_execute(mutation, variables, operation_name)
        except Exception as e:
            errors = exception_errors(e)
        finally:
            response_errors = response.get("errors", [])
            if response_errors:
                errors.extend(response_errors)
            if not errors:
                data = response.get("data", None)
                if flatten and data:
                    data = data_flatten(data)
                    data_messages = self._get_messages(data)
                    if data_messages:
                        errors.extend(data_messages)
        return data, errors

    # Ensure cleanup of resources
    async def async_cleanup(self):
        """Close any open async resources

        This method should only be called when you know no other
        async operations are in progress. It handles cases where
        the event loop might already be closed.
        """
        await self._drop_async_client()

    def _close(self):
        """Explicitly close resources"""
        # Clean up synchronous client
        if hasattr(self, "_thread_local") and hasattr(self._thread_local, "client"):
            try:
                self._thread_local.client.close()
            except Exception:  # pylint: disable=broad-except
                pass

        # For the async clients we can't await here. Schedule aclose() on each
        # client's OWN loop when that loop is still open; a closed/gone loop's
        # transports are left to GC, as before. __del__ can run on any thread,
        # hence call_soon_threadsafe.
        if hasattr(self, "_async_clients"):
            clients = list(self._async_clients.items())
            self._async_clients.clear()
            for loop, client in clients:
                try:
                    if not loop.is_closed():
                        loop.call_soon_threadsafe(
                            lambda l=loop, c=client: l.create_task(c.aclose())
                        )
                except Exception:  # pylint: disable=broad-except
                    pass  # no usable loop — GC fallback, as before

    def __del__(self):
        """Cleanup resources when the instance is being destroyed"""
        self._close()

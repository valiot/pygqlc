# CHANGELOG

## [3.10.4] - 2026-12-31

- [Fixed] Each flattened result belongs to its caller again. `data_flatten` kept its last 128 results and returned the same object for every equal response, so changing one result (`orders.pop()`, `order["status"] = ...`) also changed what later queries, other threads and other subscriptions got for that response. The cache is removed. The values and the order of the keys stay the same.

## [3.10.3] - 2026-12-30

- [Fixed] When the server closes a subscription connection, `pygqlc` no longer reports it as an ERROR with a `JSONDecodeError`. It still reconnects and subscribes again, and now logs a WARNING with the server's close code and reason, such as `close frame 1001: Server shutting down`. If the server closes before accepting the connection, the error's traceback names that close too. (FEMSA-79, LAMGTO-59)
- [Fixed] If the connection drops again while `pygqlc` is restoring its subscriptions, for example during a rolling deploy, it now tries again. It used to stop reconnecting for good: no subscription received anything until the process was restarted.
- [Fixed] `resetSubsConnection()` recovers a client that has stopped receiving that way. It used to log `Failed connecting to ...` every time, even with a healthy server. It also no longer raises an error when called during a reconnect. A new `subscribe()` recovers such a client too.
- [Fixed] Reconnecting gives up on a server that doesn't answer within `timeoutWebsocket` seconds (60 by default) and tries again. It used to wait for as long as that server hung, even with a healthy one behind the same address.
- [Fixed] An empty message from the server is ignored. It used to restart the connection and every subscription on it. (LAMGTO-59)
- [Fixed] `close()` works while the client is disconnected or reconnecting, and the client can be used again after it. It used to raise an error and leave threads running, or a connection open.
- [Fixed] Unsubscribing while disconnected or reconnecting no longer raises an error, and the subscription no longer comes back with the next connection.
- [Fixed] A reconnect no longer loses the events waiting behind a slow callback, and no longer runs that callback twice at the same time.
- [Fixed] Subscribing while the client is reconnecting, or as the connection drops, now waits for the new connection. It used to open a second one or raise an error, and often left subscriptions without events.
- [Fixed] An error callback that raises no longer silences its subscription.
- [Fixed] A callback can cancel its own subscription. It used to silence every other one for good.
- [Fixed] A subscription whose variables can't be sent as JSON is no longer kept. It used to crash the next reconnect, which silenced the rest.
- [Fixed] Subscribing with an id that's still in use replaces that subscription. Both used to share the events, and the server got two requests for one id.
- [Fixed] Reconnecting closes the old socket. When the server had closed the connection, it used to stay open until Python's garbage collector ran.
- [Dependencies] Added `websockets` to the development tools: the tests for these cases run against a real local server.

## [3.10.2] - 2026-12-29

- [Changed] CI: Copilot reviews pull requests in full again: they run on GitHub's runners.
- [Dependencies] Refreshed dependencies within allowed ranges (`httpx` 0.28.1 → 0.29.0, plus development tools and transitive); `uv.lock` updated. The ranges didn't change, so installing `pygqlc` gives the same code and requirements as 3.10.1.

## [3.10.1] - 2026-11-02

- [Fixed] A peer-initiated WSS close that surfaces as a bare `OSError` (`EBADF` / Errno 9, `ENOTCONN`, or a bare `ECONNRESET`) is now a transient reconnect: `_sub_routing_loop` and `_ping_pong` log it at WARNING and set `wss_conn_halted`, instead of ERROR with a traceback. `websocket-client` replies to that close with a close frame on the already-dead socket, and Python does not promote `EBADF`/`ENOTCONN` to a `Connection*` subclass, so they missed `TRANSIENT_WS_ERRORS`. Other `OSError`s still log at ERROR. Reconnect behavior is unchanged. (FEMSA-80)
- [Dependencies] Refreshed dependencies within allowed ranges (`orjson` 3.12.0 → 3.13.0, `tenacity` 9.1.4 → 9.2.1, plus transitive); `uv.lock` updated.

## [3.10.0] - 2026-10-18

- [Added] Operation hooks (`pygqlc.hooks.add_operation_hook` / `remove_operation_hook`): a function that observes every operation the client runs, called once per query or mutation when `execute`/`async_execute` finish (a resend included) and once per subscription message, with an `OperationEvent` (kind, name, document, variables, environment, start, duration, response or error). Consumers can trace or measure their GraphQL traffic (Valiot workers use it to put each call on a timeline next to the screen that triggered the work) without wrapping the client. Hooks only observe: a hook's exception is logged and never reaches the caller, and `query`/`mutate` return exactly what they returned before. The registry is process-wide like `set_logger`, so it survives a reset of the `GraphQLClient` singleton. With no hooks registered the client does no extra work; the POST body, retries and errors are unchanged.

## [3.9.2] - 2026-10-04

- [Fixed] `execute` and `async_execute` send a request again only when it provably never reached the server: a transport failure (`httpx.TransportError`) raised before the request was written in full, or a closed client / closed or foreign event loop (as before). An httpcore `trace` callback records `send_request_body.complete` (the end of the body, or HTTP/2 END_STREAM); a server cannot run a request whose last bytes never left the client. That covers a refused or timed-out connect, a pool timeout, and a pooled HTTP/2 connection the server had already closed without a readable GOAWAY (a crash, a killed pod, a load-balancer reset); httpcore checks an HTTP/1.1 pooled connection before reusing it, but not an HTTP/2 one, so the request is written to the dead socket and fails with `WriteError`. Any failure after the request was written (`ReadError`, `ReadTimeout`, `RemoteProtocolError`, a lost answer) is now raised to the caller, so `query`/`mutate` report it in `errors`. Previously sync `execute` re-POSTed once after ANY exception and `async_execute` after any `httpx.NetworkError` or `RemoteProtocolError`; when the server had already committed the first request and only its answer was lost (connection dropped or reset, or a sync read timeout), a mutation without a unique key — e.g. a bulk create — was silently stored twice.
- [Changed] One rule for queries and mutations: `execute` cannot tell a read from a write without parsing the document. A query that fails after reaching the server (its answer lost, a read timeout, or the server closing the connection after the request was written) is no longer resent; the caller has to retry it. A duplicated mutation is not cheap to undo. Sync `execute` also stops replacing (and leaking) its thread-local client on every failure: like `async_execute`, it resends on the same pool, and `_get_http_client` replaces a closed client. `TRANSIENT_TRANSPORT_ERRORS` is removed; `_should_retry_on_fresh_connection` takes a second `request_sent` argument.

## [3.9.1] - 2026-10-04

- [Fixed] `_ping_pong` now logs a transient send failure (`TRANSIENT_WS_ERRORS`: connection reset/aborted, broken pipe, websocket closed) at WARNING instead of ERROR, matching how `_sub_routing_loop` has classified the same errors on `recv` since 3.7.1. Reconnect via `wss_conn_halted` is unchanged; only the log level differs. The warning names the ping thread and includes the exception, so it is distinguishable from the recv-side warning. (OPS-3616)
- [Fixed] A ping that fails on a socket the router thread has already replaced during reconnect no longer sets `wss_conn_halted`, which previously forced an extra reconnect of the healthy new connection. The ping thread also skips the window where `_conn` is `None` between closing the old socket and opening the new one, instead of logging an `AttributeError` at ERROR. (OPS-3616)

## [3.9.0] - 2026-10-04

- [Added] `execute`, `async_execute`, `mutate`, and `async_mutate` take an optional `operation_name`, sent as `operationName` in the POST body. A document that defines several named operations needs it to say which one to run — most importantly valiot-app transactions, where each step is its own named operation and the server finds the `executeTransaction` entry point only through `operationName` (without it the request fails with a 500). Requests without `operation_name` send the same `{query, variables}` body as before.

## [3.8.7] - 2026-07-30

- [Fixed] The cached async client is now PER EVENT LOOP. 3.8.6's shared client bound its httpx connection-pool primitives to whichever loop first used it; any consumer running coroutines on more than one loop — e.g. a Temporal worker's main loop plus a subscription callback thread using `asyncio.run` per event (valuechainos-queues' `trigger_by_subscription`) — then failed with `RuntimeError: <asyncio.locks.Event ...> is bound to a different event loop` (observed live as `Error processing workflow QUEUE_REPLENISHMENT_FOR_CSV_REPORT`). Each loop now gets (and reuses) its own client; per-loop reuse keeps 3.8.6's no-churn goal, `_close()` schedules `aclose()` on each client's own loop, and "is bound to a different event loop" joined the retryable-on-fresh-connection predicate as a defensive self-heal.

## [3.8.6] - 2026-06-26

- [Fixed] `_get_async_client` reuses the shared client instead of recreating it every call. Its probe awaited a non-existent `get_timeout()`, so every call closed + rebuilt the client — under concurrency that closed it mid-use elsewhere (`Cannot send a request, as the client has been closed.`). Now rebuilt only when missing or `is_closed`, and that error is retryable.

## [3.8.5] - 2026-06-26

- [Fixed] On a transient transport error, `async_execute` retries on the same shared client instead of dropping the whole pool (as 3.8.4 did). Under concurrency the per-error pool drop aborted other in-flight requests and caused a connection-churn storm. Full client rebuild is now reserved for "Event loop is closed".

## [3.8.4] - 2026-06-25

- [Fixed] `async_execute` retries once on a fresh connection for transient transport errors (`httpx.NetworkError`/`ReadError`, `RemoteProtocolError`, `PoolTimeout`, `ConnectTimeout`) — typically a stale keep-alive socket the server closed, surfacing as `ReadError('')`. `ReadTimeout` is excluded (a slow request would just time out again). Sync `execute` already behaved this way.

## [3.8.3] - 2026-06-24

- [Fixed] `query`, `mutate`, `async_query`, and `async_mutate` no longer collapse a raised transport exception into `[{"message": ""}]`. httpx timeout and connection-reset exceptions carry an empty message (`str(httpx.ReadTimeout(""))` is `""`), so the previous `errors = [{"message": str(e)}]` surfaced a blank, undiagnosable error — most visibly on `async_mutate`, where async httpx timeouts always stringify to "". A new `exception_errors` helper falls back to `repr(error)` when the message is blank, preserving the exception class name (e.g. `ReadTimeout('')`) so the caller can tell what actually failed. Added an integration test that drives a real `GraphQLClient` against a local HTTP server stalled past `post_timeout`.

## [3.8.2] - 2026-06-23

- [Fixed] `_new_conn` now closes the previous WSS connection before opening a new one, instead of overwriting `self._conn` and abandoning the old socket. On reconnect (when `_sub_routing_loop` sets `wss_conn_halted` and calls `_new_conn`) the orphaned socket lingered half-open on the server — no TCP FIN was ever sent — so the gateway kept fanning subscription events into a dead connection, accumulating an unbounded send buffer/mailbox until it OOMed. A new private `_close_conn` helper best-effort closes `self._conn` and clears the handle; it runs at the top of `_new_conn` so the server receives a FIN and tears down the stale subscription, and is reused by `close()` to drop the duplicated teardown.

## [3.8.1] - 2026-06-11

- [Fixed] Stale `httpx.AsyncClient` instances are now best-effort `aclose()`d instead of being dropped to the garbage collector. Previously three paths leaked the client's transports: `_get_async_client` when it detected a closed event loop, `async_execute`'s "Event loop is closed" retry, and `_close()`/`__del__`. Orphaned `_SelectorTransport.__del__` socket finalizers then ran during cyclic-GC sweeps on arbitrary threads, contributing to false TMPRL1101 deadlock detections in Temporal workers (see valiot/python-tooling#151). A new private `_drop_async_client()` helper awaits `aclose()` (swallowing failures when the original loop is gone) and is used by `_get_async_client`, the `async_execute` retry, and `async_cleanup`; `_close()` now schedules `aclose()` on the running loop via `call_soon_threadsafe` when one exists, falling back to GC only when no loop is available.
- [Fixed] `async_cleanup` now actually closes a live async client. Its previous usability probe called `httpx.AsyncClient.get_timeout()`, a method that doesn't exist, so every client went down the "let GC handle it" branch and leaked. (Same broken probe in `_get_async_client` meant the cached client was recreated on every call; recreation now closes the old client first, so nothing leaks.)
- [Changed] Removed the unused `_close_async_client` private method, superseded by `_drop_async_client`.

## [3.8.0] - 2026-05-28

- [Fixed] `addEnvironment` no longer wipes an existing environment's `wss`/`url`/`headers`/`post_timeout`/`ipv4_only` when re-registering the same environment name without those arguments. Re-registration now MERGES — omitted arguments keep their previous values. Previously a second `addEnvironment("prod", url=..., headers=...)` on the shared (Singleton) client — e.g. a library configuring its own environment — silently reset `wss` to `None`, which crashed the WSS reconnect loop in `_new_conn` with `TypeError: argument of type 'NoneType' is not a container` and produced endless "Failed connecting to None" errors. This was the root cause of the production incident. (OPS-3496)
- [Fixed] `_new_conn` now guards against an unset/unregistered environment or a missing `wss`, logging a clear ERROR and returning `False` instead of raising `AttributeError`/`TypeError` and killing the subscription router thread. Defense-in-depth alongside the `addEnvironment` fix. (OPS-3496)

## [3.7.2] - 2026-05-28

- [Changed] Repository-wide `ruff format` pass — formatting only, no behavior change.
- [Changed] Suppressed two false-positive Bandit `B104` findings on the IPv4-only egress transport (`local_address="0.0.0.0"` in `_update_client_params`) with a justified `# nosec` and explanatory comment; this is an egress source-address bind, not a listening socket.
- [Changed] Refreshed transitive dependencies within their allowed ranges (`idna` 3.16 → 3.17, `platformdirs` 4.9.6 → 4.10.0); `uv.lock` updated.
- [Added] Project-specific `AGENTS.md` documenting environment, workflow, code-styling, and design conventions for agent sessions.

## [3.7.1] - 2026-05-28

- [Fixed] Non-dict payloads after `orjson.loads` (e.g. a server-emitted `null` or array) no longer crash `_sub_routing_loop` with an unhandled `AttributeError` at `message.get('type')` and kill the router thread. A `not isinstance(message, dict)` guard now sets `wss_conn_halted` and triggers the existing reconnect path. (OPS-3485)
- [Changed] Transient websocket errors during `recv` (`ConnectionResetError`, `BrokenPipeError`, `ConnectionAbortedError`, `WebSocketConnectionClosedException`) are now classified at WARNING level rather than ERROR with a full traceback. Functional behavior (catch, set `wss_conn_halted=True`, reconnect) is unchanged; only the log noise. Exception classes hoisted into a module-level `TRANSIENT_WS_ERRORS` constant for readability.
- [Changed] Replaced the prior subscription-loop test with deterministic regression tests covering non-dict payload, transient error log levels, generic error log level, and valid message routing, with negative-control verification that each test fails against the pre-fix code. Tests run in <100 ms with no real sockets or sleeps.
- [Changed] CI no longer installs the private `valiotlogging` extra (`uv sync --frozen` instead of `--all-extras`), so public/fork CI runs against the graceful-fallback path. Direct dependency refreshes (orjson 3.11.8 → 3.11.9, dev tooling) + `uv.lock` aligned with Palantir baseline.

## [3.7.0] - 2026-05-04

- [Changed] Migrated build/dependency tooling from Poetry to **uv** with the `hatchling` build backend. `pyproject.toml` rewritten to PEP 621; version is now read dynamically from `pygqlc/__version__.py`
- [Changed] All dependencies upgraded to their latest compatible versions; lockfile is now `uv.lock`
- [Added] `mise.toml` pinning Python 3.13 + uv for the project
- [Fixed] `GraphQLClient.close()` now closes the thread-local `httpx.Client` (previously only subscriptions were torn down — HTTP clients leaked until garbage collection)
- [Fixed] `_get_http_client()` recreates the cached client when it has been closed, so calling `close()` is no longer a one-way door
- [Fixed] Eliminated `ResourceWarning: unclosed socket` and unclosed-transport warnings in the test suite
- [Changed] CI workflows ported from Poetry to uv; all `uses:` actions bumped to current versions

## [3.6.2] - 2026-05-04

- [Fixed] `GQLResponseException` now includes the server's response body in the error message and as a `response_body` attribute, making it possible to diagnose authentication errors (e.g. 401) without extra debugging
- [Changed] Applies to both sync and async execution paths

## [3.6.1] - 2026-04-15

- [Fixed] `_get_messages` now returns `[]` when `data` is not a dict (e.g. a list), preventing `AttributeError: 'list' object has no attribute 'values'` when `data_flatten` returns a list for single-key mutation responses

## [3.6.0] - 2025-06-24

- [Fixed] Improved message extraction for labeled mutations - mutations with multiple labeled operations now properly extract error messages from nested response structures

## [3.5.5] - 2025-06-11

- [Dependencies]: Bump valiotlogging to 1.0 and limit below 2.0

## [3.5.4] - 2025-05-02

- [Dependencies]: Upgrade the `valiotlogging` to accept versions higher for ValiotLogging

## [3.5.3] - 2025-03-20

- [Added] Support for valiotlogging via optional dependency
- [Improved] Replaced print statements with structured logging
- [Added] Custom logger functionality
- [Improved] Added automatic traceback printing for ERROR level logs

## [3.5.2] - 2025-03-19

- [Fixed] Reduce print statements in the library

## [3.5.1] - 2025-03-10

- [Fixed] Set httpx logger to WARNING level to reduce verbose HTTP request logs in applications using this library

## [3.5.0] - 2025-03-06

- [Improved] Major performance optimizations (>50% faster)
  - Added LRU caching for data flattening operations
  - Optimized thread management and reduced sleep times in polling loops
  - Implemented connection pooling with thread-local HTTP clients
  - Improved async code with better connection reuse
  - Added proper resource cleanup with **del** method
  - Reduced memory allocations with reusable constants and data structures
  - Added exponential backoff for connection retries
  - Added orjson for much faster JSON serialization/deserialization

## [3.4.0] - 2025-03-05

- [Added] Async versions of the main API methods: `async_execute`, `async_query`, `async_query_one`, and `async_mutate`
- [Added] Tests for the async methods
- [Added] `ipv4_only` option to force IPv4 connections for environments with problematic IPv6 configurations
- [Added] `GQLResponseException` is now directly importable from the package root
- [Changed] Replaced the requests library with httpx (with HTTP/2 support) for better performance

## [3.3.0] - 2025-01-25

- [Added] GitHub Workflow to check for outdated packages on push
- [Changed] Update dependencies

## [3.2.0] - 2024-04-04

### Changed

- Update dependencies, mainly websockets to ^1.0

## [3.1.4] - 2023-08-16

### Fixed

- Bump `certifi` version to fix security vulnerability

## [3.1.3] - 2023-07-17

### Changed

- Add automatically generated `__version__` constant (from `poetry version <increment>`)

## [3.1.2] - 2023-07-17

### Changed

- Remove `__version__` constant from package exports

## [3.1.0] - 2023-03-27

### Added

- Execute subscription callback in a safe way (try/except)

## [3.0.5] - 2023-02-22

### Fix

- align dependencies to other valiot packages (valiotWorker/gstorm)

## [3.0.4] - 2023-02-17

### Fix

- Fix method to close subscriptions correctly

## [3.0.3] - 2023-02-14

### Fix

- Fix **version** string
- Fix bundling tools not including nested modules (`helper_modules`)

## [3.0.1] - 2022-07-31

### Fix

- Fixed race condition when a subscription is starting and \_sub_routing_loop is running.

## [3.0.0] - 2022-07-04

### Changed

- Upgrade GraphQL Subscriptions over WebSocket using `graphql-transport-ws` sub-protocol compatible with 627 (Breaking Change)

## [2.1.0] - 2022-02-04

### Added

- Add `post_timeout` configuration to avoid stale POST requests

## [2.0.4] - 2021-10-29

### Fix

- Upgrade dependencies in setup.py

## [2.0.3] - 2021-09-21

### Fix

- Outdated tests for latest version of valiot-app

### Chore

- Bump dependencies versions.

## [2.0.2] - 2020-09-02

### Fix

- Fixed helpermodule MODULENOTFOUND error.

## [2.0.1] - 2020-08-25

### Chore

- Change ownership to Valiot Organization

## [2.0.0] - 2020-08-25

### Added

- Add Documentation with sphinx
- Add validation in the testing resources

### Changed

- Change Singleton implementation from decorator to metaclass

### Fixed

- Dependencies have been set to be installed from certain compatible version

### Removed

- Singleton-decorator dependency

## [1.2.0] - 2020-07-08

### Added

- Configuration parameter websocketTimeout to be used when the connection is halted
- Method reset all subscriptions and websocket connection

### Fixed

- Websocket reconnection when halted with WebSocketTimeoutException

## [1.1.2] - 2020-03-26

### Fixed

- Websockets now send String ID instead of Int (for compatibility with Hasura and Apollo WS docs compliance)
- Reconnection to subscriptions when connection lost

## [1.1.1] - 2019-09-10

### Fixed

- Strip variable definition from mutation previous to Regex parsing to improve performance
- Convert to "null" when variable is None

## [1.1.0] - 2019-09-10

### Added

- Add batchMutation functionality (group several labeled mutations in a single transmission)

## [1.0.8] - 2019-09-02

### Fixed

- Add long description content type to be parsed correctly by pypi

## [1.0.6] - 2019-09-02

### Fixed

- Add long description to setup.py (it enables the description to display on pypi).
- Went open source! follow the project at: https://github.com/valiot/pygqlc

## [1.0.5] - 2019-09-02

### Fixed

- Bugfix closing procedure for GQL client (routing loop not closing properly).

## [1.0.4] - 2019-09-02

### Fixed

- Subscription message routing loop finishing when no subscription was active.

## [1.0.0] - 2019-09-01

### Added

- Working queries
- Working mutations
- Working subscriptions

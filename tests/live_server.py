"""Own live ASGI servers until their requests and lifespan have finished."""
import asyncio
import threading
import time


class LiveServer:
    """Start a configured Uvicorn server and drain it before releasing its owner.

    A timed join is not a shutdown boundary: requests can still use the parent
    Store and native files afterwards. Uvicorn closes its listeners, drains
    requests, and shuts down the application lifespan before run() returns.
    Waiting for that return also keeps server logging inside pytest's capture
    lifetime. Controlled work in tests must be released before calling close().
    """

    def __init__(self, server, *, sockets=None, startup_timeout=30):
        self.server = server
        self.error = None
        self._finished = threading.Event()
        self._started = threading.Event()
        self._loop = None
        self._exit_event = None
        config = getattr(server, 'config', None)
        if config is not None and getattr(config, 'log_config', None) is not None:
            from uvicorn.config import LOGGING_CONFIG
            if config.log_config is LOGGING_CONFIG:
                config.log_config = None
        self._install_fast_loop(server)
        self._install_fast_shutdown(server)
        self.thread = threading.Thread(target=self._run, args=(sockets,), name='test-asgi-server')
        self.thread.start()
        try:
            deadline = time.monotonic() + startup_timeout
            while not server.started:
                if not self.thread.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError(f'Test server did not start within {startup_timeout} seconds')
                self._started.wait(0.005)
        except BaseException:
            self.close()
            raise

    def _install_fast_loop(self, server):
        if not hasattr(server, 'main_loop') or not hasattr(server, 'on_tick'):
            return

        async def fast_main_loop():
            self._loop = asyncio.get_running_loop()
            self._exit_event = asyncio.Event()
            self._started.set()
            counter = 0
            should_exit = await server.on_tick(counter)
            while not should_exit:
                counter += 1
                counter = counter % 864000
                if server.should_exit:
                    break
                try:
                    await asyncio.wait_for(self._exit_event.wait(), timeout=0.1)
                except TimeoutError:
                    pass
                should_exit = await server.on_tick(counter)

        server.main_loop = fast_main_loop

    def _install_fast_shutdown(self, server):
        if not hasattr(server, 'shutdown') or not hasattr(server, 'server_state'):
            return

        async def fast_shutdown(sockets=None):
            for listening in server.servers:
                listening.close()
            for sock in sockets or []:
                sock.close()
            for connection in list(server.server_state.connections):
                connection.shutdown()
            # uvicorn unconditionally sleeps 0.1s even after all connections
            # have closed. Yield once immediately and wait only while active
            # connections are still draining.
            if server.server_state.connections:
                deadline = time.monotonic() + 0.1
                while server.server_state.connections and time.monotonic() < deadline:
                    await asyncio.sleep(0.002)
            else:
                await asyncio.sleep(0)
            # When live_app tears down while a browser page is still open, an
            # idle keep-alive transport can stay in server_state.connections
            # (or block Python 3.12+ server.wait_closed()) even after all ASGI
            # request tasks have finished. Abort only idle transports here;
            # active requests still drain up to the bounded graceful timeout.
            if not server.server_state.tasks:
                for connection in list(server.server_state.connections):
                    cycle = getattr(connection, 'cycle', None)
                    if cycle is None or getattr(cycle, 'response_complete', False):
                        transport = getattr(connection, 'transport', None)
                        if transport is not None:
                            transport.abort()
            grace = server.config.timeout_graceful_shutdown
            if grace is None:
                grace = 15.0
            try:
                await asyncio.wait_for(
                    server._wait_tasks_to_complete(),
                    timeout=grace,
                )
            except asyncio.TimeoutError:
                for connection in list(server.server_state.connections):
                    transport = getattr(connection, 'transport', None)
                    if transport is not None:
                        transport.abort()
                for task in list(server.server_state.tasks):
                    task.cancel(msg='Task cancelled, timeout graceful shutdown exceeded')
                if server.server_state.tasks:
                    await asyncio.gather(*list(server.server_state.tasks), return_exceptions=True)
            if not server.force_exit:
                await server.lifespan.shutdown()

        server.shutdown = fast_shutdown

    def _run(self, sockets):
        try:
            self.server.run(sockets=sockets)
        except BaseException as error:
            self.error = error
        finally:
            self._started.set()
            self._finished.set()

    def close(self):
        interruption = None
        while True:
            try:
                self.server.should_exit = True
                loop = self._loop
                exit_event = self._exit_event
                if loop is not None and exit_event is not None and not loop.is_closed():
                    try:
                        loop.call_soon_threadsafe(exit_event.set)
                    except RuntimeError:
                        pass
                # A first runtime interrupt can arrive during normal teardown,
                # after pytest has popped this finalizer. Preserve the owner
                # until run() has finished requests, lifespan and logging.
                # Use its completion event rather than trusting an interrupted
                # Thread.join() to retain its thread-liveness bookkeeping.
                self._finished.wait()
                self.thread.join()
                break
            except KeyboardInterrupt as error:
                if interruption is None:
                    interruption = error
        if interruption is not None:
            raise interruption
        if self.error is not None:
            raise RuntimeError('Test server failed') from self.error

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

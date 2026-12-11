"""Synchronous HTTP mutations execute on the application's writer runner."""
from functools import wraps
from inspect import iscoroutinefunction

from fastapi.routing import APIRoute


def journal_endpoint(endpoint):
    """This handler only publishes journal data through independent readers."""
    endpoint.journal_capture = True
    return endpoint


def include_commands(app, router, work):
    bind_commands(router, work)
    app.include_router(router)


def bind_commands(router, work):
    for route in router.routes:
        if (included := getattr(route, 'original_router', None)) is not None:
            bind_commands(included, work)
            continue
        if not isinstance(route, APIRoute) or not route.methods.intersection({'POST', 'PUT', 'PATCH', 'DELETE'}):
            continue
        endpoint = route.endpoint
        if iscoroutinefunction(endpoint) or getattr(endpoint, 'journal_capture', False):
            continue

        def bind(target):
            @wraps(target)
            def command(*args, **kwargs):
                @wraps(target)
                def invoke():
                    return target(*args, **kwargs)

                return work.command(invoke)
            return command

        # Inclusion builds a fresh dependant. Async handlers submit their
        # command explicitly after parsing the incoming body.
        route.endpoint = bind(endpoint)

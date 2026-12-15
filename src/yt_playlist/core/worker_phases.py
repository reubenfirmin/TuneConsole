"""Context-local worker phase attribution shared by the coordinator and execution ledger."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

_RUNNING = ContextVar('worker_execution', default=())


@contextmanager
def worker_phase(phase):
    """Attribute only the innermost job; nested publishers share their grant."""
    running = _RUNNING.get()
    if not running:
        yield
        return
    controller, job, execution = running[-1]
    previous = controller._switch(execution, job, phase)
    try:
        yield
    finally:
        controller._switch(execution, job, previous)


@contextmanager
def waiting_for_publication():
    """Neither queue waiting nor diagnostic file I/O holds a worker phase."""
    with worker_phase(None):
        running = _RUNNING.get()
        if running and not running[-1][2].provisional:
            running[-1][0].observe()
        try:
            yield
        finally:
            if running and not running[-1][2].provisional:
                running[-1][0].observe()


def worker_publication(target):
    """Carry job attribution to the writer without copying reader capabilities."""
    running = _RUNNING.get()
    if running:
        controller, job, _ = running[-1]
        # A dispatched publication may outlive its calculation.
        running = ((controller, job, Execution()),)

    def publish():
        token = _RUNNING.set(running)
        try:
            return target()
        finally:
            _RUNNING.reset(token)

    return publish


def skip_current_record():
    """Mark the innermost active worker execution so no ledger row is persisted."""
    stack = _RUNNING.get()
    if stack:
        stack[-1][2].record = False


def set_current_status(status):
    """Update the innermost active worker execution status."""
    stack = _RUNNING.get()
    if stack:
        stack[-1][2].status = status


@dataclass
class Execution:
    status: str = 'completed'
    result: str = ''
    record: bool = True
    provisional: bool = False

    def completed(self, value):
        """Retain a small outcome, never the worker's song/model payload."""
        if isinstance(value, int) and not isinstance(value, bool):
            self.result = f'{value:,} processed'
        elif isinstance(value, dict):
            self.status = value.get('outcome', value.get('status', self.status))
            if value.get('deferred'):
                self.status = 'deferred'
            if isinstance(value.get('count'), int):
                self.result = f"{value['count']:,} processed"
            if value.get('error') or value.get('exit_code') not in (None, 0):
                self.status = 'failed'
            if value.get('exit_code') is not None:
                self.result = f"Exit code {value['exit_code']}"
        elif getattr(value, 'error', None):
            self.status = 'failed'
        elif getattr(value, 'outcome', None):
            self.status = value.outcome
        elif getattr(value, 'status', None) in {'failed', 'deferred', 'cancelled'}:
            self.status = value.status

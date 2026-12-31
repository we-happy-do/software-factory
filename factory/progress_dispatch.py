"""L4 best-effort FIFO for ordinary, persisted progress transitions."""

from __future__ import annotations

from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from queue import Queue
from threading import Event, Lock, Thread

from factory import reporting
from factory.cmd_runner import CancellableCommand
from factory.models import IntakeSpec, RepoConfig, RunState
from factory.progress import select_event
from factory.runner.base import AgentRunner
from factory.runner.paseo import progress_command
from factory.store import RunStore


@dataclass
class _Item:
    caller: str
    event: str
    state: RunState
    cfg: RepoConfig


class ProgressDispatch:
    """One producer (the worker loop), one lazy sender. Never queue mutable state."""

    def __init__(self, store: RunStore, cfg: RepoConfig, intake: IntakeSpec, runner: AgentRunner):
        self.store, self.cfg, self.intake, self.runner = store, cfg, intake, runner
        self._thread: Thread | None = None
        self._queue: Queue[_Item | None] = Queue()
        self._lock = Lock()
        self._closed = False
        self._cancel = Event()
        self._command = CancellableCommand()

    def _error(self, event: str, caller: str, exc: Exception) -> None:
        with suppress(Exception):
            reporting.log_notify_error(self.store, event, caller, exc)

    def submit(self, st: RunState) -> None:
        caller, event = "", "PROGRESS"
        try:
            with self._lock:
                if self._closed:
                    return
            caller = (st.caller_agent_id or "").strip()
            if not caller or not callable(getattr(self.runner, "send_message", None)):
                return
            selected = select_event(st, self.cfg)
            if selected not in ("PROGRESS", "PR_OPENED"):
                return
            event = selected
            if not reporting.claim_notification(self.store, st):
                return
            item = _Item(caller, event, deepcopy(st), deepcopy(self.cfg))
            if self._thread is None:
                thread = Thread(target=self._send, name=f"factory-progress-{st.run_id}", daemon=True)
                thread.start()
                self._thread = thread
            self._queue.put_nowait(item)
        except Exception as exc:
            self._error(event, caller, exc)

    def _send(self) -> None:
        # This context lives only on the dedicated sender thread, including bound send methods.
        progress_command.set(self._command)
        while (item := self._queue.get()) is not None:
            if self._cancel.is_set():
                return
            try:
                message = reporting.render_paseo_callback_message(
                    item.event, self.intake, item.state, self.store.run_dir, repo_cfg=item.cfg,
                )
                if not self._cancel.is_set():
                    reporting.send_callback(self.store, self.runner, item.caller, item.event, message)
            except Exception as exc:
                self._error(item.event, item.caller, exc)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        if self._thread is None:
            return
        try:
            self._queue.put(None)
            # Reserve the last 100 ms of the drain budget for guard cleanup.
            self._thread.join(timeout=0.9)
            if self._thread.is_alive():
                dropped = max(0, self._queue.qsize() - 1)
                raise TimeoutError(f"Progress drain timed out, dropped={dropped}")
        except Exception as exc:
            self._cancel.set()
            try:
                self._command.cancel()
                self._thread.join(timeout=0.1)
            except Exception as cancel_error:
                self._error("PROGRESS", "", cancel_error)
            self._error("PROGRESS", "", exc)

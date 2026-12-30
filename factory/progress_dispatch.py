"""L4 best-effort FIFO for ordinary, persisted progress transitions."""

from __future__ import annotations

from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field
from queue import Queue
from threading import Event, Lock, Thread
from time import monotonic

from factory import reporting
from factory.cmd_runner import CancellableCommand
from factory.execution import ExecutionView, Observation, describe_execution
from factory.models import IntakeSpec, RepoConfig, RunState
from factory.navigation import TargetProof, navigation
from factory.progress import select_event
from factory.runner.base import AgentRunner
from factory.runner.paseo import progress_command
from factory.store import RunStore


def _edge(st: RunState) -> tuple:
    cp = st.ui_checkpoint or {}
    return (st.run_id, st.repo_name, len(st.history), st.state, st.verify_substep, st.reverify_origin,
            st.origin_agent_id, st.worktree_path, st.pr_number, st.head_sha,
            *(cp.get(k) for k in ("cycle", "attempt", "phase", "sequence", "scope_sequence", "closed")))


def _binding_valid(st: RunState) -> bool:
    binding, active = st.paseo_workspace, st.active_agent
    if binding is None:
        return True
    return bool(
        binding.phase == "bound" and not binding.error and binding.run_id == st.run_id
        and binding.path and binding.path == st.worktree_path
        and binding.workspace_id and binding.workspace_id == binding.receipt_id
        and (not active or (
            active.dispatch_token and binding.agent_ids.count(active.agent_id) == 1
            and binding.dispatch_tokens.get(active.agent_id, active.dispatch_token) == active.dispatch_token
        ))
    )


def _identity(st: RunState) -> tuple:
    active, pending, binding = st.active_agent, st.pending_dispatch, st.paseo_workspace
    return (
        (binding.run_id, binding.target_key, binding.root, binding.path, binding.project_id,
         binding.workspace_id, binding.server_id, binding.phase, binding.receipt_id) if binding else None,
        active.dispatch_token if active else pending.token if pending else None,
        active.round_num if active else pending.round_num if pending else None,
        active.agent_id if active else pending.receipt_agent_id if pending else None,
    )


@dataclass
class _Item:
    caller: str
    event: str
    state: RunState
    cfg: RepoConfig
    deadline: float
    identity: tuple
    ready: Event = field(default_factory=Event)
    evidence: ExecutionView | None = None
    proof: TargetProof | None = None
    stale: bool = False

    def expire(self) -> None:
        self.stale = True
        self.ready.set()

    def execution(self) -> ExecutionView:
        expired = self.stale or monotonic() >= self.deadline
        if self.evidence is None:
            return ExecutionView("unknown", "上次观测：等待回执" if expired else "等待回执",
                                 "last_seen" if expired else "awaiting_receipt")
        if expired:
            action = self.evidence.action.removeprefix("正在")
            return ExecutionView("unknown", f"上次观测：{action}", "last_seen", observed_at=self.evidence.observed_at)
        return self.evidence


class ProgressDispatch:
    """One producer (the worker loop), one lazy sender. Never queue mutable state."""

    def __init__(self, store: RunStore, cfg: RepoConfig, intake: IntakeSpec, runner: AgentRunner):
        self.store, self.cfg, self.intake, self.runner = store, cfg, intake, runner
        self._thread: Thread | None = None
        self._queue: Queue[_Item | None] = Queue()
        self._lock = Lock()
        self._current: _Item | None = None
        self._closed = False
        self._cancel = Event()
        self._command = CancellableCommand()

    def _error(self, event: str, caller: str, exc: Exception) -> None:
        with suppress(Exception):
            reporting.log_notify_error(self.store, event, caller, exc)

    def invalidate(self) -> None:
        with self._lock:
            if self._current and self._current.evidence:
                self._current.expire()

    def observe(self, st: RunState, obs: Observation, proof: TargetProof | None = None) -> None:
        try:
            view = describe_execution(st, obs)
            identity = _identity(st)
            valid = _binding_valid(st)
            with self._lock:
                item = self._current
                if not item or item.stale or self._closed:
                    return
                if (_edge(st) != _edge(item.state)
                        or any(a is not None and a != b for a, b in zip(item.identity, identity, strict=True))
                        or (st.pending_dispatch and st.pending_dispatch.receipt_conflict)
                        or not valid
                        or not st.dispatch_matches(st.state)):
                    item.expire()
                    return
                item.identity = identity
                if item.evidence:
                    first = item.evidence
                    if (first.actor, first.action, first.agent_id) != (view.actor, view.action, view.agent_id):
                        item.expire()
                elif monotonic() < item.deadline and view.confidence == "confirmed":
                    if view.agent_id and item.state.paseo_workspace is None:
                        item.state.paseo_workspace = deepcopy(st.paseo_workspace)
                    item.proof = proof
                    item.evidence = view
                    item.ready.set()
        except Exception as exc:
            self._error("PROGRESS", st.caller_agent_id or "", exc)

    def submit(self, st: RunState) -> None:
        caller, event = "", "PROGRESS"
        try:
            with self._lock:
                if self._closed:
                    return
                if self._current and _edge(st) != _edge(self._current.state):
                    self._current.expire()
            caller = (st.caller_agent_id or "").strip()
            if not caller or not callable(getattr(self.runner, "send_message", None)):
                return
            selected = select_event(st, self.cfg)
            if selected not in ("PROGRESS", "PR_OPENED"):
                return
            event = selected
            if not reporting.claim_notification(self.store, st):
                return
            deadline = monotonic() + 0.250
            item = _Item(caller, event, deepcopy(st), deepcopy(self.cfg), deadline, _identity(st))
            with self._lock:
                self._current = item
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
                item.ready.wait(max(0, item.deadline - monotonic()))
                while not self._cancel.is_set():
                    with self._lock:
                        execution = item.execution()
                    message = reporting.render_paseo_callback_message(
                        item.event, self.intake, item.state, self.store.run_dir, repo_cfg=item.cfg,
                        execution=execution, navigation=navigation(item.state, execution, item.proof)["links"],
                    )
                    with self._lock:
                        if execution != item.execution():
                            continue
                        if self._current is item:
                            self._current = None
                    if not self._cancel.is_set():
                        reporting.send_callback(self.store, self.runner, item.caller, item.event, message)
                    break
            except Exception as exc:
                self._error(item.event, item.caller, exc)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._current:
                self._current.ready.set()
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

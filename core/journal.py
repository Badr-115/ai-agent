"""Opt-in, content-free, atomic run checkpoints for trusted local workspaces.

Only read-only interrupted sessions are resumable. Write/test sessions may leave
side effects after a crash; the journal deliberately does not replay them or
pretend that the in-memory rollback survived. This is not OS-level isolation.
"""
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from .protocol import RunMetrics, RunStatus


class JournalError(ValueError):
    pass


ToolAction = Literal["list_files", "read_file", "search_text", "preview_file", "write_file", "run_check"]


class ToolRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    step: int = Field(ge=1, le=20)
    tool: ToolAction
    ok: bool
    elapsed_ms: int = Field(ge=0)


class Checkpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1] = 1
    run_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    workspace_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    goal_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    max_steps: int = Field(ge=1, le=20)
    allow_writes: bool = False
    allow_checks: bool = False
    status: Literal["running"] | RunStatus = "running"
    last_tool: ToolAction | None = None
    last_tool_ok: bool | None = None
    metrics: RunMetrics = Field(default_factory=RunMetrics)
    tool_events: list[ToolRecord] = Field(default_factory=list, max_length=20)


def _directory(root: Path, *, create=False) -> Path:
    directory = root.resolve(strict=True) / ".agent-runs"
    if directory.is_symlink():
        raise JournalError("Journal directory may not be a symlink.")
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    if not directory.is_dir() or directory.is_symlink():
        raise JournalError("Journal directory is missing or unsafe.")
    if os.name != "nt" and stat.S_IMODE(directory.stat().st_mode) & 0o077:
        raise JournalError("Journal directory must be private (mode 0700).")
    return directory


def _path(directory: Path, run_id: str, suffix: str) -> Path:
    if not isinstance(run_id, str) or re.fullmatch(r"[0-9a-f]{32}", run_id) is None:
        raise JournalError("Invalid run ID.")
    path = directory / (run_id + suffix)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise JournalError("Unsafe journal path.")
    return path


def _load(path: Path) -> Checkpoint:
    try:
        if path.stat().st_size > 32_768:
            raise JournalError("Checkpoint exceeds size limit.")
        with path.open("rb") as file:
            data = file.read(32_769)
        if len(data) > 32_768:
            raise JournalError("Checkpoint exceeds size limit.")
        state = Checkpoint.model_validate_json(data)
        m = state.metrics
        if (m.model_attempts > state.max_steps or m.model_responses > m.model_attempts
                or m.tool_calls > m.model_responses or m.usage_samples > m.model_attempts
                or any(n > m.usage_samples for n in (m.input_token_samples,
                        m.output_token_samples, m.total_token_samples))
                or len(state.tool_events) != m.tool_calls
                or any(e.step > m.model_attempts for e in state.tool_events)
                or any(a.step >= b.step for a, b in zip(state.tool_events, state.tool_events[1:]))):
            raise JournalError("Checkpoint counts are inconsistent.")
        return state
    except (OSError, ValidationError) as exc:
        raise JournalError("Checkpoint unavailable or invalid.") from exc


@contextmanager
def _lock(path: Path):
    # The lock remains held by the OS only while this process is alive. No stale
    # PID guessing or automatic deletion of another process's lock after a crash.
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise JournalError("Journal lock is not a regular file.")
        try:
            if os.name == "nt":
                import msvcrt
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise JournalError("Run already locked or lock unavailable.") from exc
        yield
    finally:
        os.close(fd)


class RunJournal:
    def __init__(self, path: Path, data: Checkpoint):
        self.path = path
        self.data = data

    @classmethod
    @contextmanager
    def open(cls, workspace: Path, goal: str, *, max_steps: int,
             allow_writes=False, allow_checks=False, resume_id=None):
        root = Path(workspace).resolve(strict=True)
        directory = _directory(root, create=True)
        run_id = resume_id if resume_id is not None else uuid4().hex
        path = _path(directory, run_id, ".json")
        root_hash = sha256(str(root).encode()).hexdigest()
        goal_hash = sha256(goal.strip().encode()).hexdigest()
        with _lock(_path(directory, run_id, ".lock")):
            if resume_id is not None:
                state = _load(path)
                if (state.run_id != run_id or state.workspace_digest != root_hash
                        or state.goal_digest != goal_hash or state.max_steps != max_steps):
                    raise JournalError("Resume requires the same goal, workspace and model-step budget.")
                if (state.allow_writes or state.allow_checks or allow_writes or allow_checks):
                    raise JournalError("Interrupted write/test runs require manual review; automatic resume is disabled.")
                if state.status != "running" or state.metrics.model_attempts >= state.max_steps:
                    raise JournalError("Run is finished or has exhausted its model-step budget.")
            else:
                if path.exists():
                    raise JournalError("Run ID collision.")
                state = Checkpoint(run_id=run_id, workspace_digest=root_hash, goal_digest=goal_hash,
                                   max_steps=max_steps, allow_writes=allow_writes, allow_checks=allow_checks)
            journal = cls(path, state)
            journal.save()
            yield journal

    @staticmethod
    def inspect(workspace: Path, run_id: str) -> dict:
        state = _load(_path(_directory(Path(workspace)), run_id, ".json"))
        if state.run_id != run_id or state.workspace_digest != sha256(str(Path(workspace).resolve()).encode()).hexdigest():
            raise JournalError("Checkpoint identity mismatch.")
        return state.model_dump(mode="json")

    def save(self):
        # Atomic replacement with a flushed, private temporary file; if a crash
        # occurs before replacement, readers still find the prior checkpoint.
        _path(self.path.parent, self.data.run_id, ".json")
        temp = None
        try:
            with tempfile.NamedTemporaryFile(mode="wb", dir=self.path.parent,
                                             prefix=".checkpoint-", delete=False) as f:
                temp = Path(f.name)
                f.write(self.data.model_dump_json(indent=2).encode("utf-8"))
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, self.path)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def validate_context(self, root: Path, goal: str):
        if (self.data.status != "running" or
                self.data.workspace_digest != sha256(str(root.resolve()).encode()).hexdigest() or
                self.data.goal_digest != sha256(goal.strip().encode()).hexdigest()):
            raise JournalError("Agent context does not match a running checkpoint.")

    def record_tool(self, step: int, tool: ToolAction, ok: bool, elapsed_ms: int):
        record = ToolRecord(step=step, tool=tool, ok=ok, elapsed_ms=elapsed_ms)
        self.data.last_tool = tool
        self.data.last_tool_ok = ok
        self.data.tool_events.append(record)
        self.save()

    def reserve_model(self):
        if self.data.status != "running":
            raise JournalError("Cannot reserve a model step for a finished run.")
        if self.data.metrics.model_attempts >= self.data.max_steps:
            raise JournalError("Model-step budget exhausted.")
        self.data.metrics.model_attempts += 1
        self.save()  # reserve before the provider call; an uncertain call stays counted

    def finish(self, status: RunStatus):
        self.data.status = status
        self.save()

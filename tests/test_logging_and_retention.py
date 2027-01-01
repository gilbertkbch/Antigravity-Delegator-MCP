"""Tests for rotating sanitized file logging and archive retention bounds."""

from __future__ import annotations

import datetime as dt
import io
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agy_opencode_mcp.config import (
    DEFAULT_ARCHIVE_MAX_AGE_DAYS,
    DEFAULT_ARCHIVE_MAX_TOOL_OUTPUT_CHARS,
    DEFAULT_ARCHIVE_MAX_TOTAL_BYTES,
    DEFAULT_LOG_BACKUP_COUNT,
    DEFAULT_LOG_LEVEL,
    DEFAULT_LOG_MAX_BYTES,
    DEFAULT_LOG_MAX_TOTAL_BYTES,
    ServerConfig,
    default_log_dir,
)
from agy_opencode_mcp.contract.models import TokenUsage, VerificationResult
from agy_opencode_mcp.daemon.manager import DaemonManager
from agy_opencode_mcp.logging_setup import (
    DaemonLogWriter,
    SanitizingFormatter,
    configure_server_logging,
    get_daemon_log_writer,
)
from agy_opencode_mcp.session.archiver import (
    _render_messages_markdown,
    _render_tool_block,
    archive_discovery_turn,
    archive_session_turn,
    prune_archives_sync,
)
from agy_opencode_mcp.stream.sanitize import sanitize_text
from agy_opencode_mcp.util.locks import CrossProcessFileLock

_LOGGER_NAME = "agy_opencode_mcp"
_ENV_KEYS = (
    "DELEGATION_LOG_DIR",
    "DELEGATION_LOG_LEVEL",
    "DELEGATION_LOG_MAX_BYTES",
    "DELEGATION_LOG_BACKUP_COUNT",
    "DELEGATION_LOG_MAX_TOTAL_BYTES",
    "DELEGATION_ARCHIVE_MAX_TOTAL_BYTES",
    "DELEGATION_ARCHIVE_MAX_AGE_DAYS",
    "DELEGATION_ARCHIVE_MAX_TOOL_OUTPUT_CHARS",
)


@pytest.fixture(autouse=True)
def _restore_server_logger():
    logger = logging.getLogger(_LOGGER_NAME)
    original_handlers = list(logger.handlers)
    original_level = logger.level
    original_propagate = logger.propagate
    yield
    for handler in list(logger.handlers):
        if handler not in original_handlers:
            logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass
    logger.setLevel(original_level)
    logger.propagate = original_propagate


def _config(log_dir: Path, **overrides):
    values = {
        "log_dir": log_dir,
        "log_level": "INFO",
        "log_max_bytes": 1024 * 1024,
        "log_backup_count": 3,
        "log_max_total_bytes": 0,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _write_archive(path: Path, text: str, mtime: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.utime(path, (mtime, mtime))


def test_config_logging_and_archive_defaults(monkeypatch, tmp_path: Path) -> None:
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    cfg = ServerConfig.from_env(default_directory=tmp_path)
    assert cfg.log_dir == default_log_dir()
    assert cfg.log_dir == (
        Path.home() / ".gemini" / "runtime" / "antigravity-delegation-mcp" / "logs"
    )
    assert cfg.log_level == DEFAULT_LOG_LEVEL == "INFO"
    assert cfg.log_max_bytes == DEFAULT_LOG_MAX_BYTES == 5_242_880
    assert cfg.log_backup_count == DEFAULT_LOG_BACKUP_COUNT == 3
    assert cfg.log_max_total_bytes == DEFAULT_LOG_MAX_TOTAL_BYTES == 41_943_040
    assert cfg.archive_max_total_bytes == DEFAULT_ARCHIVE_MAX_TOTAL_BYTES == 104_857_600
    assert cfg.archive_max_age_days == DEFAULT_ARCHIVE_MAX_AGE_DAYS == 30
    assert (
        cfg.archive_max_tool_output_chars
        == DEFAULT_ARCHIVE_MAX_TOOL_OUTPUT_CHARS
        == 50_000
    )


def test_config_logging_and_archive_env_overrides(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DELEGATION_LOG_DIR", str(tmp_path / "custom-logs"))
    monkeypatch.setenv("DELEGATION_LOG_LEVEL", "debug")
    monkeypatch.setenv("DELEGATION_LOG_MAX_BYTES", "1234")
    monkeypatch.setenv("DELEGATION_LOG_BACKUP_COUNT", "7")
    monkeypatch.setenv("DELEGATION_LOG_MAX_TOTAL_BYTES", "4321")
    monkeypatch.setenv("DELEGATION_ARCHIVE_MAX_TOTAL_BYTES", "9876")
    monkeypatch.setenv("DELEGATION_ARCHIVE_MAX_AGE_DAYS", "12")
    monkeypatch.setenv("DELEGATION_ARCHIVE_MAX_TOOL_OUTPUT_CHARS", "3456")
    cfg = ServerConfig.from_env(default_directory=tmp_path)
    assert cfg.log_dir == tmp_path / "custom-logs"
    assert cfg.log_level == "DEBUG"
    assert cfg.log_max_bytes == 1234
    assert cfg.log_backup_count == 7
    assert cfg.log_max_total_bytes == 4321
    assert cfg.archive_max_total_bytes == 9876
    assert cfg.archive_max_age_days == 12
    assert cfg.archive_max_tool_output_chars == 3456

    for key in (
        "DELEGATION_LOG_MAX_BYTES",
        "DELEGATION_LOG_BACKUP_COUNT",
        "DELEGATION_LOG_MAX_TOTAL_BYTES",
        "DELEGATION_ARCHIVE_MAX_TOTAL_BYTES",
        "DELEGATION_ARCHIVE_MAX_AGE_DAYS",
        "DELEGATION_ARCHIVE_MAX_TOOL_OUTPUT_CHARS",
    ):
        monkeypatch.setenv(key, "-9")
    clamped = ServerConfig.from_env(default_directory=tmp_path)
    assert clamped.log_max_bytes == 0
    assert clamped.log_backup_count == 0
    assert clamped.log_max_total_bytes == 0
    assert clamped.archive_max_total_bytes == 0
    assert clamped.archive_max_age_days == 0
    assert clamped.archive_max_tool_output_chars == 0


def test_server_log_rotates_with_tiny_max_bytes(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    cfg = _config(
        log_dir,
        log_max_bytes=120,
        log_backup_count=2,
        log_max_total_bytes=0,
    )
    log_path = configure_server_logging(cfg)
    assert log_path == log_dir / "server.log"
    logger = logging.getLogger(_LOGGER_NAME)
    for index in range(10):
        logger.info("message %d %s", index, "x" * 90)
    assert log_path.is_file()
    assert (log_dir / "server.log.1").is_file()


def test_total_dir_cap_keeps_active_log_and_bounds_sum(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True)
    for index in (1, 2, 3):
        old = log_dir / f"server.log.{index}"
        old.write_text("a" * 400, encoding="utf-8")
        os.utime(old, (1000 + index, 1000 + index))
    cap = 600
    cfg = _config(
        log_dir,
        log_max_bytes=120,
        log_backup_count=5,
        log_max_total_bytes=cap,
    )
    log_path = configure_server_logging(cfg)
    logger = logging.getLogger(_LOGGER_NAME)
    for index in range(8):
        logger.info("entry %d %s", index, "z" * 90)
    assert log_path.is_file()
    all_logs = [
        path
        for path in log_dir.glob("*.log*")
        if not path.name.endswith(".lock")
    ]
    assert sum(path.stat().st_size for path in all_logs) <= cap


def test_logging_writes_nothing_to_stdout(tmp_path: Path, capsys) -> None:
    log_dir = tmp_path / "logs"
    cfg = _config(log_dir)
    configure_server_logging(cfg)
    logger = logging.getLogger(_LOGGER_NAME)
    logger.info("hello file only")
    logger.warning("another file only warning")
    writer = DaemonLogWriter(
        log_dir, max_bytes=1024, backup_count=2, max_total_bytes=0
    )
    writer.write_line("daemon line only\n", pid=42, canonical_root=tmp_path)
    writer.close()
    assert capsys.readouterr().out == ""


def test_logging_writes_nothing_to_stdout_capfd(tmp_path: Path, capfd) -> None:
    log_dir = tmp_path / "logs"
    cfg = _config(log_dir)
    configure_server_logging(cfg)
    logger = logging.getLogger(_LOGGER_NAME)
    logger.info("hello file only via fd")
    writer = DaemonLogWriter(
        log_dir, max_bytes=1024, backup_count=2, max_total_bytes=0
    )
    writer.write_line("daemon line only\n", pid=42, canonical_root=tmp_path)
    writer.close()
    assert capfd.readouterr().out == ""


def test_server_log_redacts_message_and_traceback(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    secret = "topsecretpassword123"
    cfg = _config(log_dir)
    log_path = configure_server_logging(cfg, secrets_provider=lambda: [secret])
    logger = logging.getLogger(_LOGGER_NAME)
    logger.warning("leaked %s and sk-1234567890abcdef1234", secret)
    try:
        raise RuntimeError(f"boom {secret} sk-abcdef1234567890abcdef")
    except RuntimeError:
        logger.warning("operation failed", exc_info=True)
    content = log_path.read_text(encoding="utf-8")
    assert secret not in content
    assert "sk-1234567890abcdef1234" not in content
    assert "sk-abcdef1234567890abcdef" not in content
    assert "[REDACTED]" in content
    assert "[REDACTED_KEY]" in content
    assert "Traceback" in content


def test_sanitizing_formatter_swallows_provider_error_and_keeps_record_clean() -> None:
    def _boom():
        raise RuntimeError("provider unavailable")

    formatter = SanitizingFormatter("%(message)s", secrets_provider=_boom)
    record = logging.LogRecord(
        "test",
        logging.INFO,
        __file__,
        0,
        "token sk-1234567890abcdef1234",
        (),
        None,
    )
    rendered = formatter.format(record)
    assert "sk-1234567890abcdef1234" not in rendered
    assert "[REDACTED_KEY]" in rendered

    try:
        raise ValueError("secret sk-abcdef1234567890abcdef")
    except ValueError:
        import sys

        record2 = logging.LogRecord(
            "test",
            logging.ERROR,
            __file__,
            0,
            "failed",
            (),
            sys.exc_info(),
        )
    formatter.format(record2)
    assert record2.exc_text is None


def test_configure_server_logging_is_idempotent(tmp_path: Path) -> None:
    cfg = _config(tmp_path / "logs")
    first = configure_server_logging(cfg)
    second = configure_server_logging(cfg)
    assert first == second
    logger = logging.getLogger(_LOGGER_NAME)
    matching = [
        handler
        for handler in logger.handlers
        if getattr(handler, "_agy_opencode_file_handler", False)
    ]
    assert len(matching) == 1


def test_daemon_log_writer_writes_sanitized_rotating_lines(tmp_path: Path) -> None:
    secret = "daemonsecretpw"
    writer = DaemonLogWriter(
        tmp_path, max_bytes=120, backup_count=2, max_total_bytes=0
    )
    writer.write_line(
        f"server password {secret} sk-1234567890abcdef1234\n",
        pid=4321,
        canonical_root=tmp_path,
        secrets=[secret],
    )
    content = (tmp_path / "daemon.log").read_text(encoding="utf-8")
    line = content.splitlines()[0]
    assert line.split(" pid=", 1)[0]
    dt.datetime.fromisoformat(line.split(" ", 1)[0])
    assert "pid=4321" in content
    assert f"root={tmp_path}" in content
    assert secret not in content
    assert "sk-1234567890abcdef1234" not in content
    assert "[REDACTED]" in content
    for _ in range(8):
        writer.write_line("y" * 100, pid=4321, canonical_root=tmp_path)
    writer.close()
    assert (tmp_path / "daemon.log").is_file()
    assert (tmp_path / "daemon.log.1").is_file()


def test_get_daemon_log_writer_caches_by_log_dir(tmp_path: Path) -> None:
    cfg = _config(tmp_path / "logs")
    first = get_daemon_log_writer(cfg)
    second = get_daemon_log_writer(cfg)
    assert first is not None
    assert first is second
    first.close()


def test_prune_archives_age_bounds_and_non_markdown_untouched(tmp_path: Path) -> None:
    now = 2_000_000_000.0
    sessions = tmp_path / ".agents" / "opencode" / "sessions"
    discovery = tmp_path / ".agents" / "discovery"
    old_sessions = sessions / "old.md"
    new_sessions = sessions / "new.md"
    old_discovery = discovery / "old_disc.md"
    non_md = sessions / "notes.txt"
    outside = tmp_path / "elsewhere" / "old.md"
    _write_archive(old_sessions, "old", now - 40 * 86400)
    _write_archive(new_sessions, "new", now - 1 * 86400)
    _write_archive(old_discovery, "old", now - 40 * 86400)
    _write_archive(non_md, "keep", now - 400 * 86400)
    _write_archive(outside, "keep", now - 400 * 86400)

    deleted = prune_archives_sync(
        tmp_path, ".agents", max_total_bytes=0, max_age_days=30, now=now
    )
    assert {path.resolve() for path in deleted} == {
        old_sessions.resolve(),
        old_discovery.resolve(),
    }
    assert not old_sessions.exists()
    assert not old_discovery.exists()
    assert new_sessions.exists()
    assert non_md.exists()
    assert outside.exists()


def test_prune_archives_size_lru_across_sessions_and_discovery(tmp_path: Path) -> None:
    now = 2_000_000_000.0
    sessions = tmp_path / ".agents" / "opencode" / "sessions"
    discovery = tmp_path / ".agents" / "discovery"
    oldest = sessions / "oldest.md"
    middle = discovery / "middle.md"
    newest = sessions / "newest.md"
    _write_archive(oldest, "a" * 100, now - 300)
    _write_archive(middle, "b" * 100, now - 200)
    _write_archive(newest, "c" * 100, now - 100)

    deleted = prune_archives_sync(
        tmp_path, ".agents", max_total_bytes=150, max_age_days=0, now=now
    )
    assert {path.resolve() for path in deleted} == {
        oldest.resolve(),
        middle.resolve(),
    }
    assert not oldest.exists()
    assert not middle.exists()
    assert newest.exists()


def test_prune_archives_never_deletes_protected_files(tmp_path: Path) -> None:
    now = 2_000_000_000.0
    sessions = tmp_path / ".agents" / "opencode" / "sessions"
    protected_old = sessions / "protected-old.md"
    other_old = sessions / "other-old.md"
    recent = sessions / "recent.md"
    _write_archive(protected_old, "p" * 100, now - 100 * 86400)
    _write_archive(other_old, "o" * 100, now - 50 * 86400)
    _write_archive(recent, "r" * 100, now - 10 * 86400)

    # Age pruning protects the explicit path.
    deleted_age = prune_archives_sync(
        tmp_path,
        ".agents",
        max_total_bytes=0,
        max_age_days=30,
        protect_paths=(protected_old,),
        now=now,
    )
    assert {path.resolve() for path in deleted_age} == {other_old.resolve()}
    assert protected_old.exists()

    # Size pruning never removes the protected file even though it is the oldest and over cap.
    _write_archive(other_old, "o" * 100, now - 40 * 86400)
    deleted_size = prune_archives_sync(
        tmp_path,
        ".agents",
        max_total_bytes=200,
        max_age_days=0,
        protect_paths=(protected_old,),
        now=now,
    )
    assert protected_old.exists()
    assert {path.resolve() for path in deleted_size} == {other_old.resolve()}
    assert recent.exists()


def test_prune_archives_zero_limits_disable_pruning(tmp_path: Path) -> None:
    now = 2_000_000_000.0
    sessions = tmp_path / ".agents" / "opencode" / "sessions"
    old_file = sessions / "old.md"
    _write_archive(old_file, "x" * 5000, now - 500 * 86400)
    deleted = prune_archives_sync(
        tmp_path, ".agents", max_total_bytes=0, max_age_days=0, now=now
    )
    assert deleted == []
    assert old_file.exists()


def test_tool_output_truncation_marker_and_counts() -> None:
    raw = "A" * 40 + "MIDDLE" + "B" * 54
    assert len(raw) == 100
    block = {
        "tool": "read",
        "state": {"status": "completed", "output": raw},
    }
    rendered = "\n".join(_render_tool_block(block, (), max_tool_output_chars=30))
    assert "[archived tool output truncated: kept 30 of 100 chars]" in rendered
    assert "MIDDLE" not in rendered
    assert "A" * 20 in rendered
    assert "B" * 10 in rendered

    messages = [
        {
            "id": "m1",
            "type": "assistant",
            "content": [
                {
                    "type": "tool",
                    "tool": "read",
                    "state": {"status": "completed", "output": raw},
                }
            ],
        }
    ]
    truncated = _render_messages_markdown(
        messages, (), max_tool_output_chars=30
    )
    assert "[archived tool output truncated: kept 30 of 100 chars]" in truncated
    untruncated = _render_messages_markdown(messages, ())
    assert raw in untruncated
    assert "truncated" not in untruncated


@pytest.mark.asyncio
async def test_archive_session_turn_with_limits_prunes_older_and_keeps_new(
    tmp_path: Path,
) -> None:
    sessions = tmp_path / ".agents" / "opencode" / "sessions"
    old_file = sessions / "ses_old.md"
    _write_archive(old_file, "old" * 100, time.time() - 1000)
    long_output = "X" * 200
    messages = [
        {"id": "m1", "type": "user", "payload": {"text": "hello"}},
        {
            "id": "m2",
            "type": "assistant",
            "content": [
                {
                    "type": "tool",
                    "tool": "read",
                    "state": {"status": "completed", "output": long_output},
                }
            ],
        },
    ]
    rel = await archive_session_turn(
        repo_root=tmp_path,
        archive_dir=".agents",
        session_id="ses_new",
        status="completed",
        objective="Retain recent archive only",
        authorized_files=[],
        files_changed=[],
        scope_violations=[],
        verification=VerificationResult(
            command="pytest", exit_code=0, output_tail="", skipped=True
        ),
        token_usage=TokenUsage(input=1, output=1, cost_usd=0.0),
        tool_trace=[],
        summary="done",
        messages=messages,
        max_total_bytes=1,
        max_age_days=0,
        max_tool_output_chars=50,
    )
    assert not old_file.exists()
    target = tmp_path / rel
    assert target.is_file()
    content = target.read_text(encoding="utf-8")
    assert "[archived tool output truncated: kept 50 of 200 chars]" in content


class _FakeDaemonProcess:
    def __init__(self, pid: int, stdout_lines: list[str], stderr_text: str = "") -> None:
        self.pid = pid
        self._exit_code: int | None = None
        self.stdout = io.StringIO("".join(stdout_lines))
        self.stderr = io.StringIO(stderr_text)
        self.terminated = False

    def poll(self) -> int | None:
        return self._exit_code

    def terminate(self) -> None:
        self.terminated = True
        self._exit_code = 0

    def kill(self) -> None:
        self.terminated = True
        self._exit_code = -9

    def wait(self, timeout: float | None = None) -> int:
        return self._exit_code or 0


async def _healthy_probe() -> bool:
    return True


class _GatedStderr:
    """Fake stderr pipe whose first `readline` blocks until `ready()` (bounded), then streams lines.

    Redaction reads daemon credentials at sink time, so gating on `credentials.is_set` makes the
    ephemeral-password redaction deterministic despite stderr being drained concurrently.
    """

    def __init__(self, text: str, ready, timeout_s: float = 5.0) -> None:
        self._buf = io.StringIO(text)
        self._ready = ready
        self._timeout_s = timeout_s
        self._gated = True

    def readline(self) -> str:
        if self._gated:
            deadline = time.monotonic() + self._timeout_s
            while not self._ready() and time.monotonic() < deadline:
                time.sleep(0.01)
            self._gated = False
        return self._buf.readline()


def test_server_logger_propagation_isolation(tmp_path: Path) -> None:
    root = logging.getLogger()
    root_stream = io.StringIO()
    capture = logging.StreamHandler(root_stream)
    root.addHandler(capture)
    dynamic_secret = "dyn-secret-propagation-7f3a9c"
    try:
        cfg = _config(tmp_path / "logs")
        log_path = configure_server_logging(cfg, secrets_provider=lambda: [dynamic_secret])
        logger = logging.getLogger(_LOGGER_NAME)
        assert logger.propagate is False
        logger.warning("isolation marker unique-propagation-check key=%s", dynamic_secret)
        logging.getLogger(f"{_LOGGER_NAME}.daemon").warning(
            "child logger marker unique-child-check key=%s", dynamic_secret
        )
        capture.flush()
        assert root_stream.getvalue() == ""
        content = log_path.read_text(encoding="utf-8")
        assert "unique-propagation-check" in content
        assert "unique-child-check" in content
        assert dynamic_secret not in content
        assert "[REDACTED]" in content
    finally:
        root.removeHandler(capture)


def test_basic_and_bearer_credentials_are_redacted(tmp_path: Path) -> None:
    basic_token = "c2VjcmV0OnBhc3M="
    bearer_token = "tok_1234567890abcdef"
    text = f"Authorization: Basic {basic_token}; Authorization: Bearer {bearer_token}"

    cleaned = sanitize_text(text)
    assert basic_token not in cleaned
    assert bearer_token not in cleaned
    assert "Basic [REDACTED]" in cleaned
    assert "Bearer [REDACTED]" in cleaned

    formatter = SanitizingFormatter("%(message)s")
    record = logging.LogRecord("test", logging.WARNING, __file__, 0, text, (), None)
    rendered = formatter.format(record)
    assert basic_token not in rendered
    assert bearer_token not in rendered
    assert "Basic [REDACTED]" in rendered
    assert "Bearer [REDACTED]" in rendered

    log_path = configure_server_logging(_config(tmp_path / "logs"))
    logging.getLogger(_LOGGER_NAME).warning("auth %s", text)
    content = log_path.read_text(encoding="utf-8")
    assert basic_token not in content
    assert bearer_token not in content
    assert "Basic [REDACTED]" in content
    assert "Bearer [REDACTED]" in content

    writer = DaemonLogWriter(
        tmp_path / "logs", max_bytes=1024 * 1024, backup_count=1, max_total_bytes=0
    )
    try:
        writer.write_line(text, pid=42, canonical_root=tmp_path)
    finally:
        writer.close()
    daemon_content = (tmp_path / "logs" / "daemon.log").read_text(encoding="utf-8")
    assert "pid=42" in daemon_content
    assert basic_token not in daemon_content
    assert bearer_token not in daemon_content
    assert "Basic [REDACTED]" in daemon_content
    assert "Bearer [REDACTED]" in daemon_content


def test_get_daemon_log_writer_refreshes_cache_when_limits_change(
    tmp_path: Path,
) -> None:
    log_dir = tmp_path / "logs"
    cfg = _config(
        log_dir, log_max_bytes=1024, log_backup_count=2, log_max_total_bytes=0
    )
    first = get_daemon_log_writer(cfg)
    assert first is not None
    assert get_daemon_log_writer(cfg) is first

    changed = _config(
        log_dir, log_max_bytes=4096, log_backup_count=5, log_max_total_bytes=2048
    )
    replacement = get_daemon_log_writer(changed)
    assert replacement is not None
    assert replacement is not first
    assert first.closed
    assert not replacement.closed
    assert replacement.limits == (4096, 5, 2048)
    assert get_daemon_log_writer(changed) is replacement
    replacement.close()

    after_close = get_daemon_log_writer(changed)
    assert after_close is not None
    assert after_close is not replacement
    assert not after_close.closed
    after_close.close()


@pytest.mark.asyncio
async def test_daemon_manager_wires_sanitized_stderr_to_daemon_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    log_dir = tmp_path / "logs"
    monkeypatch.setenv("DELEGATION_LOG_DIR", str(log_dir))
    monkeypatch.delenv("OPENCODE_AUTO_SERVE", raising=False)
    cfg = ServerConfig.from_env(tmp_path)
    monkeypatch.setattr(
        "agy_opencode_mcp.daemon.manager.resolve_opencode_binary", lambda _: "opencode"
    )
    fake_proc = _FakeDaemonProcess(
        pid=9876,
        stdout_lines=[
            "server listening on http://127.0.0.1:54339\n",
            "server password ephem_tok_xyz\n",
        ],
    )
    mgr = DaemonManager(cfg, spawn_fn=lambda cmd, **kwargs: fake_proc)
    # Stderr leaks the real ephemeral password plus Basic/Bearer tokens; gate it until the
    # manager has captured the password so redaction is deterministic.
    fake_proc.stderr = _GatedStderr(
        "leak pw=ephem_tok_xyz here\n"
        "Authorization: Basic c2VjcmV0OnBhc3M=\n"
        "Authorization: Bearer tok_1234567890abcdef\n",
        ready=lambda: mgr.credentials.is_set,
    )
    monkeypatch.setattr(mgr, "_probe_health", lambda: _healthy_probe())

    info = await mgr.ensure_running(tmp_path)
    assert info.state == "ready"
    if mgr._stderr_task is not None:
        await mgr._stderr_task
    await mgr.stop()
    assert fake_proc.terminated

    content = (log_dir / "daemon.log").read_text(encoding="utf-8")
    assert "pid=9876" in content
    assert f"root={tmp_path.resolve()}" in content
    assert "leak pw=" in content
    assert "ephem_tok_xyz" not in content
    assert "c2VjcmV0OnBhc3M=" not in content
    assert "tok_1234567890abcdef" not in content
    assert "Basic [REDACTED]" in content
    assert "Bearer [REDACTED]" in content
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "[opencode] leak pw=" in captured.err
    assert "ephem_tok_xyz" not in captured.err
    assert "c2VjcmV0OnBhc3M=" not in captured.err
    assert "tok_1234567890abcdef" not in captured.err

    writer = get_daemon_log_writer(cfg)
    if writer is not None:
        writer.close()


def test_unwritable_log_dir_is_resilient(tmp_path: Path, capsys) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    bad_log_dir = blocker / "logs"
    cfg = _config(bad_log_dir)

    log_path = configure_server_logging(cfg)
    assert log_path == bad_log_dir / "server.log"
    logging.getLogger(_LOGGER_NAME).info("must not raise")

    writer = DaemonLogWriter(
        bad_log_dir, max_bytes=1024, backup_count=2, max_total_bytes=0
    )
    assert writer.log_path == bad_log_dir / "daemon.log"
    writer.write_line("ignored", pid=123, canonical_root=tmp_path)
    writer.close()

    assert not bad_log_dir.exists()
    assert capsys.readouterr().out == ""


@pytest.mark.asyncio
async def test_daemon_manager_survives_unwritable_log_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    bad_log_dir = blocker / "logs"
    monkeypatch.setenv("DELEGATION_LOG_DIR", str(bad_log_dir))
    monkeypatch.delenv("OPENCODE_AUTO_SERVE", raising=False)
    cfg = ServerConfig.from_env(tmp_path)
    monkeypatch.setattr(
        "agy_opencode_mcp.daemon.manager.resolve_opencode_binary", lambda _: "opencode"
    )
    fake_proc = _FakeDaemonProcess(
        pid=9877,
        stdout_lines=[
            "server listening on http://127.0.0.1:54340\n",
            "server password ephem_tok_unwritable\n",
        ],
        stderr_text="fatal output line\n",
    )
    mgr = DaemonManager(cfg, spawn_fn=lambda cmd, **kwargs: fake_proc)
    monkeypatch.setattr(mgr, "_probe_health", lambda: _healthy_probe())

    info = await mgr.ensure_running(tmp_path)
    assert info.state == "ready"
    if mgr._stderr_task is not None:
        await mgr._stderr_task
    await mgr.stop()
    assert not bad_log_dir.exists()

    writer = get_daemon_log_writer(cfg)
    assert writer is not None
    assert writer.log_path == bad_log_dir / "daemon.log"
    writer.write_line("ignored", pid=9877, canonical_root=tmp_path)
    writer.close()

    assert not bad_log_dir.exists()
    assert capsys.readouterr().out == ""


@pytest.mark.asyncio
async def test_archive_discovery_turn_applies_retention_bounds(tmp_path: Path) -> None:
    sessions = tmp_path / ".agents" / "opencode" / "sessions"
    discovery = tmp_path / ".agents" / "discovery"
    old_discovery = discovery / "old_disc.md"
    old_session = sessions / "old_ses.md"
    now = time.time()
    _write_archive(old_discovery, "d" * 200, now - 1000)
    _write_archive(old_session, "s" * 200, now - 1000)
    long_output = "Y" * 200
    messages = [
        {"id": "m1", "type": "user", "payload": {"text": "hello discovery"}},
        {
            "id": "m2",
            "type": "assistant",
            "content": [
                {
                    "type": "tool",
                    "tool": "read",
                    "state": {"status": "completed", "output": long_output},
                }
            ],
        },
    ]
    rel = await archive_discovery_turn(
        repo_root=tmp_path,
        archive_dir=".agents",
        session_id="ses_disc",
        status="completed",
        objective="Discovery retention bounds",
        read_only_hints=["hint"],
        files_changed=[],
        scope_violations=[],
        token_usage=TokenUsage(input=1, output=2, cost_usd=0.0),
        tool_trace=["read"],
        summary="findings",
        messages=messages,
        max_total_bytes=1,
        max_age_days=0,
        max_tool_output_chars=50,
    )
    assert not old_discovery.exists()
    assert not old_session.exists()
    target = tmp_path / rel
    assert target.is_file()
    content = target.read_text(encoding="utf-8")
    assert "Discovery Audit" in content
    assert "Findings Summary" in content
    assert "[archived tool output truncated: kept 50 of 200 chars]" in content


def test_prune_archives_cleans_stale_session_locks_and_keeps_held(
    tmp_path: Path,
) -> None:
    now = 2_000_000_000.0
    lock_dir = tmp_path / ".agents" / ".locks"
    lock_dir.mkdir(parents=True)
    stale = lock_dir / "agy-opencode-archive-stale.lock"
    fresh = lock_dir / "agy-opencode-archive-fresh.lock"
    held_path = lock_dir / "agy-opencode-archive-held.lock"
    for path in (stale, fresh, held_path):
        path.write_bytes(b"")
    os.utime(stale, (now - 40 * 86400, now - 40 * 86400))
    os.utime(held_path, (now - 40 * 86400, now - 40 * 86400))
    os.utime(fresh, (now - 1 * 86400, now - 1 * 86400))

    held = CrossProcessFileLock(held_path, timeout_s=0)
    held.acquire_sync(timeout_s=0)
    try:
        deleted = prune_archives_sync(
            tmp_path, ".agents", max_total_bytes=0, max_age_days=30, now=now
        )
        assert deleted == []
        assert not stale.exists()
        assert fresh.exists()
        assert held_path.exists()
        # Non-git fallback prune lock must never be removed by orphan cleanup.
        assert (lock_dir / "prune.lock").exists()
    finally:
        held.release_sync()


def test_prune_archives_cleans_stale_git_dir_locks_keeps_held_and_prune_lock(
    tmp_path: Path,
) -> None:
    if shutil.which("git") is None:
        pytest.skip("git not available")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True)
    git_dir = tmp_path / ".git"
    now = 2_000_000_000.0
    old = now - 40 * 86400
    stale = git_dir / "agy-opencode-archive-ses_stale.lock"
    held_path = git_dir / "agy-opencode-archive-ses_held.lock"
    prune_lock = git_dir / "agy-opencode-archive-prune.lock"
    for path in (stale, held_path, prune_lock):
        path.write_bytes(b"")
        os.utime(path, (old, old))

    with CrossProcessFileLock(held_path, timeout_s=0):
        deleted = prune_archives_sync(
            tmp_path, ".agents", max_total_bytes=0, max_age_days=30, now=now
        )
        assert deleted == []
        assert not stale.exists()
        assert held_path.exists()
        assert prune_lock.exists()


_SRC_DIR = Path(__file__).resolve().parents[1] / "src"


@pytest.mark.parametrize(
    "statement",
    [
        "import agy_opencode_mcp.logging_setup",
        "import agy_opencode_mcp.daemon.manager",
        "import agy_opencode_mcp.logging_setup, agy_opencode_mcp.daemon.manager",
        "import agy_opencode_mcp.daemon.manager, agy_opencode_mcp.logging_setup",
    ],
)
def test_standalone_import_has_no_circular_dependency(statement: str) -> None:
    """Each module must import cleanly in a fresh interpreter, in any order."""
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{_SRC_DIR}{os.pathsep}{existing}" if existing else str(_SRC_DIR)
    )
    result = subprocess.run(
        [sys.executable, "-c", statement],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, (
        f"{statement!r} failed (rc={result.returncode}):\n{result.stderr}"
    )


def test_rotating_handler_rotates_on_boundary_record_and_enforces_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import logging

    from agy_opencode_mcp import logging_setup

    log_path = tmp_path / "server.log"
    cap_calls: list[int] = []
    handler = logging_setup.LockedRotatingFileHandler(
        log_path,
        max_bytes=100,
        backup_count=2,
        max_total_bytes=200,
        formatter=logging.Formatter("%(message)s"),
    )
    orig_enforce = handler._enforce_total_cap

    def spy_enforce() -> list[Path]:
        cap_calls.append(1)
        return orig_enforce()

    monkeypatch.setattr(handler, "_enforce_total_cap", spy_enforce)
    try:
        logger = logging.getLogger("test_boundary_rotation")
        logger.setLevel(logging.INFO)
        logger.handlers = [handler]
        logger.propagate = False

        # First record stays below max_bytes (60 bytes + newline = 61 < 100).
        logger.info("A" * 60)
        assert not (tmp_path / "server.log.1").exists()
        assert cap_calls == []

        # Second record pushes total to 122 >= 100; must rotate immediately on THIS write.
        logger.info("B" * 60)
        handler.flush()
        assert (tmp_path / "server.log.1").is_file()
        assert len(cap_calls) >= 1
        assert log_path.stat().st_size < 100
        assert "B" * 60 in log_path.read_text(encoding="utf-8")
        assert "A" * 60 in (tmp_path / "server.log.1").read_text(encoding="utf-8")
    finally:
        handler.close()


def test_sanitizing_formatter_fails_closed_when_sanitizer_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import logging

    from agy_opencode_mcp import logging_setup

    def boom(text: str, secrets: object = ()) -> str:
        raise RuntimeError("sanitizer broke")

    monkeypatch.setattr(logging_setup, "sanitize_text", boom)
    formatter = logging_setup.SanitizingFormatter("%(message)s")
    record = logging.LogRecord(
        name="agy_opencode_mcp",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="top-secret-token-value",
        args=(),
        exc_info=None,
    )
    rendered = formatter.format(record)
    assert rendered == "[log record redacted: sanitization failed]"
    assert "top-secret-token-value" not in rendered

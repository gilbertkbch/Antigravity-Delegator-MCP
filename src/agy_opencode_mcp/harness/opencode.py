"""OpenCode implementation of the `HarnessAdapter` seam.

Wraps `DaemonPool` and `OpenCodeClient` behind the harness-agnostic protocol.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import ServerConfig
from ..daemon.http_client import OpenCodeClient, OpenCodeHTTPError, extract_model_identity
from ..daemon.manager import (
    DaemonManager,
    DaemonPool,
    SingleDaemonPool,
    coerce_daemon_pool,
)


class OpenCodeHarnessAdapter:
    """`HarnessAdapter` implementation backed by OpenCode v2 `opencode serve`."""

    def __init__(
        self,
        daemon: DaemonPool | SingleDaemonPool | DaemonManager,
        client: OpenCodeClient,
        config: ServerConfig,
    ) -> None:
        self.daemon = daemon
        self._pool = coerce_daemon_pool(daemon)
        self.client = client
        self.config = config

    @property
    def name(self) -> str:
        return "opencode"

    async def ensure_ready(self, directory: Path | None = None) -> Any:
        target = directory or self.config.default_directory
        async with self._pool.acquire(target) as dm:
            return dm.info()

    async def list_models(
        self,
        *,
        provider: str | None = None,
        directory: Path | None = None,
    ) -> list[dict[str, Any]]:
        entries = await self.client.list_models(directory=directory)
        if not provider:
            return entries
        wanted = provider.strip().lower()
        return [
            entry
            for entry in entries
            if extract_model_identity(entry)[0].lower() == wanted
        ]

    def daemon_status(self, directory: Path | None = None) -> list[Any]:
        return list(self._pool.info_all())

    async def restart(self, directory: Path | None = None) -> Any:
        target = directory or self.config.default_directory
        return await self._pool.restart(target)

    async def abort_session(
        self,
        session_id: str,
        *,
        directory: Path | None = None,
    ) -> bool:
        try:
            await self.client.abort_session(session_id, directory=directory)
            return True
        except OpenCodeHTTPError:
            return False

    async def close(self) -> None:
        await self.client.close()

    async def stop_all(self) -> None:
        await self._pool.stop_all()


__all__ = [
    "OpenCodeHarnessAdapter",
]

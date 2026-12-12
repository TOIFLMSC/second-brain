"""Run a local parser with bounded output and wait for it on cancellation."""

import asyncio
import os
import subprocess
from contextlib import suppress


def local_environment(*extra: str) -> dict[str, str]:
    keys = {"SYSTEMROOT", "WINDIR", *extra}
    return {key: value for key, value in os.environ.items() if key.upper() in keys}


async def bounded_stdout(
    *command: str, data: bytes, env: dict[str, str], seconds: float, output_limit: int,
) -> bytes | None:
    process = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert process.stdin is not None and process.stdout is not None
    stdin, stdout = process.stdin, process.stdout

    async def feed() -> None:
        try:
            stdin.write(data)
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            stdin.close()

    feeding = asyncio.create_task(feed())
    try:
        async with asyncio.timeout(seconds):
            try:
                await stdout.readexactly(output_limit + 1)
            except asyncio.IncompleteReadError as exc:
                await feeding
                return exc.partial if await process.wait() == 0 else None
            return None
    except TimeoutError:
        return None
    finally:
        feeding.cancel()
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            # Drain the already bounded pipe buffers after stopping the writer.
            await stdout.read()
            await process.wait()
        with suppress(asyncio.CancelledError):
            await feeding

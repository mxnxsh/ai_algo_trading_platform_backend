"""Node execution wrapper: timeout, retry with backoff, fail-closed typed output, audit."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime

from app.agents.schemas import AgentOutput, AgentStatus

log = logging.getLogger(__name__)

RETRYABLE = (TimeoutError, ConnectionError, OSError)


class RetryableAgentError(RuntimeError):
    pass


async def run_agent(name: str, fn: Callable[[], AgentOutput], failure: Callable[[AgentStatus, str], AgentOutput], *,
                    timeout: float, retries: int, inline: bool = False, backoff: float = 0.2) -> AgentOutput:
    """Run `fn` and ALWAYS return a typed output. Exceptions and timeouts become FAILED/TIMEOUT outputs."""
    attempts = 0
    last_status, last_err = AgentStatus.FAILED, ""
    t0 = time.perf_counter()
    while attempts <= retries:
        attempts += 1
        try:
            if inline:
                out = fn()
            else:
                out = await asyncio.wait_for(asyncio.to_thread(fn), timeout=timeout)
            if not isinstance(out, AgentOutput):
                raise TypeError(f"{name} returned {type(out).__name__}, expected AgentOutput")
            out.attempts = attempts
            out.duration_ms = round((time.perf_counter() - t0) * 1000, 2)
            return out
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            last_status, last_err = AgentStatus.TIMEOUT, f"timed out after {timeout}s"
        except (RetryableAgentError, *RETRYABLE) as e:
            last_status, last_err = AgentStatus.FAILED, f"{type(e).__name__}: {e}"
        except Exception as e:  # non-retryable: programming/data errors
            last_status, last_err = AgentStatus.FAILED, f"{type(e).__name__}: {e}"
            log.exception("agent %s failed", name)
            break
        if attempts <= retries:
            await asyncio.sleep(backoff * (2 ** (attempts - 1)))
    out = failure(last_status, last_err[:500])
    out.attempts = attempts
    out.duration_ms = round((time.perf_counter() - t0) * 1000, 2)
    return out


def now_utc() -> datetime:
    return datetime.now(UTC)

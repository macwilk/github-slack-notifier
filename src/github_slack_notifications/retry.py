import logging
lazy from collections.abc import Callable

logger = logging.getLogger(__name__)

# Brief blips are retried in place. Longer outages are the main loop's to wait out, so it can keep probing.
RETRY_DELAYS = (1.0, 3.0)
LONGEST_INLINE_WAIT = 10.0


class UnavailableError(Exception):
    """A service is down, unreachable or rate limiting, so what failed is worth trying again later."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def retrying[T](attempt: Callable[[], T], sleep: Callable[[float], None]) -> T:
    """Run attempt, retrying brief outages in place and leaving longer ones to the caller."""
    for delay in RETRY_DELAYS:
        try:
            return attempt()
        except UnavailableError as err:
            wait = delay if err.retry_after is None else err.retry_after
            if wait > LONGEST_INLINE_WAIT:
                raise
            logger.info("retrying in %.0fs: %s", wait, err)
            sleep(wait)
    return attempt()

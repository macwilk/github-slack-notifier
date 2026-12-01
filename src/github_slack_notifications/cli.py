import argparse
import logging
import re
import signal
import sys
import threading
from datetime import timedelta
from pathlib import Path
lazy from types import FrameType

import httpx2
from pydantic import ValidationError

from github_slack_notifications.forwarder import RETRY_AFTER_FAILURE, Forwarder
from github_slack_notifications.github import GitHubError
from github_slack_notifications.settings import SettingsError, load_settings
from github_slack_notifications.slack import SlackError
from github_slack_notifications.state import StateError

logger = logging.getLogger(__name__)

# What a poll can fail with and be worth trying again: an API that's down or refusing, or a state file in the
# way. Anything else is a bug, and stops the process.
RECOVERABLE = (GitHubError, SlackError, StateError, httpx2.HTTPError, ValidationError, OSError)

_DURATION_PART = re.compile(r"(\d+)([hms])")
_UNITS = {"h": "hours", "m": "minutes", "s": "seconds"}


def duration(text: str) -> timedelta:
    """Parse a duration like 24h, 90m or 1h30m."""
    parts = _DURATION_PART.findall(text)
    if not parts or "".join(amount + unit for amount, unit in parts) != text:
        msg = f"{text!r} isn't a duration like 24h, 90m or 1h30m"
        raise argparse.ArgumentTypeError(msg)
    return sum((timedelta(**{_UNITS[unit]: int(amount)}) for amount, unit in parts), timedelta(0))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Forward your GitHub notifications to Slack.")
    parser.add_argument(
        "--config",
        type=Path,
        help="config file, read from ./config.yml or $XDG_CONFIG_HOME/github-slack-notifications/config.yml "
        "when there's one there",
    )
    parser.add_argument("--once", action="store_true", help="poll once and exit")
    parser.add_argument("--dry-run", action="store_true", help="print what would be posted, change nothing, and exit")
    parser.add_argument(
        "--lookback",
        type=duration,
        default=timedelta(0),
        help="start from notifications updated this long ago, like 24h, instead of where the last run stopped",
    )
    return parser.parse_args()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    args = parse_args()
    try:
        forwarder = Forwarder(load_settings(args.config), dry_run=args.dry_run, lookback=args.lookback)
        if not args.dry_run:
            forwarder.check_state_file()
            forwarder.slack.check_post_only()
    except (SettingsError, *RECOVERABLE) as err:
        sys.exit(str(err))

    if args.once or args.dry_run:
        try:
            forwarder.poll()
        except RECOVERABLE as err:
            sys.exit(str(err))
        return

    stopping = threading.Event()

    def stop(_signal: int, _frame: FrameType | None) -> None:
        stopping.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while not stopping.is_set():
        try:
            wait = forwarder.poll()
        except RECOVERABLE as err:
            logger.warning("%s", err)
            wait = RETRY_AFTER_FAILURE
        stopping.wait(wait.total_seconds())

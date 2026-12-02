import argparse
import logging
import re
import signal
import sys
import threading
from datetime import timedelta
from pathlib import Path
lazy from types import FrameType

from github_slack_notifications.engine import RECOVERABLE, Connections, Engine
from github_slack_notifications.settings import SettingsError, load_settings

logger = logging.getLogger(__name__)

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
    parser.add_argument("--once", action="store_true", help="sync once, post what's new and exit")
    parser.add_argument("--dry-run", action="store_true", help="print what would be posted, change nothing, and exit")
    parser.add_argument(
        "--lookback",
        type=duration,
        default=timedelta(0),
        help="with --dry-run, show what happened this long ago onwards, like 24h",
    )
    return parser.parse_args()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    args = parse_args()
    try:
        settings = load_settings(args.config)
        engine = Engine(settings, Connections.to(settings), dry_run=args.dry_run, lookback=args.lookback)
        if not args.dry_run:
            engine.save()
            engine.slack.check_post_only()
        logger.info(
            "forwarding GitHub activity for %s to Slack %s, state in %s, posting %s",
            engine.github.login,
            settings.slack.channel,
            settings.state_file,
            ", ".join(settings.notify) or "nothing",
        )
        if not settings.notify:
            logger.warning("nothing will be posted until NOTIFY lists the kinds you want, see the README")
    except (SettingsError, *RECOVERABLE) as err:
        sys.exit(str(err))

    if args.once or args.dry_run:
        try:
            engine.cycle()
        except RECOVERABLE as err:
            sys.exit(str(err))
        engine.deliver()
        return

    stopping = threading.Event()

    def stop(_signal: int, _frame: FrameType | None) -> None:
        stopping.set()
        engine.wake()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    engine.run(stopping)

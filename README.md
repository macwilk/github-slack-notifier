# github-slack-notifications

Your GitHub notifications as Slack messages: review requests, comments and replies, reviews, merges, CI results
and a heads-up when your pull request is ready to merge, sent to you as DMs from a Slack app that can only post.

```
*:white_check_mark: Approved by kim*
acme/app #7 Add the widget
```

## What gets posted

It polls GitHub's notifications API (once a minute, or as often as GitHub's `X-Poll-Interval` allows), works out
what happened on each pull request, issue, workflow run or release, and posts it. Your own activity is never posted,
and what's forwarded is marked read on GitHub.

| Kind | Posted as |
|---|---|
| `merged`, `closed`, `reopened`, `opened`, `updated` | :twisted_rightwards_arrows: Merged, :no_entry_sign: Closed, :recycle: Reopened by kim, :sparkles: Opened, :arrows_counterclockwise: Updated |
| `approved`, `changes_requested`, `review_comment`, `review_reply`, `review_dismissed` | :white_check_mark: Approved by kim, :warning: Changes requested by kim, :speech_balloon: Review comment from kim, :speech_balloon: Reply from kim in a review thread, :wastebasket: Review dismissed by kim |
| `comment` | :speech_balloon: Comment from kim |
| `review_requested`, `assigned`, `mentioned` | :eyes: Your review is requested, :point_right: Assigned to you, :mega: You were mentioned |
| `edited`, `renamed`, `ready_for_review`, `converted_to_draft`, `force_pushed`, `base_changed` | :pencil2: Description edited by kim, :pencil2: Renamed by kim, and so on |
| `ci_failed`, `ci_running`, `ci_passed` | :red_circle: CI failed: 2 of 15 checks (with the failed checks listed), :hourglass_flowing_sand: CI running: 8 of 15 checks done, :large_green_circle: CI passed: 15 checks. Only for your own pull requests |
| `ready_to_merge` | :tada: Ready to merge, once per head commit, when your pull request is approved and GitHub will merge it |
| `release`, `other` | :rocket: Released, :bell: and the notification's type |

If polling GitHub fails for 15 minutes, say after the token expires, it posts a warning, and again once it recovers.

## Setup

1. **GitHub token**: a classic personal access token with the `notifications` and `repo` scopes, or the one the
   GitHub CLI holds (`gh auth token`). The notifications API doesn't take fine-grained tokens.
2. **Slack app**: create one at https://api.slack.com/apps from [slack-app-manifest.yml](slack-app-manifest.yml),
   install it, and copy its bot token (`xoxb-...`). The app can only post: it receives no events, has no commands, and
   nobody can message it. It refuses to start with a token that can do more.
3. **Where to post**: your Slack member ID (`U...`) for DMs, or a channel ID with the app added to it.

## Running it

```yaml
services:
  github-slack-notifications:
    image: ghcr.io/macwilk/github-slack-notifier:latest
    restart: unless-stopped
    environment:
      GITHUB_TOKEN: ${GITHUB_TOKEN}
      SLACK_TOKEN: ${SLACK_TOKEN}
      SLACK_CHANNEL: U0123456789
    volumes:
      - data:/data

volumes:
  data:
```

Or `docker run -d --restart unless-stopped -e GITHUB_TOKEN -e SLACK_TOKEN -e SLACK_CHANNEL=U0123456789 -v
github-slack-notifications:/data ghcr.io/macwilk/github-slack-notifier:latest`.

`--dry-run --lookback 24h` prints what the last day would have posted, without posting or changing anything.

## Settings

[config.example.yml](config.example.yml) lists every setting with its default. Set them in the environment, with `__`
between nested keys and JSON for lists and maps, or in a `config.yml`: `/data/config.yml` in the container,
otherwise `./config.yml`, `$XDG_CONFIG_HOME/github-slack-notifications/config.yml` or `--config path`.

```sh
MUTE__KINDS='["ci_running", "edited"]'
MUTE__REPOS='["acme/noisy"]'
IGNORE_CHECKS='{"acme/app": ["Spell check"]}'
```

## Development

```sh
uv sync
uv run ruff format --check && uv run ruff check && uv run ty check && uv run pytest
GITHUB_TOKEN=$(gh auth token) SLACK_TOKEN=x SLACK_CHANNEL=x uv run github-slack-notifications --dry-run --lookback 24h
```

Releases: `uv version --bump minor`, commit, then push a `v<version>` tag. The release workflow checks the tag
matches, publishes the image for amd64 and arm64 to `ghcr.io/macwilk/github-slack-notifier`, and creates the
GitHub release.

## License

[AGPL-3.0](LICENSE)

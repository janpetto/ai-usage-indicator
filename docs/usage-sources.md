# Subscription usage sources

Verified on 2026-12-21 with Codex CLI 0.179.0 and Claude Code 2.1.351.

## Codex

The [App Server guide](https://learn.chatgpt.com/docs/app-server) distinguishes
quota windows (`account/rateLimits/read`) from token activity
(`account/usage/read`). The indicator starts a fresh app server for each poll,
waits for the `initialize` response and sends `initialized` before reading limits.
This also refreshes usage when other clients consume quota.

* [`rateLimitsByLimitId`](https://learn.chatgpt.com/docs/app-server#6-rate-limits-chatgpt)
  lists metered quotas. The indicator uses the older `rateLimits` snapshot
  when the map has no windows. Reading both as separate quotas would
  duplicate the default window.
* Each additional quota has its own alert keys. The default Codex quota
  keeps the original keys so upgrades preserve earlier alerts.
* The window slot alone does not determine the duration. For example, a
  primary window with `windowDurationMins` of 10,080 is a seven-day window.
* `rateLimitResetCredits.availableCount` gives the number of available resets.
  The menu only displays the count. It never uses a reset.

## Claude Code

The built-in [`/usage` command](https://code.claude.com/docs/en/commands)
can return a structured report on the
[assistant message](https://code.claude.com/docs/en/agent-sdk/typescript#sdkassistantmessage).
The [report format](https://code.claude.com/docs/en/agent-sdk/typescript#sdkusagereport)
is experimental. The indicator reads `usage_report.rate_limits`, including
model and surface labels and optional credit spend. If the report is missing
or has no windows, it retries with a `get_usage` control request.

Both paths returned session, weekly and scoped limits during live testing.
The `/usage` result reported zero turns and zero cost. See the
[diagnostic commands](../README.md#troubleshooting) to check a different CLI.

The [status line](https://code.claude.com/docs/en/statusline#rate-limit-usage)
can supply 5-hour and 7-day usage after the first API response in a qualifying
session. Either window can be absent. Its documented subscription fields omit
per-model rows and usage-credit spend.

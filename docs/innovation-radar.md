---
layout: default
title: Innovation Radar Setup
---

# Innovation Radar

`horizon-radar` builds a sectioned discovery report from Horizon's sources: 10 projects,
5 AI tools, 5 startup ideas, 5 GitHub projects, 3 emerging technologies and one top pick.
The standard `horizon` command is unchanged.

## GitHub setup

1. In **Settings → Secrets and variables → Actions**, add these repository secrets:

   | Secret | Value |
   | --- | --- |
   | `GOOGLE_API_KEY` | Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey) |
   | `RADAR_SMTP_USER` | Sender address, for example a Gmail address |
   | `RADAR_SMTP_PASSWORD` | SMTP password. Gmail needs an [app password](https://myaccount.google.com/apppasswords), not the account password |
   | `RADAR_EMAIL_TO` | Recipient address, or several separated by commas |

   `GITHUB_TOKEN` is provided by GitHub automatically.
2. Open the **Actions** tab. A fork has workflows turned off: enable them, then open
   **Innovation Radar** and enable it too if GitHub shows it as disabled.
3. Choose **Run workflow** with `test_email_only` ticked. When the message arrives, run it
   again with nothing ticked to create a full report.
4. In **Settings → Pages**, select **Deploy from a branch**, then `gh-pages` and `/ (root)`.
   The dashboard is at `https://<owner>.github.io/<repository>/radar/`.

Reports on a public repository or Pages site are public. They contain no addresses or keys.

## Schedule

The workflow runs at 03:00 UTC, which is 08:00 in Pakistan. GitHub does not guarantee
the start time and is often late at busy hours. A backup run at 09:30 Pakistan time does
nothing if the day's report was already sent.

## When a run fails

Open the run in the **Actions** tab. The summary shows the logs, and they are attached as
an artifact for 30 days. **Re-run failed jobs** is safe: a report that was already generated
is reused, and an email that was already sent is not sent again.

| Need | Action |
| --- | --- |
| Send again | Run workflow with `resend` |
| Replace today's report | Run workflow with `regenerate` (add `resend` to email the new one) |

An email can only be repeated if GitHub becomes unreachable between sending the message
and recording it.

## Memory

The `radar-data` branch stores past reports, covered projects and delivery dates. A project
is not reported twice unless it is a GitHub repository whose stars have at least tripled,
and grown by 1,000 or more, at least `repeat_after_days` after it was covered. Items that scored too low are skipped
for 14 days.

## Local use

```bash
uv sync
uv run horizon-radar check --online
uv run horizon-radar generate
uv run horizon-radar show
uv run horizon-radar test-email
```

Put the same variables in `.env`. Set `GITHUB_TOKEN` as well if GitHub rate limits you.

## Customization

- `data/config.radar.json`: sources, section sizes, `min_score`, AI model, SMTP server.
- `radar/profiles/innovation-radar/analysis.md`: what counts as interesting.
- `radar/profiles/innovation-radar/enrichment.md`: writing style.
- `src/radar/models.py`: weight of each scoring criterion.

Reddit is configured but disabled, because it blocks anonymous access.

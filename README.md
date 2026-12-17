# Repo Radar

A scheduled watcher for public GitHub repositories. It tracks the projects I care about, discovers new ones, and only pings me when something actually changed: a new release, a license change, a repo going quiet or getting archived.

Python standard library only. No AI calls, no paid infrastructure, runs on free GitHub Actions minutes. Reviewed from my phone through Airtable and Slack.

```mermaid
flowchart LR
    A[GitHub Actions<br/>daily schedule] --> B[radar.run]
    C[(Airtable<br/>review decisions)] -->|pull| B
    B -->|bounded API calls| D[GitHub REST API]
    B --> E[(Append-only history<br/>JSONL in repo)]
    B -->|push metadata| C
    B -->|only when needed| F[Slack alert]
```

## Why I built it

I follow a few dozen repos across security, Tezos, generative art, browser game engines and Web3 tooling. Watching them by hand meant missed releases and a noisy notification feed. I wanted something that runs on its own, costs nothing, and tells me only what I'd act on.

## What a run does

1. **Pulls my decisions** from Airtable. I move a repo from Review queue to Tracked, Priority or Dismissed on my phone, and the next run applies it.
2. **Checks every watched repo** plus its latest stable release, Priority repos first.
3. **Discovers new repos** through 10 bounded search queries. New finds go to a review queue, never straight into tracking. A deny list filters out wallet drainers, crackers and similar junk.
4. **Appends a snapshot** per repo to `radar/data/history/YYYY-MM.jsonl`. The workflow refuses to commit if any history line was removed.
5. **Syncs Airtable and posts to Slack** only when something needs attention.

## Design decisions

| Decision | Why |
|---|---|
| Standard library only | Nothing to install, nothing to patch, fast cold starts in Actions |
| Alerts vs rollups | Releases, license changes and archives alert right away. Stars and pushes roll up into a weekly summary instead of pinging one by one |
| Request budget | Hard cap of 150 GitHub requests a run (a typical run uses about 50 of the 1,000 an hour the built-in token allows) |
| Append-only history | Keeps a clean time series for later analysis. Enforced in CI, not just by convention |
| Never overwrite human input | The script never writes Status or Notes on existing Airtable rows. The only status it sets is Gone, after two missed checks |
| Safe by default | Schedule is off until `RADAR_ENABLED=true`. Anything not on `main` is forced to a dry run |
| Honest health reporting | Each run logs requests used, failures and timing. Partial failures still save state; total failures leave state untouched and send a health alert |

## Run it

```bash
# Dry run: reads GitHub only, writes nothing, posts nothing
python -m radar.run --dry-run

# Tests: offline, with fake GitHub and Airtable
python -m unittest discover -s radar/tests -t .
```

In GitHub: **Actions > Repo Radar > Run workflow**, then pick `dry-run` or `full`.

## Setup

Repository **secrets**:

- `RADAR_SLACK_WEBHOOK_URL`: a Slack incoming webhook
- `RADAR_AIRTABLE_TOKEN`: personal access token scoped to one base, `data.records:read` and `data.records:write` only

Repository **variables**:

- `RADAR_AIRTABLE_BASE`: the base ID
- `RADAR_AIRTABLE_TABLE`: table name (defaults to `Repo Radar`)
- `RADAR_ENABLED`: set to `true` to turn on the daily schedule

Both integrations are optional. Without them the radar still runs and writes its report to the Actions summary. Table columns are listed in [docs/airtable-schema.md](docs/airtable-schema.md). Edit `radar/config.json` to choose what to watch.

## Project layout

```
radar/
  core.py           GitHub client, state, scoring, append-only history, events
  run.py            Orchestration, request budget, health reporting, exit codes
  report.py         Phone-first Slack report: alerts, review queue, weekly rollup
  airtable_sync.py  Two-way sync that never overwrites human decisions
  slack.py          Minimal webhook sender with URL guard
  config.json       Watch list, discovery queries, limits, deny list
  tests/            19 offline tests
```

## How it was built

I designed the requirements and review flow. The first script was prototyped with an AI agent on Zo Computer, then hardened with Claude: request budgets, append-only checks, the Airtable sync rules and the test suite. I review and approve every change before it ships. It's part of a larger set of personal automations that share the same pattern (scheduled Actions, Airtable as the control panel, Slack for what matters).

Metadata only. Check licenses, security and releases yourself before using anything it finds.

## License

MIT

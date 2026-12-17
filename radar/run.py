"""Run Repository Radar once.

    python -m radar.run --dry-run        # read GitHub, write nothing, post nothing
    python -m radar.run                  # full run: state + history + Airtable + Slack (when needed)

Exit codes: 0 = ok or partial (some lookups failed; state still saved),
            2 = total failure (GitHub unreachable or state unreadable; state not changed).
"""
import argparse
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from radar import airtable_sync, core, report, slack

HERE = Path(__file__).resolve().parent
ET = ZoneInfo('America/New_York')


def run(argv=None, transport=None, airtable_transport=None, slack_post=None, clock=None):
    p = argparse.ArgumentParser(description='Repo Radar')
    p.add_argument('--config', default=str(HERE / 'config.json'))
    p.add_argument('--data', default=str(HERE / 'data'))
    p.add_argument('--out', default=str(HERE / 'output'), help='report files for the Actions artifact')
    p.add_argument('--dry-run', action='store_true', help='no state, history, Airtable or Slack writes')
    p.add_argument('--slack', choices=['auto', 'always', 'never'], default='auto')
    p.add_argument('--no-discovery', action='store_true')
    a = p.parse_args(argv)

    started = time.monotonic()
    t = clock() if clock else core.now_utc()
    today = t.astimezone(ET).date().isoformat()
    run_id = os.environ.get('GITHUB_RUN_ID') or t.strftime('local-%Y%m%dT%H%M%SZ')
    data = Path(a.data)
    state_path, history_dir = data / 'state.json', data / 'history'
    cfg = core.load_config(a.config)
    limits = cfg['limits']
    failures, events, decisions = [], [], []
    health = {'run_id': run_id, 'started_at': core.iso(t), 'date': today, 'dry_run': a.dry_run,
              'airtable': None, 'slack': None, 'failures': failures}

    try:
        state = core.load_state(state_path, cfg, today)
    except (OSError, ValueError) as e:
        health.update(status='failed', github_requests=0, duration_s=0)
        failures.append('state unreadable, nothing changed: %s' % e)
        print('Repo Radar FAILED: ' + failures[0])
        if not a.dry_run:
            core.append_jsonl(data / 'runs.jsonl', [dict(health, finished_at=core.iso(core.now_utc()))])
        return 2

    # 1. Your review decisions from Airtable come first, so a newly tracked repo is checked today.
    token = os.environ.get('RADAR_AIRTABLE_TOKEN', '').strip()
    configured = bool(token and airtable_sync.config()[0])
    at = airtable_sync.Airtable(token, transport=airtable_transport) if configured and not a.dry_run else None
    remote = {}
    if at:
        try:
            remote = at.pull()
            decisions = airtable_sync.apply_decisions(state, remote, today)
            health['airtable'] = 'ok'
        except RuntimeError as e:
            health['airtable'] = 'read failed'
            failures.append(str(e))
    else:
        health['airtable'] = 'skipped (dry run)' if a.dry_run else 'skipped (not configured)'

    # 2. GitHub: watched repos, their releases, then bounded discovery into the review queue.
    gh = core.GitHub(os.environ.get('GITHUB_TOKEN'), limits['max_github_requests'], transport=transport)
    observed = core.refresh_watched(gh, state, events, failures, t, limits)
    core.check_releases(gh, state, events, failures, t, observed)
    discovery = {'queries': 0, 'queued': 0}
    if not a.no_discovery:
        discovery = core.discover(gh, state, cfg, events, failures, t, limits)

    attempted = gh.total
    health.update(github_requests=attempted, github_ok=gh.ok, github_by_kind=dict(gh.used),
                  rate_limit_remaining=dict(gh.remaining), authenticated=bool(gh.token),
                  watched=sum(1 for r in state['repositories'].values() if r['status'] in core.WATCHED),
                  observed=len(observed), discovery=discovery)
    total_failure = attempted > 0 and gh.ok == 0
    health['status'] = 'failed' if total_failure else ('partial' if failures else 'ok')

    if total_failure:
        health['duration_s'] = round(time.monotonic() - started, 1)
        print('Repo Radar FAILED: GitHub gave no answers. State left unchanged. First error: ' + (failures[0] if failures else '?'))
        if not a.dry_run:
            core.append_jsonl(data / 'runs.jsonl', [dict(health, finished_at=core.iso(core.now_utc()))])
            _slack(a, slack_post, health, state, [], [], {}, False, health_only=True)
        return 2

    # 3. Rollups and append-only history.
    weekly = t.astimezone(ET).weekday() == cfg.get('weekly_summary_weekday', 0)
    snaps = [core.snapshot(state['repositories'][k], run_id, t) for k in observed if k in state['repositories']]
    queued = {e['repository'].lower() for e in events if e['type'] == 'review'}
    snaps += [core.snapshot(state['repositories'][k], run_id, t) for k in sorted(queued) if k in state['repositories']]
    if not a.dry_run:
        core.append_jsonl(history_dir / ('%s.jsonl' % t.strftime('%Y-%m')), snaps)
    movers = core.rollups(state, history_dir, t, limits)
    health['history_rows'] = len(snaps)

    # 4. Save state (authoritative current view) and the event log.
    state['updated_at'] = core.iso(t)
    if not a.dry_run:
        core.atomic_write(state_path, json.dumps(state, indent=1, sort_keys=True, ensure_ascii=False) + '\n')
        core.append_jsonl(data / 'events.jsonl', [dict(e, run_id=run_id) for e in events])

    # 5. Airtable push.
    if at and health['airtable'] == 'ok':
        try:
            creates, updates = airtable_sync.build_writes(state, remote)
            at.write(creates, updates)
            health['airtable'] = 'ok'
            health['airtable_rows'] = {'created': len(creates), 'updated': len(updates)}
        except RuntimeError as e:
            health['airtable'] = 'write failed'
            failures.append(str(e))
            health['status'] = 'partial'
    if at:
        health['airtable_requests'] = at.requests

    # 6. Report.
    health['duration_s'] = round(time.monotonic() - started, 1)
    sent = _slack(a, slack_post, health, state, events, movers, discovery, weekly, decisions=decisions)
    health['slack'] = sent
    title, lines, footer, alerts, review = report.build(state, events, movers, health, decisions, discovery, weekly,
                                                        airtable_sync.view_url(), _run_url())
    text = '*%s*\n%s\n%s' % (title, '\n'.join(lines), footer)
    print(text)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / 'report.txt').write_text(text + '\n', encoding='utf-8')
    (out / 'health.json').write_text(json.dumps(health, indent=1, sort_keys=True) + '\n', encoding='utf-8')
    (out / 'events.json').write_text(json.dumps(events, indent=1, sort_keys=True) + '\n', encoding='utf-8')
    if not a.dry_run:
        core.append_jsonl(data / 'runs.jsonl', [dict(health, finished_at=core.iso(core.now_utc()),
                                                    events={k: sum(1 for e in events if e['type'] == k)
                                                            for k in sorted({e['type'] for e in events})})])
    return 0


def _run_url():
    s, r, i = (os.environ.get(k) for k in ('GITHUB_SERVER_URL', 'GITHUB_REPOSITORY', 'GITHUB_RUN_ID'))
    return '%s/%s/actions/runs/%s' % (s, r, i) if s and r and i else None


def _slack(a, slack_post, health, state, events, movers, discovery, weekly, decisions=(), health_only=False):
    if a.dry_run or a.slack == 'never':
        return 'skipped'
    title, lines, footer, alerts, review = report.build(state, events, movers, health, list(decisions), discovery,
                                                        weekly and not health_only, airtable_sync.view_url(), _run_url())
    if a.slack == 'auto' and not report.should_post(alerts, review, health, weekly, decisions):
        return 'quiet (nothing new)'
    url = os.environ.get('RADAR_SLACK_WEBHOOK_URL', '').strip()
    if not url:
        return 'skipped (no webhook)'
    try:
        if slack_post is None:
            slack.post(slack.build_payload(title, lines, footer), url=url)
        else:
            slack_post(title, lines, footer)
        return 'sent'
    except SystemExit as e:  # slack.post reports problems with SystemExit
        health['failures'].append('Slack: %s' % e)
        if health['status'] == 'ok':
            health['status'] = 'partial'
        return 'failed'


if __name__ == '__main__':
    sys.exit(run())

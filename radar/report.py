"""Phone-first Slack report. Calculated from metadata only, no AI.

Posts only when something needs you (alerts, new review items, health problems) or on the
weekly summary day. Pushes are rolled up into counts, never posted one by one.
"""
import re

ICONS = {'license_change': ':warning:', 'archived': ':file_cabinet:', 'gone': ':x:', 'moved': ':twisted_rightwards_arrows:',
         'release': ':package:', 'went_quiet': ':zzz:'}
ORDER = {'license_change': 0, 'gone': 1, 'archived': 2, 'release': 3, 'moved': 4, 'went_quiet': 5}
DASHES = re.compile('[–—]')


def clean(s, n=120):
    return DASHES.sub('-', re.sub(r'[<>|\r\n]', ' ', str(s or '')))[:n].strip()


def link(url, name):
    return '<%s|%s>' % (clean(url, 300), clean(name, 80))


def health_line(h):
    state = 'OK' if h['status'] == 'ok' else ('Partial' if h['status'] == 'partial' else 'FAILED')
    left = h.get('rate_limit_remaining', {}).get('core')
    parts = ['%s' % state, '%d GitHub calls' % h['github_requests'], '%d failed' % len(h['failures']),
             '%ss' % h['duration_s']]
    if left is not None:
        parts.append('%s calls left this hour' % format(left, ','))
    if h.get('airtable') not in (None, 'ok'):
        parts.append('Airtable: ' + h['airtable'])
    return ' · '.join(parts)


def build(state, events, movers, health, decisions, discovery, weekly, airtable_url=None, run_url=None):
    repos = state['repositories']
    alerts = sorted([e for e in events if e['type'] in ORDER],
                    key=lambda e: (e['status'] != 'Priority', ORDER[e['type']], e['repository'].lower()))
    review = sorted([e for e in events if e['type'] == 'review'], key=lambda e: -e.get('score', 0))
    waiting = sum(1 for r in repos.values() if r['status'] == 'Review queue')
    lines = []
    if alerts:
        lines.append('*Needs you*')
        for e in alerts[:8]:
            star = ':star: ' if e['status'] == 'Priority' else ''
            lines.append('%s %s%s %s' % (ICONS[e['type']], star, link(e['url'], e['repository']), clean(e['detail'])))
        if len(alerts) > 8:
            lines.append('+%d more in Airtable' % (len(alerts) - 8))
    if review:
        lines.append('*Review queue* %d new, %d waiting' % (len(review), waiting))
        for e in review[:3]:
            r = repos.get(e['repository'].lower(), {})
            lines.append('• %s %s · %s stars%s' % (link(e['url'], e['repository']), clean(r.get('category')),
                                                  r.get('stars'), (' · ' + ', '.join(r.get('signals') or [])) if r.get('signals') else ''))
    elif discovery.get('queue_full'):
        lines.append('*Review queue* full (%d waiting). Clear some in Airtable to see new finds.' % waiting)
    if decisions:
        lines.append('*Your decisions applied* ' + clean('; '.join(decisions), 300))
    if weekly:
        if movers:
            lines.append('*Movers this week*')
            for r in movers[:3]:
                lines.append('• %s +%s stars · %s push days' % (link(r.get('url') or '', r['full_name']), r['stars_7d'], r.get('pushes_7d', 0)))
        lines.append('*Priority watch*')
        for r in sorted([r for r in repos.values() if r['status'] == 'Priority'], key=lambda r: r['full_name'].lower()):
            rel = r.get('latest_release') or {}
            lines.append('• %s %s · %s stars · %s push days this week' % (
                link(r.get('url') or 'https://github.com/' + r['full_name'], r['full_name'].split('/')[-1]),
                clean(rel.get('tag') or 'no release'), r.get('stars'), r.get('pushes_7d', 0)))
    if not lines:
        lines.append('Nothing needs you today.')
    lines.append('')
    lines.append(('Health: ' if health['status'] == 'ok' else ':rotating_light: Health: ') + health_line(health))
    if health['failures'] and health['status'] != 'ok':
        lines.append('First problem: ' + clean(health['failures'][0], 140))
    title = 'Repo Radar%s · %s' % (' weekly' if weekly else '', health['date'])
    links = []
    if airtable_url:
        links.append(link(airtable_url, 'Open in Airtable'))
    if run_url:
        links.append(link(run_url, 'Run log'))
    footer = ' · '.join(links + ['Metadata only, verify before using.'])
    return title, lines, footer, alerts, review


def should_post(alerts, review, health, weekly, decisions):
    return bool(alerts or review or weekly or decisions or health['status'] != 'ok')

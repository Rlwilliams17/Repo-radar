"""Minimal Slack incoming-webhook sender. Standard library only.

The webhook URL comes from RADAR_SLACK_WEBHOOK_URL (a GitHub Actions secret).
It is never printed or written to output. Problems are raised as SystemExit
so the caller can record them in run health without crashing the run.
"""
import json
import urllib.error
import urllib.request

WEBHOOK_PREFIX = 'https://hooks.slack.com/services/'


def build_payload(title, lines, footer=None):
    text = '*%s*\n' % title + '\n'.join(lines)
    blocks = [
        {'type': 'header', 'text': {'type': 'plain_text', 'text': title[:150]}},
        {'type': 'section', 'text': {'type': 'mrkdwn', 'text': '\n'.join(lines)[:2900] or ' '}},
    ]
    if footer:
        blocks.append({'type': 'context', 'elements': [{'type': 'mrkdwn', 'text': footer[:300]}]})
    return {'text': text[:3000], 'blocks': blocks}


def post(payload, url):
    url = (url or '').strip()
    if not url:
        raise SystemExit('Slack not sent: webhook is not configured.')
    if not url.startswith(WEBHOOK_PREFIX):
        raise SystemExit('Slack not sent: URL does not look like a Slack incoming webhook.')
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read().decode(errors='replace')
    except urllib.error.HTTPError as exc:
        raise SystemExit('Slack rejected the message: HTTP %s.' % exc.code) from None
    except urllib.error.URLError:
        raise SystemExit('Slack not reached: network error.') from None
    if body.strip() != 'ok':
        raise SystemExit('Slack returned an unexpected response.')
    return True

"""Two-way sync with the Repo Radar table in the Daily Signals Airtable base.

Pull: Status decisions made on your phone (Review queue -> Tracked / Priority / Dismissed).
Push: metadata for every repo the radar knows. On existing rows the script never writes
Status or Notes, so your decisions and notes are never overwritten.

Needs RADAR_AIRTABLE_TOKEN (a personal access token scoped to one base with
data.records:read and data.records:write only) and RADAR_AIRTABLE_BASE (the base ID).
RADAR_AIRTABLE_TABLE defaults to "Repo Radar". Fields are addressed by name, so any base
with the columns listed in docs/airtable-schema.md works. Upserts go in batches of 10.
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request

F = dict(repo='Repo', status='Status', category='Category', link='Link', description='Description',
         stars='Stars', stars_7d='Stars 7d', forks='Forks', license='License', release='Latest release',
         release_date='Release date', last_push='Last push', pushes_7d='Push days 7d', score='Score',
         signals='Signals', last_alert='Last alert', last_alert_date='Last alert date', found_by='Found by',
         first_seen='First seen', last_checked='Last checked', archived='Archived')
USER_DECISIONS = {'Priority', 'Tracked', 'Dismissed'}


def config():
    """(base_id, table_name) from the environment. Base is empty when Airtable is not set up."""
    return (os.environ.get('RADAR_AIRTABLE_BASE', '').strip(),
            os.environ.get('RADAR_AIRTABLE_TABLE', '').strip() or 'Repo Radar')


def view_url():
    base, _ = config()
    return 'https://airtable.com/%s' % base if base else None


class Airtable:
    def __init__(self, token, transport=None):
        self.token = token
        self.requests = 0
        self.transport = transport or self._urlopen

    def _urlopen(self, method, url, body):
        req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, method=method,
                                     headers={'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read().decode() or '{}')
        except urllib.error.HTTPError as e:
            return e.code, {'error': e.read().decode(errors='replace')[:200]}
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return 0, {'error': type(e).__name__}

    def call(self, method, params=None, body=None):
        base, table = config()
        url = 'https://api.airtable.com/v0/%s/%s' % (base, urllib.parse.quote(table, safe=''))
        if params:
            url += '?' + urllib.parse.urlencode(params, doseq=True)
        self.requests += 1
        status, data = self.transport(method, url, body)
        if status != 200:
            raise RuntimeError('Airtable HTTP %s: %s' % (status, str(data.get('error', ''))[:160]))
        return data

    def pull(self):
        """Return {repo_lower: (record_id, status)}."""
        out, offset = {}, None
        while True:
            params = {'pageSize': 100, 'fields[]': [F['repo'], F['status']]}
            if offset:
                params['offset'] = offset
            data = self.call('GET', params)
            for r in data.get('records', []):
                f = r.get('fields', {})
                name = (f.get(F['repo']) or '').strip()
                if name:
                    out[name.lower()] = (r['id'], f.get(F['status']))
            offset = data.get('offset')
            if not offset or self.requests > 30:
                return out

    def write(self, creates, updates):
        n = 0
        for i in range(0, len(creates), 10):
            self.call('POST', body={'typecast': True, 'records': [{'fields': f} for f in creates[i:i + 10]]})
            n += len(creates[i:i + 10])
        for i in range(0, len(updates), 10):
            self.call('PATCH', body={'typecast': True,
                                     'records': [{'id': rid, 'fields': f} for rid, f in updates[i:i + 10]]})
            n += len(updates[i:i + 10])
        return n


def apply_decisions(state, remote, today):
    """Apply Status changes made in Airtable. Returns a list of plain-language changes."""
    changes = []
    repos = state['repositories']
    for key, (_, status) in remote.items():
        rec = repos.get(key)
        if rec is None or status not in USER_DECISIONS or status == rec['status']:
            continue
        if status == 'Dismissed':
            state['dismissed'][key] = today
            repos.pop(key)
        else:
            rec['status'] = status
        changes.append('%s: %s' % (rec['full_name'], status))
    return changes


def row(rec, include_status):
    rel = rec.get('latest_release') or {}
    f = {F['repo']: rec['full_name'], F['category']: rec.get('category'),
         F['link']: rec.get('url') or 'https://github.com/' + rec['full_name'],
         F['description']: rec.get('description') or '', F['stars']: rec.get('stars'), F['stars_7d']: rec.get('stars_7d'),
         F['forks']: rec.get('forks'), F['license']: rec.get('license') or rec.get('license_raw') or 'none listed',
         F['release']: rel.get('tag') or '', F['release_date']: (rel.get('published_at') or '')[:10] or None,
         F['last_push']: (rec.get('pushed_at') or '')[:10] or None, F['pushes_7d']: rec.get('pushes_7d'),
         F['score']: rec.get('score'), F['signals']: ', '.join(rec.get('signals') or []),
         F['last_alert']: rec.get('last_alert') or '', F['last_alert_date']: rec.get('last_alert_date'),
         F['found_by']: rec.get('source'), F['first_seen']: rec.get('first_seen'),
         F['last_checked']: rec.get('last_checked_at'), F['archived']: bool(rec.get('archived'))}
    if include_status:
        f[F['status']] = rec['status']
    return f


def build_writes(state, remote):
    creates, updates = [], []
    for key, rec in sorted(state['repositories'].items()):
        if key in remote:
            rid, status = remote[key]
            f = row(rec, include_status=False)
            if rec['status'] == 'Gone' and status != 'Gone':
                f[F['status']] = 'Gone'  # the only status the script sets on an existing row
            updates.append((rid, f))
        else:
            creates.append(row(rec, include_status=True))
    return creates, updates

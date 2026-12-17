"""Repository Radar core: GitHub metadata, state, append-only history and events.

Python standard library only. Deterministic: no AI calls, no randomness.
"""
import datetime as dt
import json
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = 'https://api.github.com'
SCHEMA = 2
ALERTS = ('license_change', 'release', 'archived', 'gone', 'moved', 'went_quiet')
WATCHED = ('Priority', 'Tracked')
PERMISSIVE = {'MIT', 'Apache-2.0', 'BSD-3-Clause', 'BSD-2-Clause', 'ISC', '0BSD', 'Unlicense', 'MPL-2.0'}
EASY_LANGS = {'Python', 'JavaScript', 'TypeScript', 'Go', 'Rust', 'Kotlin', 'Shell'}
MOBILE = re.compile(r'\b(android|mobile|ios|iphone|ipad|pwa|grapheneos|touch)\b', re.I)


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def iso(t):
    return t.astimezone(dt.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def parse_ts(s):
    try:
        return dt.datetime.fromisoformat(str(s).replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return None


def days_since(s, t):
    p = parse_ts(s)
    return None if p is None else (t - p).total_seconds() / 86400


# ---------------------------------------------------------------- GitHub client

class GitHub:
    """Small REST client with a hard request budget and rate-limit tracking."""

    def __init__(self, token=None, max_requests=150, transport=None, timeout=15):
        self.token = token or None
        self.max_requests = max_requests
        self.used = {'core': 0, 'search': 0}
        self.remaining = {}
        self.ok = 0
        self.timeout = timeout
        self.transport = transport or self._urlopen

    @property
    def total(self):
        return sum(self.used.values())

    def _urlopen(self, url, headers):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, {k.lower(): v for k, v in r.headers.items()}, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, None
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
            return 0, {}, type(e).__name__

    def get(self, path, params=None, kind='core'):
        if self.total >= self.max_requests:
            return None, 'request budget reached'
        url = API + path + ('?' + urllib.parse.urlencode(params) if params else '')
        headers = {'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28',
                   'User-Agent': 'repo-radar/2.0'}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        self.used[kind] = self.used.get(kind, 0) + 1
        status, hdrs, body = self.transport(url, headers)
        hdrs = {str(k).lower(): v for k, v in (hdrs or {}).items()}
        if hdrs.get('x-ratelimit-remaining') is not None:
            try:
                self.remaining[hdrs.get('x-ratelimit-resource', kind)] = int(hdrs['x-ratelimit-remaining'])
            except ValueError:
                pass
        if status == 200:
            self.ok += 1
            return body, None
        if status == 404:
            self.ok += 1  # GitHub answered; the thing just isn't there
            return None, 'not_found'
        if status == 0:
            return None, 'network error (%s)' % body
        if status in (403, 429):
            return None, 'rate limited or forbidden (HTTP %d)' % status
        return None, 'HTTP %d' % status


# ---------------------------------------------------------------- state

def load_config(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def new_record(full_name, category, status, source, today):
    return {'full_name': full_name, 'category': category, 'status': status, 'source': source,
            'first_seen': today, 'baselined': False, 'release_baselined': False, 'missing_runs': 0}


def new_state(cfg, today):
    repos = {}
    for name, cat in cfg['priority'].items():
        repos[name.lower()] = new_record(name, cat, 'Priority', 'Seed list', today)
    for name, cat in cfg['tracked'].items():
        repos.setdefault(name.lower(), new_record(name, cat, 'Tracked', 'Seed list', today))
    return {'schema_version': SCHEMA, 'updated_at': None, 'repositories': repos, 'dismissed': {},
            'discovery_pages': {}}


def load_state(path, cfg, today):
    p = Path(path)
    if not p.exists():
        return new_state(cfg, today)
    state = json.loads(p.read_text(encoding='utf-8'))
    if state.get('schema_version') != SCHEMA or not isinstance(state.get('repositories'), dict):
        raise ValueError('unsupported state schema')
    state.setdefault('dismissed', {})
    state.setdefault('discovery_pages', {})
    # Config can promote new seeds without a state reset.
    for name, cat in cfg['priority'].items():
        rec = state['repositories'].get(name.lower())
        if rec is None:
            state['repositories'][name.lower()] = new_record(name, cat, 'Priority', 'Seed (config)', today)
        elif rec['status'] not in ('Priority', 'Gone'):
            rec['status'] = 'Priority'
    for name, cat in cfg['tracked'].items():
        if name.lower() not in state['repositories'] and name.lower() not in state['dismissed']:
            state['repositories'][name.lower()] = new_record(name, cat, 'Tracked', 'Seed (config)', today)
    return state


def atomic_write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.radar-', dir=str(path.parent), text=True)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def append_jsonl(path, rows):
    """Append-only writer. Never rewrites existing lines."""
    if not rows:
        return 0
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'a', encoding='utf-8') as f:
        for r in rows:
            f.write(json.dumps(r, sort_keys=True, ensure_ascii=False) + '\n')
        f.flush()
        os.fsync(f.fileno())
    return len(rows)


# ---------------------------------------------------------------- scoring

def score(rec, t, limits):
    text = ' '.join([rec.get('full_name') or '', rec.get('description') or '', ' '.join(rec.get('topics') or [])])
    sig = []
    if MOBILE.search(text):
        sig.append(('mobile', 4))
    if rec.get('license') in PERMISSIVE:
        sig.append(('permissive license', 2))
    age = days_since(rec.get('pushed_at'), t)
    if age is not None and 0 <= age <= limits['active_days']:
        sig.append(('active', 2))
    created = days_since(rec.get('created_at'), t)
    if created is not None and created <= 730 and 25 <= (rec.get('stars') or 0) <= 5000:
        sig.append(('emerging', 3))
    if rec.get('language') in EASY_LANGS:
        sig.append(('easy stack', 1))
    rel = (rec.get('latest_release') or {}).get('published_at')
    rage = days_since(rel, t)
    if rage is not None and rage <= 180:
        sig.append(('recent release', 1))
    return sum(p for _, p in sig), [s for s, _ in sig]


def deny_hit(item, cfg):
    text = ' '.join([item.get('full_name') or '', item.get('description') or '']).lower()
    for w in cfg.get('deny_words', []):
        if re.search(r'(?<![a-z0-9])' + re.escape(w.lower()) + r'(?![a-z0-9])', text):
            return w
    return None


# ---------------------------------------------------------------- observation

def meta(obj):
    lic = obj.get('license') or {}
    spdx = lic.get('spdx_id')
    return {'id': obj.get('id'), 'full_name': obj.get('full_name'), 'url': obj.get('html_url'),
            'description': (obj.get('description') or '')[:500], 'topics': obj.get('topics') or [],
            'language': obj.get('language'), 'stars': obj.get('stargazers_count', 0) or 0,
            'forks': obj.get('forks_count', 0) or 0, 'open_issues': obj.get('open_issues_count', 0) or 0,
            'license': None if spdx in (None, 'NOASSERTION') else spdx, 'license_raw': spdx,
            'created_at': obj.get('created_at'), 'pushed_at': obj.get('pushed_at'),
            'archived': bool(obj.get('archived')), 'default_branch': obj.get('default_branch')}


def alert(events, kind, rec, detail, t):
    e = {'type': kind, 'repository': rec['full_name'], 'status': rec['status'], 'category': rec.get('category'),
         'detail': detail, 'at': iso(t), 'url': rec.get('url') or 'https://github.com/' + rec['full_name']}
    events.append(e)
    if kind in ALERTS:
        rec['last_alert'] = detail
        rec['last_alert_date'] = t.date().isoformat()
    return e


def apply_observation(rec, obj, events, t, limits):
    new = meta(obj)
    if not new['id'] or not new['full_name']:
        raise ValueError('invalid repository response for ' + rec['full_name'])
    if rec.get('baselined'):
        if rec.get('license_raw', rec.get('license')) != new['license_raw']:
            alert(events, 'license_change', rec, 'License %s to %s' % (rec.get('license') or 'none', new['license'] or 'none'), t)
        if not rec.get('archived') and new['archived']:
            alert(events, 'archived', rec, 'Archived (read-only, no more updates)', t)
        if rec['full_name'].lower() != new['full_name'].lower():
            alert(events, 'moved', rec, 'Renamed or moved to %s' % new['full_name'], t)
        if rec.get('pushed_at') and new['pushed_at'] and new['pushed_at'] != rec['pushed_at']:
            day = new['pushed_at'][:10]
            days = set(rec.get('push_days') or [])
            days.add(day)
            rec['push_days'] = sorted(days)[-30:]
    rec.update(new)
    quiet = days_since(rec.get('pushed_at'), t)
    if quiet is not None and quiet >= limits['quiet_after_days']:
        if rec.get('baselined') and not rec.get('quiet_alerted') and rec['status'] == 'Priority':
            alert(events, 'went_quiet', rec, 'No pushes for %d days' % quiet, t)
        rec['quiet_alerted'] = True
    else:
        rec['quiet_alerted'] = False
    rec['baselined'] = True
    rec['missing_runs'] = 0
    rec['last_checked_at'] = iso(t)
    rec['score'], rec['signals'] = score(rec, t, limits)


def snapshot(rec, run_id, t):
    rel = rec.get('latest_release') or {}
    return {'run_id': run_id, 'observed_at': iso(t), 'repository': rec['full_name'], 'repo_id': rec.get('id'),
            'status': rec['status'], 'category': rec.get('category'), 'stars': rec.get('stars'),
            'forks': rec.get('forks'), 'open_issues': rec.get('open_issues'), 'license': rec.get('license'),
            'language': rec.get('language'), 'pushed_at': rec.get('pushed_at'), 'archived': rec.get('archived'),
            'release_tag': rel.get('tag'), 'release_published_at': rel.get('published_at'),
            'score': rec.get('score')}


# ---------------------------------------------------------------- run steps

def refresh_watched(gh, state, events, failures, t, limits):
    repos = state['repositories']
    watched = sorted([(k, r) for k, r in repos.items() if r['status'] in WATCHED],
                     key=lambda kr: (kr[1]['status'] != 'Priority', kr[1].get('last_checked_at') or '', kr[0]))
    observed = []
    for key, rec in watched[:limits['max_tracked']]:
        obj, err = gh.get('/repos/' + urllib.parse.quote(rec['full_name'], safe='/'))
        if err == 'not_found':
            rec['missing_runs'] = rec.get('missing_runs', 0) + 1
            if rec['missing_runs'] >= limits['missing_runs_before_gone']:
                rec['status'] = 'Gone'
                alert(events, 'gone', rec, 'Repository deleted or made private', t)
            else:
                failures.append('%s: not found (will mark Gone after %d misses)' % (rec['full_name'], limits['missing_runs_before_gone']))
            continue
        if err:
            failures.append('%s: %s' % (rec['full_name'], err))
            continue
        try:
            apply_observation(rec, obj, events, t, limits)
        except ValueError as e:
            failures.append(str(e))
            continue
        new_key = rec['full_name'].lower()
        if new_key != key and new_key not in repos:
            repos[new_key] = repos.pop(key)
        observed.append(new_key)
    return observed


def check_releases(gh, state, events, failures, t, keys):
    repos = state['repositories']
    for key in keys:
        rec = repos.get(key)
        if not rec or rec['status'] not in WATCHED:
            continue
        obj, err = gh.get('/repos/' + urllib.parse.quote(rec['full_name'], safe='/') + '/releases/latest')
        if err == 'not_found':
            obj, err = None, None
        if err:
            failures.append('%s release: %s' % (rec['full_name'], err))
            continue
        new = None
        if isinstance(obj, dict) and obj.get('id'):
            new = {'id': obj['id'], 'tag': obj.get('tag_name'), 'published_at': obj.get('published_at'),
                   'url': obj.get('html_url')}
        old = rec.get('latest_release') or {}
        if rec.get('release_baselined') and new and old.get('id') != new['id']:
            e = alert(events, 'release', rec, 'Released %s (%s)' % (new['tag'], (new['published_at'] or '')[:10]), t)
            e['url'] = new['url'] or e['url']
        rec['latest_release'] = new
        rec['release_baselined'] = True


def discover(gh, state, cfg, events, failures, t, limits):
    repos = state['repositories']
    known_ids = {r.get('id') for r in repos.values() if r.get('id')}
    open_queue = sum(1 for r in repos.values() if r['status'] == 'Review queue')
    room = min(limits['new_review_items_per_run'], max(0, limits['review_queue_cap'] - open_queue))
    stats = {'queries': 0, 'seen': 0, 'filtered': 0, 'known': 0, 'queued': 0, 'room': room,
             'queue_full': room == 0, 'filtered_examples': []}
    if room == 0:
        return stats
    since = (t - dt.timedelta(days=limits['discovery_window_days'])).date().isoformat()
    emerging = t.toordinal() % 2 == 1  # alternate established and emerging by day, deterministic
    created = (t - dt.timedelta(days=limits['emerging_created_days'])).date().isoformat()
    candidates = {}
    for d in cfg['discovery']:
        page = state['discovery_pages'].get(d['label'], 1)
        q = '%s stars:>=%d pushed:>=%s archived:false fork:false' % (d['q'], limits['min_stars'], since)
        if emerging:
            q += ' created:>=' + created
        obj, err = gh.get('/search/repositories', {'q': q, 'sort': 'stars', 'order': 'desc',
                                                   'per_page': limits['search_results_per_query'], 'page': page},
                          kind='search')
        stats['queries'] += 1
        if err or not isinstance(obj, dict) or 'items' not in obj:
            failures.append('search "%s": %s' % (d['label'], err or 'invalid response'))
            continue
        fresh = 0
        for item in obj['items']:
            stats['seen'] += 1
            name = item.get('full_name') or ''
            key = name.lower()
            if not name or not item.get('id'):
                continue
            if key in repos or key in state['dismissed'] or item['id'] in known_ids:
                stats['known'] += 1
                continue
            fresh += 1
            hit = deny_hit(item, cfg) or (None if (item.get('description') or '').strip() else 'no description')
            if hit:
                stats['filtered'] += 1
                if len(stats['filtered_examples']) < 3:
                    stats['filtered_examples'].append('%s (%s)' % (name, hit))
                continue
            rec = new_record(name, d['category'], 'Review queue', 'Search: ' + d['label'], t.date().isoformat())
            rec.update(meta(item))
            rec['score'], rec['signals'] = score(rec, t, limits)
            if key not in candidates or candidates[key]['score'] < rec['score']:
                candidates[key] = rec
        # Page deeper next time when this page held nothing new.
        state['discovery_pages'][d['label']] = page + 1 if fresh == 0 and page < 10 else (1 if fresh == 0 else page)
    ranked = sorted(candidates.values(), key=lambda r: (-r['score'], -(r.get('stars') or 0), r['full_name'].lower()))
    for rec in ranked[:room]:
        rec['baselined'] = True
        rec['last_checked_at'] = iso(t)
        repos[rec['full_name'].lower()] = rec
        known_ids.add(rec['id'])
        stats['queued'] += 1
        e = alert(events, 'review', rec, 'New find: %s, %s stars%s' % (
            rec['category'], rec['stars'], (', ' + ', '.join(rec['signals'])) if rec['signals'] else ''), t)
        e['score'] = rec['score']
    return stats


# ---------------------------------------------------------------- rollups from history

def history_rows(history_dir, t, days=10):
    rows = []
    months = {t.strftime('%Y-%m'), (t - dt.timedelta(days=days)).strftime('%Y-%m')}
    for m in sorted(months):
        p = Path(history_dir) / ('%s.jsonl' % m)
        if p.exists():
            for line in p.read_text(encoding='utf-8').splitlines():
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    return rows


def rollups(state, history_dir, t, limits):
    """Stars gained vs about a week ago, and push days in the last 7 days. No alerts here."""
    rows = history_rows(history_dir, t)
    cutoff = t - dt.timedelta(days=6)
    past = {}
    for r in rows:
        when = parse_ts(r.get('observed_at'))
        if when and when <= cutoff and r.get('stars') is not None:
            key = (r.get('repository') or '').lower()
            if key not in past or past[key][0] < when:
                past[key] = (when, r['stars'])
    movers = []
    week_ago = (t - dt.timedelta(days=7)).date().isoformat()
    for key, rec in state['repositories'].items():
        rec['pushes_7d'] = sum(1 for d in rec.get('push_days') or [] if d >= week_ago)
        if key in past and rec.get('stars') is not None:
            rec['stars_7d'] = rec['stars'] - past[key][1]
            base = max(past[key][1], 1)
            if rec['status'] in WATCHED and rec['stars_7d'] >= limits['star_jump_min'] and \
                    100.0 * rec['stars_7d'] / base >= limits['star_jump_pct']:
                movers.append(rec)
        else:
            rec['stars_7d'] = None
    return sorted(movers, key=lambda r: -r['stars_7d'])

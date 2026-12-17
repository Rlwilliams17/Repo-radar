"""Offline tests for Repository Radar. A fake GitHub, Airtable and Slack; no network.

Run from the repo root:  python -m unittest discover -s radar/tests -t .
"""
import copy
import datetime as dt
import io
import json
import os
import shutil
import tempfile
import unittest
import urllib.parse
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from radar import airtable_sync, core, report, run

CONFIG = Path(core.__file__).resolve().parent / 'config.json'
ZO_SEEDS = ['celzero/rethink-app', 'emanuele-f/PCAPdroid', 'cowrie/cowrie', 'M66B/NetGuard', 'nextdns/nextdns',
            'telekom-security/tpotce', 'zeek/zeek', 'VirusTotal/yara', 'VirusTotal/yara-x', 'greenbone/openvas-scanner',
            'baking-bad/tzkt', 'crytic/slither', 'baking-bad/pytezos', 'crytic/echidna', 'foundry-rs/foundry',
            'rotki/rotki', 'blockscout/blockscout', 'DefiLlama/DefiLlama-Adapters', 'wevm/viem', 'blockchain-etl/ethereum-etl']
T0 = dt.datetime(2026, 12, 15, 17, 0, tzinfo=dt.timezone.utc)  # a Tuesday


def gh_repo(name, rid, lic='MIT', pushed='2026-12-10T00:00:00Z', stars=500, created='2018-01-01T00:00:00Z',
            desc='security tool', archived=False, language='Python'):
    return {'id': rid, 'full_name': name, 'html_url': 'https://github.com/' + name, 'description': desc, 'topics': [],
            'language': language, 'stargazers_count': stars, 'forks_count': 3, 'open_issues_count': 1,
            'license': {'spdx_id': lic} if lic else None, 'created_at': created, 'pushed_at': pushed,
            'archived': archived, 'default_branch': 'main'}


class FakeGitHub:
    def __init__(self):
        cfg = core.load_config(CONFIG)
        self.repos, rid = {}, 1
        for name in list(cfg['priority']) + list(cfg['tracked']):
            self.repos[name.lower()] = gh_repo(name, rid)
            rid += 1
        self.releases = {'cowrie/cowrie': {'id': 900, 'tag_name': 'v2.6.0', 'published_at': '2026-10-01T00:00:00Z',
                                           'html_url': 'https://github.com/cowrie/cowrie/releases/v2.6.0'}}
        self.search = []
        self.fail = set()
        self.down = False
        self.calls = []

    def __call__(self, url, headers):
        self.calls.append((url, dict(headers)))
        if self.down:
            return 0, {}, 'URLError'
        hdr = {'X-RateLimit-Remaining': '4990', 'X-RateLimit-Resource': 'core'}
        path = urllib.parse.urlsplit(url).path
        if path == '/search/repositories':
            return 200, {'X-RateLimit-Remaining': '29', 'X-RateLimit-Resource': 'search'}, \
                {'items': copy.deepcopy(self.search), 'incomplete_results': False}
        name = path[len('/repos/'):]
        rel = name.endswith('/releases/latest')
        name = name.replace('/releases/latest', '').lower()
        if name in self.fail:
            return 403, hdr, None
        if rel:
            r = self.releases.get(name)
            return (200, hdr, copy.deepcopy(r)) if r else (404, hdr, None)
        r = self.repos.get(name)
        return (200, hdr, copy.deepcopy(r)) if r else (404, hdr, None)


class FakeAirtable:
    def __init__(self):
        self.rows = {}  # rid -> fields
        self.n = 0

    def __call__(self, method, url, body):
        if method == 'GET':
            return 200, {'records': [{'id': rid, 'fields': dict(f)} for rid, f in self.rows.items()]}
        if method == 'POST':
            for r in body['records']:
                self.n += 1
                self.rows['rec%014d' % self.n] = dict(r['fields'])
            return 200, {'records': body['records']}
        if method == 'PATCH':
            for r in body['records']:
                self.rows[r['id']].update(r['fields'])
            return 200, {'records': body['records']}
        return 400, {'error': 'bad method'}

    def by_repo(self, name):
        F = airtable_sync.F
        for rid, f in self.rows.items():
            if f.get(F['repo'], '').lower() == name.lower():
                return rid, f
        return None, None


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.gh, self.at, self.posts = FakeGitHub(), FakeAirtable(), []
        self.env = mock.patch.dict(os.environ, {'GITHUB_TOKEN': 'test-token', 'RADAR_AIRTABLE_TOKEN': 'at-token',
                                                'RADAR_AIRTABLE_BASE': 'appTESTBASE0000000',
                                                'RADAR_SLACK_WEBHOOK_URL': 'https://hooks.slack.com/services/x'})
        self.env.start()
        self.addCleanup(self.env.stop)

    def go(self, *args, when=T0, discovery=False):
        argv = ['--data', self.dir + '/data', '--out', self.dir + '/out'] + list(args)
        if not discovery:
            argv.append('--no-discovery')
        with redirect_stdout(io.StringIO()) as out:
            code = run.run(argv, transport=self.gh, airtable_transport=self.at,
                           slack_post=lambda t, l, f: self.posts.append((t, l, f)), clock=lambda: when)
        self.out = out.getvalue()
        return code

    def state(self):
        return json.loads(Path(self.dir, 'data', 'state.json').read_text())

    def events(self):
        p = Path(self.dir, 'data', 'events.jsonl')
        return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []

    def runs(self):
        return [json.loads(l) for l in Path(self.dir, 'data', 'runs.jsonl').read_text().splitlines()]

    def history_lines(self):
        return Path(self.dir, 'data', 'history', '2026-12.jsonl').read_text().splitlines()


class SeedsAndBaseline(Base):
    def test_config_keeps_zo_shortlist_and_priorities(self):
        cfg = core.load_config(CONFIG)
        self.assertEqual(sorted(n.lower() for n in list(cfg['priority']) + list(cfg['tracked'])),
                         sorted(n.lower() for n in ZO_SEEDS))
        self.assertEqual(set(cfg['priority']), {'celzero/rethink-app', 'cowrie/cowrie', 'baking-bad/tzkt'})
        cats = {d['category'] for d in cfg['discovery']}
        self.assertEqual(cats, {'Cybersecurity', 'Tezos', 'Generative art', 'Browser games', 'Web3 infrastructure'})

    def test_first_run_is_quiet_baseline(self):
        self.assertEqual(self.go(), 0)
        st = self.state()
        self.assertTrue(all(r['baselined'] for r in st['repositories'].values()))
        self.assertEqual([e for e in self.events() if e['type'] in core.ALERTS], [])
        self.assertEqual(len(self.history_lines()), 20)
        self.assertEqual(self.posts, [])  # Tuesday, nothing new: no Slack post

    def test_token_is_sent_and_usage_reported(self):
        self.go()
        self.assertTrue(all(h.get('Authorization') == 'Bearer test-token' for _, h in self.gh.calls))
        h = self.runs()[-1]
        self.assertEqual(h['github_requests'], 40)  # 20 repos + 20 release checks
        self.assertEqual(h['rate_limit_remaining']['core'], 4990)
        self.assertTrue(h['authenticated'])

    def test_priority_repos_checked_first(self):
        self.go()
        first3 = [urllib.parse.urlsplit(u).path for u, _ in self.gh.calls[:3]]
        self.assertEqual(sorted(first3), ['/repos/baking-bad/tzkt', '/repos/celzero/rethink-app', '/repos/cowrie/cowrie'])


class ChangeDetection(Base):
    def test_actionable_alerts_but_pushes_are_rolled_up(self):
        self.go()
        g = self.gh.repos
        g['cowrie/cowrie']['license'] = {'spdx_id': 'GPL-3.0'}
        g['celzero/rethink-app']['archived'] = True
        g['wevm/viem']['pushed_at'] = '2026-12-16T03:00:00Z'
        self.gh.releases['cowrie/cowrie'] = {'id': 901, 'tag_name': 'v2.7.0', 'published_at': '2026-12-15T00:00:00Z',
                                             'html_url': 'https://github.com/cowrie/cowrie/releases/v2.7.0'}
        self.go(when=T0 + dt.timedelta(days=1))
        types = sorted((e['type'], e['repository']) for e in self.events())
        self.assertIn(('license_change', 'cowrie/cowrie'), types)
        self.assertIn(('archived', 'celzero/rethink-app'), types)
        self.assertIn(('release', 'cowrie/cowrie'), types)
        self.assertNotIn('viem', ' '.join(r for _, r in types))  # push: no alert
        self.assertEqual(self.state()['repositories']['wevm/viem']['pushes_7d'], 1)
        self.assertEqual(len(self.posts), 1)
        text = '\n'.join(self.posts[0][1])
        self.assertLess(text.index('cowrie'), text.index('Health'))
        self.assertIn(':star:', text)  # priority repos are marked

    def test_gone_after_two_misses(self):
        self.go()
        self.gh.repos.pop('zeek/zeek')
        self.go(when=T0 + dt.timedelta(days=1))
        self.assertEqual(self.state()['repositories']['zeek/zeek']['status'], 'Tracked')
        self.go(when=T0 + dt.timedelta(days=2))
        self.assertEqual(self.state()['repositories']['zeek/zeek']['status'], 'Gone')
        self.assertIn('gone', [e['type'] for e in self.events()])

    def test_rename_moves_key_and_alerts(self):
        self.go()
        self.gh.repos['zeek/zeek']['full_name'] = 'zeek/zeek-ng'
        self.go(when=T0 + dt.timedelta(days=1))
        st = self.state()['repositories']
        self.assertIn('zeek/zeek-ng', st)
        self.assertNotIn('zeek/zeek', st)
        self.assertIn('moved', [e['type'] for e in self.events()])

    def test_stars_7d_from_history(self):
        self.go()
        self.gh.repos['cowrie/cowrie']['stargazers_count'] = 600
        self.go(when=T0 + dt.timedelta(days=7))
        self.assertEqual(self.state()['repositories']['cowrie/cowrie']['stars_7d'], 100)


class FailuresAndHealth(Base):
    def test_partial_failure_keeps_old_data_and_exits_zero(self):
        self.go()
        old = self.state()['repositories']['cowrie/cowrie']['pushed_at']
        self.gh.fail.add('cowrie/cowrie')
        self.gh.repos['cowrie/cowrie']['pushed_at'] = '2026-12-16T00:00:00Z'
        self.assertEqual(self.go(when=T0 + dt.timedelta(days=1)), 0)
        self.assertEqual(self.state()['repositories']['cowrie/cowrie']['pushed_at'], old)
        h = self.runs()[-1]
        self.assertEqual(h['status'], 'partial')
        self.assertTrue(any('cowrie' in f for f in h['failures']))
        self.assertEqual(len(self.posts), 1)  # health problem is reported
        self.assertIn('Partial', '\n'.join(self.posts[0][1]))

    def test_total_failure_exit_2_state_untouched(self):
        self.go()
        before = Path(self.dir, 'data', 'state.json').read_text()
        self.gh.down = True
        self.assertEqual(self.go(when=T0 + dt.timedelta(days=1)), 2)
        self.assertEqual(Path(self.dir, 'data', 'state.json').read_text(), before)
        self.assertEqual(self.runs()[-1]['status'], 'failed')
        self.assertIn('FAILED', '\n'.join(self.posts[-1][1]))

    def test_request_budget_is_hard_cap(self):
        cfg = json.loads(CONFIG.read_text())
        cfg['limits']['max_github_requests'] = 10
        p = Path(self.dir, 'cfg.json')
        p.write_text(json.dumps(cfg))
        self.go('--config', str(p))
        self.assertEqual(len(self.gh.calls), 10)

    def test_dry_run_writes_nothing(self):
        self.assertEqual(self.go('--dry-run'), 0)
        self.assertFalse(Path(self.dir, 'data').exists())
        self.assertEqual(self.at.rows, {})
        self.assertEqual(self.posts, [])


class HistoryAppendOnly(Base):
    def test_history_and_events_only_grow(self):
        self.go()
        first = self.history_lines()
        self.gh.releases['cowrie/cowrie']['id'] = 999
        self.go(when=T0 + dt.timedelta(days=1))
        second = self.history_lines()
        self.assertEqual(second[:len(first)], first)
        self.assertEqual(len(second), 40)
        row = json.loads(second[-1])
        for k in ('run_id', 'observed_at', 'repository', 'repo_id', 'stars', 'license', 'pushed_at', 'release_tag'):
            self.assertIn(k, row)


class DiscoveryQueue(Base):
    def test_new_finds_go_to_review_queue_not_tracking(self):
        self.gh.search = [gh_repo('art/p5-thing', 5001, stars=300, created='2026-03-01T00:00:00Z', desc='generative art library'),
                          gh_repo('cowrie/cowrie', 3)]
        self.go(discovery=True)
        st = self.state()['repositories']
        self.assertEqual(st['art/p5-thing']['status'], 'Review queue')
        calls = [urllib.parse.urlsplit(u).path for u, _ in self.gh.calls]
        self.go(when=T0 + dt.timedelta(days=1), discovery=True)
        calls2 = [urllib.parse.urlsplit(u).path for u, _ in self.gh.calls[len(calls):]]
        self.assertNotIn('/repos/art/p5-thing', calls2)  # not refreshed while waiting for review
        self.assertEqual(sum(1 for e in self.events() if e['type'] == 'review'), 1)  # not re-queued

    def test_scam_and_blank_repos_filtered(self):
        self.gh.search = [gh_repo('x/seed', 6001, desc='12-word seed phrase generator with balance'),
                          gh_repo('x/blank', 6002, desc=''),
                          gh_repo('x/strategy', 6003, desc='strat game engine for browsers')]
        self.go(discovery=True)
        st = self.state()['repositories']
        self.assertNotIn('x/seed', st)
        self.assertNotIn('x/blank', st)
        self.assertIn('x/strategy', st)  # 'rat' is matched as a word only

    def test_queue_cap(self):
        self.gh.search = [gh_repo('q/r%d' % i, 7000 + i, desc='tezos tool') for i in range(40)]
        for d in range(5):
            self.go(when=T0 + dt.timedelta(days=d), discovery=True)
        queued = [r for r in self.state()['repositories'].values() if r['status'] == 'Review queue']
        self.assertEqual(len(queued), 25)

    def test_airtable_decisions_promote_and_dismiss(self):
        self.gh.search = [gh_repo('a/keep', 8001, desc='tezos indexer'), gh_repo('a/drop', 8002, desc='tezos wallet')]
        self.go(discovery=True)
        F = airtable_sync.F
        rid, f = self.at.by_repo('a/keep')
        self.assertEqual(f[F['status']], 'Review queue')
        self.at.rows[rid][F['status']] = 'Tracked'
        self.at.rows[rid][F['repo'] + '_notes'] = 'mine'
        drop_id, _ = self.at.by_repo('a/drop')
        self.at.rows[drop_id][F['status']] = 'Dismissed'
        self.gh.repos['a/keep'] = gh_repo('a/keep', 8001, desc='tezos indexer')
        self.go(when=T0 + dt.timedelta(days=1), discovery=True)
        st = self.state()
        self.assertEqual(st['repositories']['a/keep']['status'], 'Tracked')
        self.assertIn('a/drop', st['dismissed'])
        self.assertNotIn('a/drop', st['repositories'])
        self.assertEqual(self.at.rows[drop_id][F['status']], 'Dismissed')  # script never overwrote it
        self.assertEqual(self.at.rows[rid][F['repo'] + '_notes'], 'mine')
        calls = [urllib.parse.urlsplit(u).path for u, _ in self.gh.calls]
        self.assertIn('/repos/a/keep', calls)  # now refreshed daily
        self.assertEqual(sum(1 for e in self.events() if e['repository'] == 'a/drop'), 1)  # never re-queued


class Scoring(unittest.TestCase):
    def test_word_boundaries(self):
        lim = core.load_config(CONFIG)['limits']
        t = T0
        s, sig = core.score({'full_name': 'x/bios-tool', 'description': 'google client for biology'}, t, lim)
        self.assertNotIn('mobile', sig)
        s, sig = core.score({'full_name': 'x/y', 'description': 'Android firewall'}, t, lim)
        self.assertIn('mobile', sig)


class ReportFormat(Base):
    def test_weekly_summary_mobile_and_no_em_dashes(self):
        self.go()
        monday = dt.datetime(2026, 12, 21, 17, 0, tzinfo=dt.timezone.utc)
        self.gh.repos['cowrie/cowrie']['description'] = 'SSH honeypot — with dashes'
        self.go(when=monday)
        self.assertEqual(len(self.posts), 1)
        title, lines, footer = self.posts[0]
        text = title + '\n'.join(lines) + footer
        self.assertNotIn('—', text)
        self.assertNotIn('–', text)
        self.assertIn('Priority watch', text)
        self.assertIn('Open in Airtable', footer)
        self.assertLessEqual(len(lines), 20)
        self.assertTrue(all(len(l) < 400 for l in lines))


if __name__ == '__main__':
    unittest.main()

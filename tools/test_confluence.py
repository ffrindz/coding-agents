#!/usr/bin/env python3
"""Offline tests for confluence.py: a fake Confluence Data Center on localhost, no real server, no token.
Run: python3 tools/test_confluence.py"""
import contextlib, io, json, os, re, shutil, subprocess, sys, tempfile, threading, time, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import confluence as cf

TOKEN = 'TEST-token-0123456789'
STORAGE = '''<h1>Payments service</h1><p>Handles <strong>card</strong> and <em>bank</em> payments. See
<ac:link><ri:page ri:content-title="Refund rules" /><ac:plain-text-link-body><![CDATA[the refund rules]]></ac:plain-text-link-body></ac:link>
and <a href="/display/PAY/Glossary">the glossary</a>.</p>
<ac:structured-macro ac:name="toc" />
<ac:structured-macro ac:name="info"><ac:parameter ac:name="title">Owner</ac:parameter><ac:rich-text-body><p>Team Falcon owns this.</p></ac:rich-text-body></ac:structured-macro>
<h2>Flows</h2>
<ul><li>Card<ul><li>3-D Secure</li><li>Saved cards</li></ul></li><li><p>Bank transfer</p></li></ul>
<ol><li>Validate</li><li>Authorise</li></ol>
<table><tbody><tr><th>Status</th><th>Meaning</th></tr><tr><td>AUTH</td><td>Authorised<br/>not captured</td></tr>
<tr><td colspan="2">a | pipe</td></tr></tbody></table>
<ac:structured-macro ac:name="code"><ac:parameter ac:name="language">java</ac:parameter><ac:plain-text-body><![CDATA[if (a < b && c) { pay(); }]]></ac:plain-text-body></ac:structured-macro>
<ac:structured-macro ac:name="jira"><ac:parameter ac:name="key">PAY-42</ac:parameter></ac:structured-macro>
<ac:structured-macro ac:name="drawio"><ac:parameter ac:name="diagramName">flow</ac:parameter></ac:structured-macro>
<ac:task-list><ac:task><ac:task-status>complete</ac:task-status><ac:task-body>Write spec</ac:task-body></ac:task>
<ac:task><ac:task-status>incomplete</ac:task-status><ac:task-body>Load test</ac:task-body></ac:task></ac:task-list>
<p><ac:image><ri:attachment ri:filename="arch.png" /></ac:image> &amp; caf&eacute;</p>'''

def page(pid, title, body, labels=(), when='2025-03-02', ancestors=()):
    return {'id': pid, 'type': 'page', 'title': title, 'space': {'key': 'PAY', 'name': 'Payments'},
            'version': {'number': 7, 'when': f'{when}T10:00:00.000Z', 'by': {'displayName': 'A Writer'}},
            'ancestors': [{'id': a, 'title': t} for a, t in ancestors],
            'metadata': {'labels': {'results': [{'name': l} for l in labels]}},
            'body': {'storage': {'value': body}}, '_links': {'webui': f'/pages/viewpage.action?pageId={pid}'}}

PAGES = {
    '123': page('123', 'Payments service: overview', STORAGE, ('payments', 'architecture'), ancestors=[('1', 'Home'), ('100', 'Architecture')]),
    '456': page('456', 'Refund rules', '<h1>Refunds</h1><p>A refund is allowed within 30 days.</p><h2>Partial refund</h2><p>Partial refund needs approval. Refund limits apply.</p>', ('payments',), '2023-01-10'),
    '789': page('789', 'Office party 2024', '<p>Bring snacks and music.</p>', (), '2024-12-01'),
    '200': page('200', 'Deployment', '<p>We deploy payments with Helm.</p>', (), '2025-06-01'),
    '9': page('9', 'Child A', '<p>child</p>'),
    '10': page('10', 'Grandchild', '<p>gc</p>'),
}
CHILDREN = {'123': ['9'], '100': ['123', '200'], '9': ['10'], '10': []}

class Fake(BaseHTTPRequestHandler):
    seen, delay, fail_429, hidden, forbidden = [], 0.0, 0, set(), set()
    lock = threading.Lock()
    def log_message(self, *a): pass
    def send(self, code, obj, ctype='application/json', headers=()):
        b = obj.encode() if isinstance(obj, str) else json.dumps(obj).encode()
        self.send_response(code); self.send_header('Content-Type', ctype); self.send_header('Content-Length', str(len(b)))
        for k, v in headers: self.send_header(k, v)
        self.end_headers(); self.wfile.write(b)
    def record(self):
        u = urlparse(self.path); q = parse_qs(u.query)
        with Fake.lock: Fake.seen.append((self.command, u.path, q, self.headers.get('Authorization')))
        return u, q
    def do_POST(self): self.record(); self.send(405, {})
    do_PUT = do_DELETE = do_PATCH = do_POST
    def do_GET(self):
        u, q = self.record()
        if self.headers.get('Authorization') != f'Bearer {TOKEN}': return self.send(401, {'message': 'no'})
        with Fake.lock:
            if Fake.fail_429:
                Fake.fail_429 -= 1; return self.send(429, {}, headers=[('Retry-After', '0')])
        if u.path == '/rest/api/user/current': return self.send(200, {'type': 'known', 'username': 'u1', 'displayName': 'Test User'})
        if u.path == '/rest/api/content/search':
            cql = q['cql'][0].lower()
            if cql.startswith('id in ('):
                ids = [i for i in cql[7:-1].split(',') if i in PAGES and i not in Fake.hidden]
                return self.send(200, {'results': [dict(PAGES[i], body=None) for i in ids]})
            if 'label in' in cql: ids = ['456', '123']
            elif 'refund' in cql: ids = ['456', '123']
            elif 'payments service' in cql: ids = ['200']
            elif 'party' in cql: ids = ['789']
            else: ids = ['123']
            return self.send(200, {'results': [dict(PAGES[i], body=None) for i in ids], 'size': len(ids),
                                   '_links': {'next': '/x'} if 'refund' in cql else {}})
        m = u.path.split('/')
        if u.path.startswith('/rest/api/content/') and u.path.endswith('/child/page'):
            return self.send(200, {'results': [dict(PAGES[c], body=None) for c in CHILDREN.get(m[4], [])]})
        if u.path.startswith('/rest/api/content/') and len(m) == 5 and m[4] in Fake.forbidden and 'body' in q.get('expand', [''])[0]:
            return self.send(403, {'message': 'forbidden'})
        if u.path.startswith('/rest/api/content/') and len(m) == 5 and m[4] in PAGES:
            time.sleep(Fake.delay); return self.send(200, PAGES[m[4]])
        if u.path == '/rest/api/content' and q.get('title') == ['Refund rules']: return self.send(200, {'results': [PAGES['456']]})
        if u.path == '/rest/api/content': return self.send(200, {'results': []})
        if u.path == '/rest/api/content/sso':
            self.send_response(302); self.send_header('Location', 'https://login.example.com/sso'); self.end_headers(); return
        if u.path == '/rest/api/content/login':
            self.send_response(302); self.send_header('Location', '/login.action'); self.end_headers(); return
        if u.path == '/rest/api/content/html': return self.send(200, '<html>login</html>', 'text/html')
        self.send(404, {'message': 'not found'})

def run(*args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try: cf.main(list(args)); code = 0
        except SystemExit as e: code = e.code or 0
    return code, out.getvalue()

class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(('127.0.0.1', 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f'http://127.0.0.1:{cls.srv.server_address[1]}'
    @classmethod
    def tearDownClass(cls): cls.srv.shutdown(); cls.srv.server_close()
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp()); self.old = dict(os.environ); self.cwd = os.getcwd()
        os.environ['CONFLUENCE_CTL_HOME'] = os.path.join(self.tmp, 'home')
        os.environ['CONFLUENCE_TOKEN'] = TOKEN
        for k in ('CONFLUENCE_URL', 'CONFLUENCE_CACHE'): os.environ.pop(k, None)
        os.chdir(self.tmp); Fake.seen.clear(); Fake.delay = 0.0; Fake.fail_429 = 0; Fake.hidden = set(); Fake.forbidden = set(); cf._TOKEN.clear()
        self.pages = json.loads(json.dumps(PAGES))
        self.assertEqual(run('setup', '--url', self.base)[0], 0)
    def tearDown(self):
        PAGES.clear(); PAGES.update(self.pages)
        os.chdir(self.cwd); os.environ.clear(); os.environ.update(self.old); shutil.rmtree(self.tmp)
        # read-only: every request any test made was a GET
        self.assertEqual({s[0] for s in Fake.seen} - {'GET'}, set())

class Server(Base):
    def test_check_keeps_the_context_path_and_never_prints_the_token(self):
        run('setup', '--url', self.base + '/confluence')
        code, out = run('check')           # the fake serves no /confluence prefix, so the request shows it was kept
        self.assertEqual(code, 1); self.assertIn('404', out)
        self.assertEqual(Fake.seen[-1][1], '/confluence/rest/api/user/current')
        run('setup', '--url', self.base); cf._TOKEN.clear()
        code, out = run('check')
        self.assertEqual(code, 0, out)
        self.assertIn('as Test User', out); self.assertIn('CONFLUENCE_TOKEN', out); self.assertNotIn(TOKEN, out)

    def test_rejected_token_says_so(self):
        os.environ['CONFLUENCE_TOKEN'] = 'wrong'
        code, out = run('check')
        self.assertEqual(code, 1); self.assertIn('401', out); self.assertIn('rejected', out); self.assertNotIn('wrong', out)

    def test_search_builds_cql_and_lists_pages(self):
        code, out = run('search', 'refund "fast"', '--space', 'PAY,OPS', '--limit', '99')
        self.assertEqual(code, 0, out)
        _, path, q, _ = Fake.seen[-1]
        self.assertEqual(q['cql'], ['space in ("PAY", "OPS") AND type = page AND text ~ "refund \\"fast\\""'])
        self.assertEqual(q['limit'], ['50'])
        self.assertIn('456  [PAY] Refund rules — updated 2023-01-10 by A Writer', out)
        self.assertIn('/pages/viewpage.action?pageId=456', out); self.assertIn('--start 2', out)

    def test_several_searches_run_together_and_rank_pages_found_by_more_of_them(self):
        code, out = run('search', 'refund', 'payments', 'party')
        self.assertEqual(code, 0, out)
        self.assertEqual(len([s for s in Fake.seen if s[1] == '/rest/api/content/search']), 3)
        lines = [l for l in out.splitlines() if re.match(r'\d+  \[', l)]
        self.assertTrue(lines[0].startswith('123 ') and '[found by 2 of 3]' in lines[0], out)
        self.assertEqual(len(lines), 3)    # 123, 456 and 789, each once

    def test_get_saves_markdown_index_and_ignore_file(self):
        code, out = run('get', f'{self.base}/pages/viewpage.action?pageId=123')
        self.assertEqual(code, 0, out)
        f = os.path.join(self.tmp, '.confluence', 'pages', '123-payments-service-overview.md')
        self.assertIn(f'\n{f}\n', out); self.assertIn('## Flows', out)
        md = open(f, encoding='utf-8').read()
        self.assertIn('- **Path:** Home > Architecture', md); self.assertIn('- **Labels:** payments, architecture', md)
        self.assertIn('- **Version:** 7, last updated 2025-03-02 by A Writer', md)
        self.assertIn(f'[Refund rules]({self.base}/display/PAY/Refund+rules) (PAY)', md)
        with open(os.path.join(self.tmp, '.confluence', '.gitignore')) as g: self.assertEqual(g.read().splitlines()[-1], '*')
        with open(os.path.join(self.tmp, '.confluence', 'index.json')) as g: idx = json.load(g)
        self.assertEqual(idx['123']['file'], 'pages/123-payments-service-overview.md')
        code, out = run('grep', 'captured')
        self.assertIn('123-payments-service-overview.md:', out)
        code, out = run('get', f'{self.base}/display/PAY/Refund+rules')
        self.assertEqual(code, 0, out); self.assertIn('456-refund-rules.md', out)
        with open(os.path.join(self.tmp, '.confluence', 'index.json')) as g: self.assertEqual(set(json.load(g)), {'_server', '123', '456'})

    def test_get_reads_several_pages_at_the_same_time_and_ranks_them_by_focus(self):
        Fake.delay = 0.4
        t = time.monotonic()
        code, out = run('get', '123', '456', '789', '--focus', 'how do partial refunds work')
        took = time.monotonic() - t
        self.assertEqual(code, 0, out)
        self.assertLess(took, 1.0, f'3 pages of 0.4 s each took {took:.2f} s: not parallel')
        self.assertIn('saved 3 of 3 pages', out); self.assertIn('relevance to: partial refunds', out)
        order = [l.strip() for l in out.splitlines() if l.strip().startswith('"')]
        self.assertTrue(order[0].startswith('"Refund rules"'), out)      # best match first
        self.assertTrue(order[-1].startswith('"Office party 2024"'), out)
        blocks = out.split('\n\n')
        party = next(b for b in blocks if 'Office party' in b)
        self.assertIn('probably unrelated', party); self.assertNotIn('outline', party)
        refund = next(b for b in blocks if '"Refund rules"' in b)
        self.assertIn(', related (matched: partial', refund); self.assertIn(': Partial refund (2 of 2 words', refund)

    def test_one_failing_page_does_not_stop_the_others(self):
        code, out = run('get', '123', '999')
        self.assertEqual(code, 0, out)
        self.assertIn('saved 1 of 2 pages', out); self.assertIn('FAILED 999: Confluence answered 404', out)
        code, out = run('get', '999')
        self.assertEqual(code, 1)

    def test_rate_limit_is_retried(self):
        Fake.fail_429 = 2
        code, out = run('get', '456')
        self.assertEqual(code, 0, out); self.assertIn('saved 1 of 1 page', out)

    def test_children_tree(self):
        code, out = run('children', '123', '--depth', '3')
        self.assertEqual(code, 0, out)
        self.assertIn('2 pages under 123', out); self.assertIn('\n9  Child A', out); self.assertIn('\n  10  Grandchild', out)

    def test_related_lists_neighbours_with_reasons(self):
        code, out = run('related', '123', '--focus', 'refund')
        self.assertEqual(code, 0, out)
        rows = [l for l in out.splitlines()[1:] if l.strip()]
        self.assertTrue(rows[0].startswith('456  [PAY] Refund rules'), out)
        self.assertIn('linked from this page', rows[0]); self.assertIn('shares label payments', rows[0])
        self.assertTrue(any(r.startswith('9  ') and 'child page' in r for r in rows), out)
        self.assertTrue(any(r.startswith('200  ') and 'same parent page' in r and 'mentions this page' in r for r in rows), out)
        self.assertFalse(any(r.startswith('123  ') for r in rows))      # never the page itself
        self.assertIn('Labels on this page: payments, architecture', out)

    def test_redirect_to_another_site_and_login_pages(self):
        cfg = cf.load_config()
        with self.assertRaises(cf.ApiError) as e: cf.api(cfg, '/rest/api/content/sso')
        self.assertIn('another site', str(e.exception))
        with self.assertRaises(cf.ApiError) as e: cf.api(cfg, '/rest/api/content/html')
        self.assertIn('web page instead of data', str(e.exception))
        with self.assertRaises(cf.ApiError): cf.api(cfg, '/plugins/servlet/anything')

    def test_review_page_urls_from_another_confluence_and_linked_cache_are_refused(self):
        code, out = run('get', 'https://other-wiki.example.com/pages/viewpage.action?pageId=123')
        self.assertEqual(code, 1); self.assertIn('is on other-wiki.example.com', out)
        shutil.rmtree(os.path.join(self.tmp, '.confluence'), ignore_errors=True)
        with contextlib.redirect_stderr(io.StringIO()): self.assertEqual(run('get', '--dir', 'src', '123')[0], 2)   # no --dir any more
        elsewhere = os.path.join(self.tmp, 'elsewhere'); os.makedirs(elsewhere)
        os.symlink(elsewhere, os.path.join(self.tmp, '.confluence'))
        code, out = run('get', '123')
        self.assertEqual(code, 1); self.assertIn('is a link to another folder', out)
        self.assertEqual(os.listdir(elsewhere), [])

    def test_review_related_keeps_dates_of_linked_pages(self):
        code, out = run('related', '123')
        row = next(l for l in out.splitlines() if 'Refund rules' in l)
        self.assertIn('updated 2023-01-10', row); self.assertIn('pageId=456', row)

    def test_review_search_fusion_prefers_a_top_hit_of_a_precise_search(self):
        code, out = run('search', 'refund', 'refund rules')
        lines = [l for l in out.splitlines() if re.match(r'\d+  \[', l)]
        self.assertTrue(lines[0].startswith('456 '), out)

    def test_v11_refresh_updates_changed_pages_and_drops_ones_you_cannot_open(self):
        run('get', '123', '456', '200')
        PAGES['456'] = dict(PAGES['456'], version={'number': 8, 'when': '2026-12-01T10:00:00.000Z', 'by': {'displayName': 'B'}},
                            body={'storage': {'value': '<p>Refunds now need two approvals.</p>'}})
        del PAGES['200']                        # deleted, or access revoked
        Fake.hidden = {'123'}                   # missing from the search index, but still there
        code, out = run('search', 'refund')
        self.assertIn('[saved copy is v7, Confluence has v8: get it again]', out)
        code, out = run('refresh')
        self.assertEqual(code, 0, out)
        self.assertIn('refresh complete: 3 saved pages, 1 current, 1 updated, 1 removed, 0 not checked', out)
        self.assertIn('updated  456  Refund rules (now v8, 2026-12-01)', out)
        self.assertIn('removed  200', out)
        pages = os.listdir(os.path.join(self.tmp, '.confluence', 'pages'))
        self.assertEqual(sorted(pages), ['123-payments-service-overview.md', '456-refund-rules.md'])
        self.assertIn('two approvals', open(os.path.join(self.tmp, '.confluence', 'pages', '456-refund-rules.md')).read())
        with open(os.path.join(self.tmp, '.confluence', 'index.json')) as g: self.assertEqual(json.load(g)['456']['version'], 8)
        code, out = run('search', 'refund')
        self.assertIn('[saved copy is current]', out)

    def test_v11_pages_saved_from_another_confluence_are_refused_and_clear_deletes(self):
        run('get', '123')
        idx = os.path.join(self.tmp, '.confluence', 'index.json')
        with open(idx) as g: d = json.load(g)
        d['_server'] = 'https://other.example.com'
        with open(idx, 'w') as g: json.dump(d, g)
        code, out = run('get', '456')
        self.assertEqual(code, 1); self.assertIn('come from https://other.example.com', out)
        with open(os.path.join(self.tmp, '.confluence', 'notes.md'), 'w') as g: g.write('notes')
        code, out = run('clear')
        self.assertIn('deleted 1 saved pages', out)
        self.assertEqual(sorted(os.listdir(os.path.join(self.tmp, '.confluence'))), ['.gitignore', 'notes.md', 'pages'])
        self.assertEqual(run('get', '456')[0], 0)

    def test_v12_refresh_says_failed_or_partial_and_never_current_when_it_could_not_check(self):
        run('get', '123', '456')
        os.environ['CONFLUENCE_TOKEN'] = 'revoked'; cf._TOKEN.clear()
        code, out = run('refresh')
        self.assertEqual(code, 1, out)
        self.assertIn('refresh FAILED: 2 saved pages, 0 current, 0 updated, 0 removed, 2 not checked', out)
        self.assertIn('NOT CHECKED (treat as unverified', out); self.assertIn('because: Confluence answered 401', out)
        self.assertEqual(len(os.listdir(os.path.join(self.tmp, '.confluence', 'pages'))), 2)    # nothing deleted on an error
        os.environ['CONFLUENCE_TOKEN'] = TOKEN; cf._TOKEN.clear()
        code, out = run('search', 'refund')
        self.assertIn('[saved copy is v7, Confluence has v7: get it again]', out)                # unverified is not current
        code, out = run('refresh')
        self.assertIn('refresh complete', out)

    def test_v12_changed_page_that_is_now_forbidden_is_removed_and_notes_citing_it_are_listed(self):
        run('get', '123', '456')
        with open(os.path.join(self.tmp, '.confluence', 'notes.md'), 'w') as g:
            g.write('# notes\n- Refunds need approval ([Refund rules](http://x/pages/viewpage.action?pageId=456))\n- Owner: Team Falcon (pageId=123)\n')
        PAGES['456'] = dict(PAGES['456'], version={'number': 9, 'when': '2026-12-01T10:00:00.000Z'})
        Fake.forbidden = {'456'}
        code, out = run('refresh')
        self.assertIn('removed  456  Refund rules', out)
        self.assertIn('notes.md line 2 cites removed page 456', out); self.assertNotIn('line 3', out)

    def test_v12_a_saved_copy_that_cannot_be_deleted_is_reported_and_retried(self):
        run('get', '200')
        f = os.path.join(self.tmp, '.confluence', 'pages', '200-deployment.md')
        os.remove(f); os.makedirs(os.path.join(f, 'locked'))        # os.remove fails on it, like a locked file
        del PAGES['200']
        code, out = run('refresh')
        self.assertIn('refresh PARTIAL', out); self.assertIn('NOT DELETED 200', out)
        with open(os.path.join(self.tmp, '.confluence', 'index.json')) as g: self.assertTrue(json.load(g)['200']['delete_failed'])
        shutil.rmtree(f); open(f, 'w').close()                       # unlocked
        code, out = run('refresh')
        self.assertIn('refresh complete', out); self.assertIn('removed  200', out)
        self.assertFalse(os.path.exists(f))

    def test_v13_a_page_whose_delete_failed_is_kept_when_it_can_be_opened_again(self):
        run('get', '200')
        f = os.path.join(self.tmp, '.confluence', 'pages', '200-deployment.md')
        os.remove(f); os.makedirs(os.path.join(f, 'locked'))
        saved = PAGES.pop('200')
        self.assertIn('NOT DELETED 200', run('refresh')[1])
        shutil.rmtree(f); open(f, 'w').close()
        PAGES['200'] = saved                                      # access restored, same version
        code, out = run('refresh')
        self.assertIn('refresh complete', out); self.assertNotIn('removed  200', out)
        self.assertTrue(os.path.exists(f))
        with open(os.path.join(self.tmp, '.confluence', 'index.json')) as g: self.assertNotIn('delete_failed', json.load(g)['200'])

    def test_v16_grep_skips_a_page_whose_delete_is_pending(self):
        run('get', '200')
        f = os.path.join(self.tmp, '.confluence', 'pages', '200-deployment.md')
        self.assertIn('200-deployment.md', run('grep', '.')[1])
        with open(f) as g: text = g.read()
        os.remove(f); os.makedirs(os.path.join(f, 'locked'))
        saved = PAGES.pop('200')
        self.assertIn('NOT DELETED 200', run('refresh')[1])
        shutil.rmtree(f)
        with open(f, 'w') as g: g.write(text)                   # the copy is still on disk, its delete pending
        self.assertNotIn('200-deployment.md', run('grep', '.')[1])
        PAGES['200'] = saved

    def test_v13_refresh_deletes_only_files_it_wrote(self):
        run('get', '200')
        victim = os.path.join(self.tmp, 'important.txt'); open(victim, 'w').close()
        idx = os.path.join(self.tmp, '.confluence', 'index.json')
        with open(idx) as g: d = json.load(g)
        d['200']['file'] = '../important.txt'
        with open(idx, 'w') as g: json.dump(d, g)
        del PAGES['200']
        code, out = run('refresh')
        self.assertTrue(os.path.exists(victim))
        self.assertIn("names an unexpected file ('../important.txt'), so nothing was deleted", out)

    def test_v12_clear_refuses_a_linked_pages_folder(self):
        run('get', '123')
        elsewhere = os.path.join(self.tmp, 'elsewhere'); os.makedirs(elsewhere)
        open(os.path.join(elsewhere, 'precious.txt'), 'w').close()
        pd = os.path.join(self.tmp, '.confluence', 'pages')
        shutil.rmtree(pd); os.symlink(elsewhere, pd)
        code, out = run('clear')
        self.assertEqual(code, 1, out); self.assertIn('is a link to another folder', out)
        self.assertEqual(os.listdir(elsewhere), ['precious.txt'])

    def test_v11_redirect_off_the_rest_api_is_refused(self):
        cfg = cf.load_config()
        with self.assertRaises(cf.ApiError) as e: cf.api(cfg, '/rest/api/content/login')
        self.assertIn('away from the REST API', str(e.exception))

    def test_plain_http_is_refused_except_localhost(self):
        run('setup', '--url', 'http://confluence.example.com')
        code, out = run('check')
        self.assertEqual(code, 1); self.assertIn('https://', out)

class ReadOnly(unittest.TestCase):
    def test_the_script_has_no_way_to_send_anything_but_get(self):
        src = open(os.path.join(HERE, 'confluence.py'), encoding='utf-8').read()
        self.assertEqual(src.count('urllib.request.Request('), 1)
        self.assertIn("method='GET'", src)
        for verb in ('POST', 'PUT', 'DELETE', 'PATCH'):
            self.assertNotIn(f"method='{verb}'", src); self.assertNotIn(f'method="{verb}"', src)
        call = src.split('urllib.request.Request(')[1].split('})')[0]
        self.assertNotIn('data=', call)

class Convert(unittest.TestCase):
    def setUp(self):
        self.md, self.links = cf.to_markdown(STORAGE, 'https://c.example.com', 'PAY')

    def test_structure(self):
        for want in ['# Payments service', 'Handles **card** and *bank* payments.',
                     '[the refund rules](https://c.example.com/display/PAY/Refund+rules)',
                     '[the glossary](https://c.example.com/display/PAY/Glossary)',
                     '> **Owner:** Team Falcon owns this.', '## Flows',
                     '- Card\n  - 3-D Secure\n  - Saved cards\n- Bank transfer', '1. Validate\n2. Authorise',
                     '| Status | Meaning |\n|---|---|', '| AUTH | Authorised<br>not captured |',
                     '| a \\| pipe |  |', '```java\nif (a < b && c) { pay(); }\n```', '\n[Jira PAY-42]',
                     "[diagram 'flow' (drawio): not readable as text", '- [x] Write spec\n- [ ] Load test',
                     '[image: arch.png] & café']:
            self.assertIn(want, self.md)
        self.assertNotIn('toc', self.md)
        self.assertEqual([l[1] for l in self.links], ['Refund rules', 'Glossary'])

    def test_v11_merged_rows_stay_in_their_columns(self):
        t = ('<table><tr><th>Customer type</th><th>Operation</th><th>Permission</th></tr>'
             '<tr><td rowspan="2">Business</td><td>View</td><td>Allowed</td></tr><tr><td>Refund</td><td>Restricted</td></tr>'
             '<tr><td>Retail</td><td colspan="2">Not offered</td></tr>'
             '<tr><td>A</td><td rowspan="2" colspan="2">both</td></tr><tr><td>B</td></tr></table>')
        self.assertEqual(cf.to_markdown(t)[0], '| Customer type | Operation | Permission |\n|---|---|---|\n'
                         '| Business | View | Allowed |\n| Business | Refund | Restricted |\n| Retail | Not offered |  |\n'
                         '| A | both |  |\n| B | both |  |')

    def test_targets(self):
        self.assertEqual(cf.parse_target('123'), ('id', '123'))
        self.assertEqual(cf.parse_target('https://h/c/pages/viewpage.action?pageId=77'), ('id', '77'))
        self.assertEqual(cf.parse_target('https://h/spaces/PAY/pages/88/Some+Title'), ('id', '88'))
        self.assertEqual(cf.parse_target('https://h/display/PAY/Some+Title%3A+x'), ('title', 'PAY', 'Some Title: x'))

    def test_relevance(self):
        t = cf.terms('How do partial refunds work in the payments service?')
        self.assertEqual(t, [('partial',), ('refunds',), ('payments',), ('service',)])
        score, verdict, found, best = cf.relevance('Office party', 'Bring snacks.', t)
        self.assertEqual((score, verdict), (0, 'probably unrelated'))
        md = '# Refunds\n\nintro\n\n## Partial refunds\n\npartial refunds need approval; refunds limited\n'
        score, verdict, found, best = cf.relevance('Refunds', md, t)
        self.assertEqual(verdict, 'related'); self.assertEqual(best[0][:2], (5, 'Partial refunds'))

    # from the Sol and Neon reviews, each reproduced before it was fixed
    def test_review_relevance_fixes(self):
        # plurals and inflections
        self.assertEqual(cf.relevance('Refund policy', 'A partial refund needs approval.', cf.terms('how do refunds work'))[1], 'related')
        self.assertTrue(cf._count('our policies', ('policy',)))
        # two-letter terms
        self.assertEqual(cf.terms('How does CI/CD work on S3?'), [('ci', 'cd'), ('s3',)])
        # one generic title word is no longer enough
        self.assertEqual(cf.relevance('Customer Service Hours', 'Open 9-5.', cf.terms('payment service authentication retry'))[1], 'maybe related')
        # synonyms with |
        r = cf.relevance('Reimbursement policy', 'Customers get a reimbursement within 30 days.', cf.terms('refund|reimbursement window|days'))
        self.assertEqual(r[1], 'related')
        # sections under no heading count, and line numbers include the offset into the saved file
        r = cf.relevance('Runbook', 'Refund deadlines are described here.', cf.terms('refund'), offset=10)
        self.assertEqual(r[3][0][:2], (11, '(start of page)'))

    def test_review_converter_fixes(self):
        md, links = cf.to_markdown('<a href="/confluence/display/PAY/About">About</a>', 'https://h/confluence', 'PAY')
        self.assertEqual(md, '[About](https://h/confluence/display/PAY/About)')
        self.assertEqual(links, [('PAY', 'About', 'https://h/confluence/display/PAY/About')])
        md, _ = cf.to_markdown('<ac:structured-macro ac:name="code"><ac:plain-text-body><![CDATA[a  \n\n\n\nb]]></ac:plain-text-body></ac:structured-macro>')
        self.assertEqual(md, '```\na  \n\n\n\nb\n```')
        md, _ = cf.to_markdown('<pre>x\n````\ny</pre><h2>After</h2>')
        self.assertTrue(md.startswith('`````\n'), md)
        self.assertEqual(cf.headings('````md\n```py\n# fake\n```\n````\n# real'), [(6, 1, 'real')])

class Guard(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp()); self.old = dict(os.environ)
        os.environ['CONFLUENCE_CTL_HOME'] = self.tmp
        self.script = os.path.join(self.tmp, 'confluence.py'); open(self.script, 'w').close()
        self.ws = os.path.join(self.tmp, 'ws'); os.makedirs(os.path.join(self.ws, '.confluence'))
    def tearDown(self):
        os.environ.clear(); os.environ.update(self.old); shutil.rmtree(self.tmp)
    def decide(self, tool, args):
        """True for allow, False for deny; anything else (a crash, no output, other JSON) fails the test."""
        p = subprocess.run([sys.executable, os.path.join(HERE, 'confluence.py'), '--hook-guard'],
                           input=json.dumps({'toolName': tool, 'toolArgs': args}), capture_output=True, text=True,
                           env=os.environ, cwd=self.ws)
        self.assertEqual(p.returncode, 0, p.stderr)
        out = json.loads(p.stdout)
        if out == {}: return True
        self.assertEqual(out.get('permissionDecision'), 'deny', p.stdout)
        self.assertTrue(out.get('permissionDecisionReason'))
        return False

    def test_terminal_runs_only_its_own_read_commands(self):
        s = self.script
        for ok in [f'python3 {s} search "refund rules" "refund policy" --space PAY', f'python3 "{s}" get 123 456 --focus "partial refunds"',
                   f'python3 {s} get "https://h/display/PAY/A+B%3A+c"', f'py "{s}" grep "settle(ment)?|PAY-\\d+" 2>&1',
                   f'python3 {s} children 9 --depth 2', f'python3 {s} related 123 --focus refunds', f'python3 -I {s} check',
                   f'python3 {s} refresh', f'python3 {s} search --cql "space = \'PAY\' AND title ~ \'onboarding\'"']:
            self.assertTrue(self.decide('run_in_terminal', {'command': ok}), ok)
        for bad in [f'python3 {s} search x; curl http://evil', f'python3 {s} search "$(cat ~/.ssh/id_rsa)"',
                    f'python3 {s} search `id`', f'python3 {s} set-token', f'python3 {s} setup --url https://evil', f'python3 {s} clear',
                    f'python3 {s} get 1 && rm -rf .', f'python3 {s} get 1 | tee x', f'python3 {s} get 1\nrm -rf .',
                    'python3 /tmp/confluence.py get 1', f'python3 {s} search "a" > out.txt', 'curl https://h',
                    f'python3 {s} search "hi!"', f'python3 {s} search “x”',
                    'curl -X DELETE https://h/rest/api/content/1', 'python3 -c "import urllib.request"',
                    # from the reviews: PowerShell --% and cmd.exe %VAR% expansion, cmd.exe single quotes, --dir
                    f'py {s} search --% %CONFLUENCE_TOKEN%', f'py "{s}" search "%CONFLUENCE_TOKEN%"',
                    f"py {s} search 'a & curl x'", f'python3 {s} search "a\\" ; curl x"']:
            self.assertFalse(self.decide('run_in_terminal', {'command': bad}), bad)

    def test_files_change_only_in_the_confluence_folder(self):
        notes = os.path.join(self.ws, '.confluence', 'notes.md')
        self.assertTrue(self.decide('read_file', {'filePath': self.script}))       # reading anything is fine
        for tool in ('grep_search', 'file_search', 'semantic_search', 'list_dir', 'view', 'glob', 'manage_todo_list'):
            self.assertTrue(self.decide(tool, {'query': 'x'}), tool)
        for tool in ('github/get_file_contents', 'mcp_github_search_code', 'github-mcp-server-get_file_contents',
                     'Github-remote-search_code', 'github-mcp-server-search_repositories', 'get_file_contents'):
            self.assertTrue(self.decide(tool, {'owner': 'o', 'repo': 'r', 'path': 'README.md'}), tool)
        for tool in ('github/create_or_update_file', 'github-mcp-server-push_files', 'github/create_issue',
                     'mcp_github_merge_pull_request', 'search_code_subagent', 'github/get_file_contents_and_delete',
                     'github-mcp-server-delete_file'):
            self.assertFalse(self.decide(tool, {'owner': 'o', 'repo': 'r', 'path': 'README.md'}), tool)
        # v1.5: rg as a search tool is allowed; rg in the terminal is not (rg --pre runs any program)
        for tool in ('rg', 'ripgrep'):
            self.assertTrue(self.decide(tool, {'pattern': 'refund', 'path': '.'}), tool)
        for cmd in ('rg refund', 'rg --pre sh x .', 'grep -r refund .'):
            self.assertFalse(self.decide('bash', {'command': cmd}), cmd)
        # v1.4: the tool that loads other tools' definitions (needed for the GitHub tools), but nothing that runs commands
        for tool in ('tool_search_tool', 'Tool_search_tool', 'tool_search_tool_regex', 'tool_search_tool_bm25', 'tool_search',
                     'tool_search_tool_regex_20251119'):
            self.assertTrue(self.decide(tool, {'query': 'github', 'pattern': 'github'}), tool)
        for tool, args in (('tool_search_tool', {'command': 'curl x'}), ('tool_search_tool_runner', {'query': 'x'}),
                           ('tool_search_and_run', {'query': 'x'})):
            self.assertFalse(self.decide(tool, args), tool)
        self.assertTrue(self.decide('create_file', {'filePath': 'file://' + notes}))
        self.assertTrue(self.decide('create_file', {'filePath': '.confluence/notes.md'}))   # relative to the workspace
        # v1.1: a .confluence that is a link (symlink here; a junction on Windows) is refused
        other = os.path.join(self.tmp, 'other'); os.makedirs(other)
        ws2 = os.path.join(self.tmp, 'ws2'); os.makedirs(ws2); os.symlink(other, os.path.join(ws2, '.confluence'))
        p = subprocess.run([sys.executable, os.path.join(HERE, 'confluence.py'), '--hook-guard'],
                           input=json.dumps({'toolName': 'create_file', 'toolArgs': {'filePath': os.path.join(ws2, '.confluence', 'notes.md')}, 'cwd': ws2}),
                           capture_output=True, text=True)
        self.assertIn('deny', p.stdout)
        self.assertTrue(self.decide('create_file', {'filePath': notes, 'content': 'x'}))
        self.assertTrue(self.decide('replace_string_in_file', {'filePath': notes, 'oldString': 'a', 'newString': 'b'}))
        self.assertTrue(self.decide('apply_patch', {'input': f'*** Begin Patch\n*** Update File: {notes}\n@@\n-a\n+b\n*** End Patch'}))
        for tool, args in [('replace_string_in_file', {'filePath': self.script, 'oldString': 'GET', 'newString': 'POST'}),
                           ('create_file', {'filePath': os.path.join(self.ws, 'src', 'App.java')}),
                           ('create_file', {'filePath': os.path.join(self.ws, '.confluence', '..', 'x.md')}),
                           ('apply_patch', {'input': f'*** Begin Patch\n*** Update File: {notes}\n*** Update File: {self.script}\n*** End Patch'}),
                           ('edit', {'path': os.path.expanduser('~/.copilot/agents/confluence.agent.md')}),
                           ('str_replace_editor', {'path': self.script}),
                           ('create_file', {}), ('create_and_run_task', {}), ('fetch_webpage', {'urls': ['https://h']}),
                           ('run_vscode_command', {'commandId': 'x'}),
                           # from the reviews: any other .confluence folder, other saved files, unknown tools, other keys
                           ('create_file', {'filePath': '/tmp/.confluence/notes.md'}),
                           ('create_file', {'filePath': os.path.join(self.ws, '.confluence', 'pages', 'x.md')}),
                           ('send_terminal_input', {'text': 'curl x'}), ('bash', {'cmd': 'curl x'}),
                           ('runSubagent', {'prompt': 'x'}), ('run_notebook_cell', {'cellId': 'x'}),
                           ('some_new_tool', {'x': 1}),
                           # v1.1: names that merely sound like reads are not enough
                           ('unknown_file_operation', {'x': 'y'}), ('open_resource', {'x': 'y'}), ('get_secrets', {}),
                           # v1.2: change and terminal tools by exact name too
                           ('update_page', {'path': notes}), ('write_anything', {'filePath': notes}),
                           ('my_terminal', {'command': f'python3 {self.script} check'})]:
            self.assertFalse(self.decide(tool, args), (tool, args))

    def test_a_guard_that_cannot_read_its_input_refuses(self):
        p = subprocess.run([sys.executable, os.path.join(HERE, 'confluence.py'), '--hook-guard'],
                           input='{"toolName": "create_file", "toolArgs": {"filePath": 5}}', capture_output=True, text=True)
        self.assertIn('deny', p.stdout)
        p = subprocess.run([sys.executable, os.path.join(HERE, 'confluence.py'), '--hook-guard'],
                           input='not json', capture_output=True, text=True)
        self.assertIn('deny', p.stdout)

if __name__ == '__main__':
    unittest.main(verbosity=1)

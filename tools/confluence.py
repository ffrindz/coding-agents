#!/usr/bin/env python3
"""confluence-ctl: a read-only Confluence Server / Data Center client for the confluence agent (macOS, Linux, Windows).

Python standard library only. It sends GET requests with your personal access token (it has no code that creates,
changes or deletes anything in Confluence) and saves pages as Markdown in .confluence/ in the current folder, so the
agent reads only the parts it needs. Several pages or searches are fetched at the same time (max_workers, default 4).

  setup --url https://confluence.example.com [--ca-bundle corp-ca.pem] [--max-workers 4]   once
  set-token                          once: keeps the token in the macOS Keychain or Windows Credential Manager
  check                              is the URL and token working?
  search "a" ["b" ...] [--space KEY] several searches at once, merged and ranked; or --cql '<CQL>'
  get <page> [<page> ...] [--focus "topic"]   saves pages; with --focus, scores each page and its best sections
  related <page> [--focus "topic"]   pages around a page: linked, children, siblings, shared labels, mentions
  children <page> [--depth 2]        the page tree below a page
  refresh                            updates saved pages that changed; deletes ones you can no longer open
  grep <regex>                       searches the saved pages
  clear [--notes]                    deletes the saved pages (for you; the agent cannot run it)
A page is a page id or a page URL. The token is read from CONFLUENCE_TOKEN when set, else from the keychain; it is
never printed or written to a file.
"""
import argparse, concurrent.futures, http.client, datetime, getpass, html, json, math, os, re, ssl, subprocess, sys, threading, time
import urllib.error, urllib.parse, urllib.request
from html.parser import HTMLParser

VERSION = '1.6'
SERVICE = 'confluence-ctl'

def ctl_home():
    return os.environ.get('CONFLUENCE_CTL_HOME') or os.path.join(os.path.expanduser('~'), '.confluence-ctl')

def read_json(p):
    with open(p, encoding='utf-8') as f: return json.load(f)

def die(msg):
    print(f'ERROR: {msg}'); sys.exit(1)

# ---------------- configuration and token ----------------

def load_config():
    p = os.path.join(ctl_home(), 'config.json')
    cfg = {}
    if os.path.exists(p):
        try: cfg = read_json(p)
        except ValueError: die(f'{p} is not valid JSON; run setup again')
    if os.environ.get('CONFLUENCE_URL'): cfg['url'] = os.environ['CONFLUENCE_URL']
    if not cfg.get('url'):
        die('no Confluence URL set. Run once: setup --url https://<your confluence host>[/<context path>]')
    cfg['url'] = cfg['url'].rstrip('/')
    u = urllib.parse.urlparse(cfg['url'])
    if u.scheme != 'https' and not (u.scheme == 'http' and (u.hostname in ('localhost', '127.0.0.1') or cfg.get('allow_http'))):
        die(f'the Confluence URL must start with https:// (it is {cfg["url"]}); the token would otherwise travel unencrypted')
    return cfg

def account(url):
    return urllib.parse.urlparse(url).netloc or url         # host and port: another port on the same host is another server

def _win_cred():
    import ctypes
    from ctypes import wintypes
    class FILETIME(ctypes.Structure):
        _fields_ = [('lo', wintypes.DWORD), ('hi', wintypes.DWORD)]
    class CREDENTIAL(ctypes.Structure):
        _fields_ = [('Flags', wintypes.DWORD), ('Type', wintypes.DWORD), ('TargetName', wintypes.LPWSTR),
                    ('Comment', wintypes.LPWSTR), ('LastWritten', FILETIME), ('CredentialBlobSize', wintypes.DWORD),
                    ('CredentialBlob', ctypes.POINTER(ctypes.c_ubyte)), ('Persist', wintypes.DWORD),
                    ('AttributeCount', wintypes.DWORD), ('Attributes', ctypes.c_void_p),
                    ('TargetAlias', wintypes.LPWSTR), ('UserName', wintypes.LPWSTR)]
    adv = ctypes.WinDLL('advapi32', use_last_error=True)
    adv.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(CREDENTIAL))]
    adv.CredReadW.restype = wintypes.BOOL
    adv.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIAL), wintypes.DWORD]
    adv.CredWriteW.restype = wintypes.BOOL
    adv.CredFree.argtypes = [ctypes.c_void_p]
    return ctypes, CREDENTIAL, adv

def keystore_read(url):
    acct = account(url)
    if sys.platform == 'darwin':
        r = subprocess.run(['security', 'find-generic-password', '-s', SERVICE, '-a', acct, '-w'],
                           capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None
    if os.name == 'nt':
        try:
            ctypes, CREDENTIAL, adv = _win_cred()
            p = ctypes.POINTER(CREDENTIAL)()
            if not adv.CredReadW(f'{SERVICE}:{acct}', 1, 0, ctypes.byref(p)): return None
            try:
                c = p.contents
                if not c.CredentialBlobSize or not c.CredentialBlob: return None
                return ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize).decode('utf-16-le') or None
            finally: adv.CredFree(ctypes.cast(p, ctypes.c_void_p))
        except (OSError, AttributeError, UnicodeDecodeError, ValueError):
            return None
    return None

def keystore_write(url, token):
    acct = account(url)
    if sys.platform == 'darwin':
        # the token goes through stdin in security's command mode, never on a command line other processes can see
        if not re.fullmatch(r'[A-Za-z0-9+/=_.~-]+', token): return False
        r = subprocess.run(['security', '-i'], input=f'add-generic-password -U -s {SERVICE} -a "{acct}" '
                           f'-l "Confluence token ({acct})" -w "{token}"\n', text=True, capture_output=True)
        if r.returncode == 0 and 'error' not in (r.stdout + r.stderr).lower(): return True
        return False
    if os.name == 'nt':
        ctypes, CREDENTIAL, adv = _win_cred()
        data = token.encode('utf-16-le')
        buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        c = CREDENTIAL()
        c.Type, c.TargetName, c.UserName, c.Persist = 1, f'{SERVICE}:{acct}', acct, 2   # generic, this computer only
        c.CredentialBlobSize, c.CredentialBlob = len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
        return bool(adv.CredWriteW(ctypes.byref(c), 0))
    return False

def keystore_name():
    return {'darwin': 'the macOS Keychain'}.get(sys.platform, 'Windows Credential Manager' if os.name == 'nt' else None)

def get_token(cfg):
    t = (os.environ.get('CONFLUENCE_TOKEN') or '').strip()
    if t: return t, 'the CONFLUENCE_TOKEN environment variable'
    t = keystore_read(cfg['url'])
    if t: return t, keystore_name()
    where = 'run set-token once' if keystore_name() else 'set the CONFLUENCE_TOKEN environment variable'
    die(f'no Confluence token found: {where}. Create the token in Confluence under your profile > Personal Access Tokens.')

# ---------------- HTTP: GET only ----------------
# Read-only by construction: this is the only function that talks to Confluence, and it can only send GET.

class ApiError(Exception):
    def __init__(self, msg, code=None):
        super().__init__(msg); self.code = code

class _SameHostRedirect(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only within the same host and scheme, so the token is never sent anywhere else."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        a, b = urllib.parse.urlparse(req.full_url), urllib.parse.urlparse(newurl)
        if (a.scheme, a.netloc) != (b.scheme, b.netloc):
            raise urllib.error.HTTPError(req.full_url, code, f'redirected to another site ({b.netloc}): probably a '
                                         'single sign-on page, so the token was not accepted', headers, fp)
        if '/rest/api/' not in b.path:
            raise urllib.error.HTTPError(req.full_url, code, f'redirected away from the REST API (to {b.path}): '
                                         'probably a login page, so the token was not accepted', headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)

_TOKEN, _TOKEN_LOCK = {}, threading.Lock()

def _token(cfg):
    with _TOKEN_LOCK:           # read the keychain once, not once per parallel request
        if cfg['url'] not in _TOKEN: _TOKEN[cfg['url']] = get_token(cfg)[0]
        return _TOKEN[cfg['url']]

def api(cfg, path, params=None):
    """GET <base url><path>?<params> and return the JSON. Raises ApiError with a plain message."""
    if not path.startswith('/rest/api/'): raise ApiError(f'refused: {path} is not a Confluence REST read')
    url = cfg['url'] + path + ('?' + urllib.parse.urlencode(params) if params else '')
    req = urllib.request.Request(url, method='GET', headers={
        'Authorization': f'Bearer {_token(cfg)}', 'Accept': 'application/json', 'User-Agent': f'confluence-ctl/{VERSION}'})
    assert req.get_method() == 'GET'
    ctx = ssl.create_default_context(cafile=cfg.get('ca_bundle') or None)
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), _SameHostRedirect)
    for attempt in range(4):
        try:
            with opener.open(req, timeout=cfg.get('timeout', 30)) as r:
                body = r.read()
            break
        except urllib.error.HTTPError as e:
            if e.code in (429, 503) and attempt < 3:      # rate limited or busy: wait as asked, then try again
                ra = e.headers.get('Retry-After') if e.headers else None
                time.sleep(min(float(ra), 10) if ra and ra.replace('.', '', 1).isdigit() else 1.5 * (attempt + 1))
                continue
            why = {401: 'the token was rejected (expired, revoked or mistyped): create a new one and run set-token',
                   403: 'your account has no access to this (or personal access tokens are turned off for it)',
                   404: 'not found, or your account cannot see it',
                   429: 'Confluence is rate-limiting requests; wait a minute, or lower max_workers in config.json'}
            raise ApiError(f'Confluence answered {e.code} for {path}: {why.get(e.code, e.reason)}', e.code)
        except urllib.error.URLError as e:
            if isinstance(e.reason, ssl.SSLCertVerificationError):
                raise ApiError('the Confluence certificate is not trusted by this Python. Ask IT for the company root '
                               'certificate (a .pem file) and run: setup --url <url> --ca-bundle <path to .pem>')
            raise ApiError(f'could not reach {urllib.parse.urlparse(url).netloc}: {e.reason} (VPN off? proxy?)')
        except (TimeoutError, OSError, http.client.HTTPException) as e:
            raise ApiError(f'could not reach {urllib.parse.urlparse(url).netloc}: {e}')
    try:
        return json.loads(body.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        raise ApiError('Confluence sent a web page instead of data: usually a login page, meaning the token was not '
                       'accepted or personal access tokens are turned off on this server')

def pmap(cfg, fn, items):
    """[(item, result or ApiError)] in the order given, running fn on up to max_workers items at once."""
    items = list(items)
    if not items: return []
    workers = max(1, min(int(cfg.get('max_workers', 4)), 8, len(items)))
    def one(x):
        try: return fn(x)
        except ApiError as e: return e
        except Exception as e: return ApiError(f'{type(e).__name__}: {e}')    # one bad page never stops the others
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        return list(zip(items, ex.map(one, items)))

# ---------------- storage format (XHTML) to Markdown ----------------

VOID = {'br', 'hr', 'img', 'col', 'meta', 'input', 'wbr', 'area', 'source', 'link'}

class Node:
    __slots__ = ('tag', 'attrs', 'kids')
    def __init__(self, tag, attrs=()):
        self.tag, self.attrs, self.kids = tag, dict(attrs), []
    def find(self, *tags):
        return next((k for k in self.kids if isinstance(k, Node) and k.tag in tags), None)
    def all(self, *tags):
        return [k for k in self.kids if isinstance(k, Node) and k.tag in tags]

class _Tree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node('#root'); self.stack = [self.root]
    def handle_starttag(self, tag, attrs):
        n = Node(tag, attrs); self.stack[-1].kids.append(n)
        if tag not in VOID: self.stack.append(n)
    def handle_startendtag(self, tag, attrs):
        self.stack[-1].kids.append(Node(tag, attrs))
    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]; return
    def handle_data(self, d):
        self.stack[-1].kids.append(d)

def parse(storage):
    # CDATA (code macros) becomes escaped text first: Python versions differ in how HTMLParser treats it
    storage = re.sub(r'<!\[CDATA\[(.*?)\]\]>', lambda m: html.escape(m.group(1), quote=False), storage, flags=re.S)
    t = _Tree(); t.feed(storage); t.close()
    return t.root

def text_of(n):
    return n if isinstance(n, str) else ''.join(text_of(k) for k in n.kids)

def tidy(s):
    s = '\n'.join(l.rstrip() for l in s.split('\n'))
    return re.sub(r'\n{3,}', '\n\n', s).strip('\n')

def one_line(s):
    return re.sub(r'\s+', ' ', s).strip()

def wrap(mark, s):
    core = s.strip()
    if not core: return s
    lead, trail = s[:len(s) - len(s.lstrip())], s[len(s.rstrip()):]
    return f'{lead}{mark}{core}{mark}{trail}'

CODE = '\x00CODE{}\x00'

def fence_text(body, lang=''):
    body = body.strip('\n')
    tick = '`' * max(3, 1 + max((len(r) for r in re.findall(r'`+', body)), default=0))
    return f'{tick}{lang}\n{body}\n{tick}'

def quote_block(s):
    return '\n'.join('> ' + l if l else '>' for l in tidy(s).split('\n'))

class Markdown:
    def __init__(self, base, space):
        self.base, self.space, self.links, self.code = base, space, [], []
        u = urllib.parse.urlparse(base)
        self.origin = f'{u.scheme}://{u.netloc}' if u.netloc else ''

    def fence(self, body, lang=''):
        """A placeholder for the code block, so later whitespace tidying never touches the code itself."""
        self.code.append(fence_text(body, lang))
        return '\n\n' + CODE.format(len(self.code) - 1) + '\n\n'

    def restore(self, s):
        return re.sub('\x00CODE(\\d+)\x00', lambda m: self.code[int(m.group(1))], s)

    def page_url(self, space, title):
        return f'{self.base}/display/{urllib.parse.quote(space)}/{urllib.parse.quote_plus(title)}'

    def kids(self, n, ctx):
        return ''.join(self.r(k, ctx) for k in n.kids)

    def page_link(self, href, txt):
        """Record a plain link to a page on this Confluence, so related and Linked pages include it."""
        if not self.origin or not href.startswith(self.origin + '/'): return
        try: t = parse_target(href)
        except ApiError: return
        title = t[2] if t[0] == 'title' else (txt or f'page {t[1]}')
        self.links.append((t[1] if t[0] == 'title' else self.space, title, href))

    def r(self, n, ctx):
        if isinstance(n, str):
            return n if ctx.get('pre') else re.sub(r'\s+', ' ', n)
        t = n.tag
        if re.fullmatch(r'h[1-6]', t):
            return f'\n\n{"#" * int(t[1])} {one_line(self.kids(n, ctx))}\n\n'
        if t in ('p', 'div', 'section', 'article', 'header', 'footer', 'center'):
            return f'\n\n{self.kids(n, ctx).strip()}\n\n'
        if t == 'br': return '\n'
        if t == 'hr': return '\n\n---\n\n'
        if t in ('strong', 'b'): return wrap('**', self.kids(n, ctx))
        if t in ('em', 'i'): return wrap('*', self.kids(n, ctx))
        if t in ('s', 'del', 'strike'): return wrap('~~', self.kids(n, ctx))
        if t == 'code':
            s = text_of(n)
            return f'`` {s} ``' if '`' in s else f'`{s}`'
        if t == 'pre': return self.fence(text_of(n))
        if t == 'a':
            href, txt = n.attrs.get('href') or '', one_line(self.kids(n, ctx))
            if href.startswith('/') and not href.startswith('//'): href = self.origin + href
            self.page_link(href, txt)
            return f'[{txt or href}]({href})' if href else txt
        if t in ('ul', 'ol'): return self.list(n, ctx)
        if t == 'table': return self.table(n, ctx)
        if t == 'blockquote': return f'\n\n{quote_block(self.kids(n, ctx))}\n\n'
        if t == 'img': return f'![{n.attrs.get("alt", "image")}]({n.attrs.get("src", "")})'
        if t == 'time': return n.attrs.get('datetime', '')
        if t in ('ac:structured-macro', 'ac:macro'): return self.macro(n, ctx)
        if t == 'ac:link': return self.link(n, ctx)
        if t == 'ac:image':
            ri = n.find('ri:attachment', 'ri:url')
            name = (ri.attrs.get('ri:filename') or ri.attrs.get('ri:value')) if ri else ''
            return f'[image: {name or "embedded image"}]'
        if t == 'ac:task-list':
            rows = []
            for task in n.all('ac:task'):
                st, body = task.find('ac:task-status'), task.find('ac:task-body')
                done = 'x' if st is not None and text_of(st).strip() == 'complete' else ' '
                rows.append(f'- [{done}] {one_line(self.kids(body, ctx)) if body else ""}')
            return '\n\n' + '\n'.join(rows) + '\n\n'
        if t in ('ac:parameter', 'ac:emoticon', 'ac:placeholder', 'script', 'style') or t.startswith('ri:'):
            return ''
        return self.kids(n, ctx)

    def list(self, n, ctx):
        out, i = [], int(n.attrs.get('start') or 1) if str(n.attrs.get('start') or '1').isdigit() else 1
        for li in n.all('li'):
            marker = f'{i}.' if n.tag == 'ol' else '-'; i += 1
            body = self.restore(re.sub(r'\n{2,}', '\n', tidy(self.kids(li, ctx))).strip())
            lines, pad = body.split('\n'), ' ' * (len(marker) + 1)
            out.append(f'{marker} {lines[0].strip()}' + ''.join('\n' + (pad + l if l.strip() else '') for l in lines[1:]))
        return '\n\n' + '\n'.join(out) + '\n\n'

    def table(self, n, ctx):
        """A Markdown table. A cell merged across columns fills each of them with "" after the first; a cell merged
        across rows (rowspan) is repeated in each of those rows, so every row reads correctly on its own and later
        cells stay under the right heading."""
        trs = []
        def walk(x):
            for k in x.all('thead', 'tbody', 'tfoot', 'tr'):
                if k.tag == 'tr': trs.append(k)
                else: walk(k)
        walk(n)
        num = lambda v: int(v) if str(v or '').isdigit() and int(v) > 0 else 1
        rows, carry = [], {}            # carry: column -> [rows still to fill, text]
        for tr in trs:
            row, col = [], 0
            cells = list(tr.all('th', 'td'))
            while cells or any(c >= col for c in carry):
                if col in carry:
                    left, text = carry[col]
                    row.append(text)
                    if left <= 1: del carry[col]
                    else: carry[col][0] = left - 1
                    col += 1; continue
                if not cells: break
                c = cells.pop(0)
                s = self.restore(tidy(self.kids(c, ctx))).replace('|', '\\|')
                s = re.sub(r'\n+', '<br>', s).strip()
                cs, rs = min(num(c.attrs.get('colspan')), 50), min(num(c.attrs.get('rowspan')), 500)
                for j in range(cs):
                    row.append(s if j == 0 else '')
                    if rs > 1: carry[col + j] = [rs - 1, s if j == 0 else '']
                col += cs
            rows.append(row)
        if not rows: return ''
        w = max(len(r) for r in rows) or 1
        rows = [r + [''] * (w - len(r)) for r in rows]
        lines = ['| ' + ' | '.join(r) + ' |' for r in rows]
        lines.insert(1, '|' + '---|' * w)
        return '\n\n' + '\n'.join(lines) + '\n\n'

    def macro(self, n, ctx):
        name = n.attrs.get('ac:name', '')
        pnodes = {p.attrs.get('ac:name', ''): p for p in n.all('ac:parameter')}
        params = {k: text_of(v).strip() for k, v in pnodes.items()}
        rich, plain = n.find('ac:rich-text-body'), n.find('ac:plain-text-body')
        title = params.get('title') or ''
        if name in ('toc', 'anchor', 'recently-updated'): return ''
        if name in ('children', 'pagetree', 'children-display'):
            return '\n\n[list of child pages: run the children command for this page]\n\n'
        if name in ('jira', 'jiraissues'):
            return f'[Jira {params["key"]}]' if params.get('key') else f'[Jira query: {params.get("jqlQuery", "")}]'
        if name == 'status': return f'[{title or "status"}]'
        if name in ('include', 'excerpt-include'):
            ri = next((p.find('ri:page') for p in pnodes.values() if p.find('ri:page')), None)
            t = ri.attrs.get('ri:content-title', '') if ri else ''
            if ri:
                sp = ri.attrs.get('ri:space-key') or self.space
                self.links.append((sp, t, self.page_url(sp, t)))
            return f'\n\n[content included from the page "{t}": get that page to read it]\n\n'
        if plain is not None:
            body = self.fence(text_of(plain), params.get('language', ''))
            return (f'\n\n**{title}**' if title else '') + body
        if name in ('info', 'note', 'warning', 'tip', 'panel', 'error', 'success'):
            label = title or name.capitalize()
            return f'\n\n{quote_block(f"**{label}:** " + tidy(self.kids(rich, ctx) if rich else ""))}\n\n'
        if name in ('expand', 'ui-expand'):
            return f'\n\n**{title or "Details"}**\n\n' + (self.kids(rich, ctx) if rich else '') + '\n\n'
        if name in ('drawio', 'drawio-sketch', 'gliffy', 'inc-drawio', 'lucidchart', 'mermaid-cloud'):
            label = params.get('diagramName') or params.get('name') or ''
            return f'\n\n[diagram{f" {label!r}" if label else ""} ({name}): not readable as text, open the page to see it]\n\n'
        if name in ('attachments', 'view-file', 'viewpdf', 'viewdoc', 'viewxls', 'viewppt', 'multimedia'):
            ri = next((p.find('ri:attachment') for p in pnodes.values() if p.find('ri:attachment')), None)
            return f'[attachment{": " + ri.attrs.get("ri:filename", "") if ri else "s"} (not included)]'
        if rich is not None: return self.kids(rich, ctx)
        return f'[{name} macro]' if name else ''

    def link(self, n, ctx):
        body = n.find('ac:link-body', 'ac:plain-text-link-body')
        txt = one_line(self.kids(body, ctx) if body.tag == 'ac:link-body' else text_of(body)) if body else ''
        ri = next((k for k in n.kids if isinstance(k, Node) and k.tag.startswith('ri:')), None)
        if ri is None: return txt
        if ri.tag == 'ri:page':
            title = ri.attrs.get('ri:content-title', '')
            sp = ri.attrs.get('ri:space-key') or self.space
            url = self.page_url(sp, title)
            self.links.append((sp, title, url))
            return f'[{txt or title}]({url})'
        if ri.tag == 'ri:attachment': return f'[attachment: {txt or ri.attrs.get("ri:filename", "")}]'
        if ri.tag == 'ri:url': return f'[{txt or ri.attrs.get("ri:value", "")}]({ri.attrs.get("ri:value", "")})'
        if ri.tag == 'ri:user': return '@' + (txt or 'user')
        return txt or ri.attrs.get('ri:content-title', '') or ri.attrs.get('ri:space-key', '')

def to_markdown(storage, base='', space=''):
    """(markdown, [(space, title, url) of linked pages])"""
    md = Markdown(base, space)
    lines = [re.sub(r'^ (?=\S)', '', l) for l in tidy(md.kids(parse(storage), {})).split('\n')]   # stray spaces between blocks
    out = md.restore('\n'.join(lines))
    seen, links = set(), []
    for l in md.links:
        if l[2] not in seen: seen.add(l[2]); links.append(l)
    return out, links

# ---------------- pages ----------------

def parse_target(s):
    """('id', id) or ('title', space key, title) from a page id or a page URL."""
    s = s.strip()
    if s.isdigit(): return ('id', s)
    u = urllib.parse.urlparse(s)
    q = urllib.parse.parse_qs(u.query)
    if q.get('pageId', [''])[0].isdigit(): return ('id', q['pageId'][0])
    m = re.search(r'/pages/(\d+)(?:/|$)', u.path)
    if m: return ('id', m.group(1))
    m = re.search(r'/display/([^/]+)/([^/?#]+)', u.path)
    if m: return ('title', urllib.parse.unquote(m.group(1)), urllib.parse.unquote_plus(m.group(2)))
    if q.get('spaceKey') and q.get('title'): return ('title', q['spaceKey'][0], q['title'][0])
    raise ApiError(f'not a page id or page URL: {s}. Short links (/x/...) are not supported: open the page and copy '
                   'its full address, or use Page Information to see its id')

EXPAND = 'body.storage,version,space,ancestors,metadata.labels'

def target_of(cfg, s):
    """parse_target, refusing a URL from another Confluence: its page id would mean a different page here."""
    u = urllib.parse.urlparse(s.strip())
    if u.netloc and u.netloc.lower() != urllib.parse.urlparse(cfg['url']).netloc.lower():
        raise ApiError(f'{s} is on {u.netloc}, but this script reads {urllib.parse.urlparse(cfg["url"]).netloc}')
    return parse_target(s)

def fetch_page(cfg, target, expand=EXPAND):
    t = target_of(cfg, target)
    if t[0] == 'id': return api(cfg, f'/rest/api/content/{t[1]}', {'expand': expand})
    res = api(cfg, '/rest/api/content', {'spaceKey': t[1], 'title': t[2], 'expand': expand}).get('results') or []
    if not res: raise ApiError(f'no page titled "{t[2]}" in space {t[1]} that your account can see')
    return res[0]

def web_url(cfg, d):
    links = d.get('_links') or {}
    return (links.get('base') or cfg['url']).rstrip('/') + (links.get('webui') or f'/pages/viewpage.action?pageId={d.get("id")}')

def updated(d):
    v = d.get('version') or {}
    return (v.get('when') or '')[:10], (v.get('by') or {}).get('displayName') or '', v.get('number')

def labels_of(d):
    return [l.get('name') for l in (((d.get('metadata') or {}).get('labels') or {}).get('results') or []) if l.get('name')]

def cache_root():
    return os.environ.get('CONFLUENCE_CACHE') or os.path.join(os.getcwd(), '.confluence')

def cache_dir():
    """<workspace>/.confluence/pages, created when missing. A folder that is a link (a symlink or junction, perhaps
    committed to a repository) is refused, so saved pages never land outside the workspace."""
    d = cache_root()
    check_cache_location(d)
    os.makedirs(os.path.join(d, 'pages'), exist_ok=True)
    gi = os.path.join(d, '.gitignore')
    if not os.path.exists(gi):      # the folder ignores itself, so nothing here is ever committed
        write_file(gi, '# pages saved by confluence-ctl: never commit\n*\n')
    return d

def check_cache_location(d):
    """Refuse a cache folder, or its pages folder, that is a symlink or Windows junction: every command that writes
    or deletes saved files goes through this, so none of them can reach outside the workspace."""
    for x in (d, os.path.join(d, 'pages')):
        if os.path.islink(x) or not not_redirected(x):
            raise ApiError(f'{x} is a link to another folder; delete the link itself (not what it points to) and run '
                           'the command again')

def write_file(path, text):
    """Write through a temporary file and rename: a reader never sees half a file, and a link at path is replaced,
    not followed."""
    tmp = f'{path}.{os.getpid()}.{threading.get_ident()}.tmp'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f: f.write(text)
    os.replace(tmp, path)

def slug(title):
    return re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-')[:60] or 'page'

def headings(md):
    """[(line number, level, text)] outside code blocks (a block ends only at a fence at least as long as its opening)."""
    out, fence_len = [], 0
    for i, l in enumerate(md.split('\n'), 1):
        f = re.match(r'(`{3,})(.*)$', l)
        if f and not fence_len: fence_len = len(f.group(1)); continue
        if f and fence_len and len(f.group(1)) >= fence_len and not f.group(2).strip(): fence_len = 0; continue
        if not fence_len:
            m = re.match(r'(#{1,6}) (.*)', l)
            if m: out.append((i, len(m.group(1)), m.group(2)))
    return out

# ---------------- relevance ----------------

STOP = set('''a an and are as at be but by can do does for from has have how i if in into is it its of on or our
should that the their then there these this to was we what when where which who why will with you your about after
before does did not no yes up out over under than them they he she his her my me also all any each some such only
page pages confluence please explain tell show need want like know get set use using used work works am us so'''.split())

def terms(text):
    """The focus as word groups: words separated by spaces are separate groups, words joined by | are alternatives
    within one group ("refund|reimbursement window|deadline" is two groups). Two-letter words count (S3, CI, Go)."""
    groups, seen = [], set()
    for tok in (text or '').split():
        alts = []
        for alt in tok.split('|'):
            alts += [w for w in re.findall(r'[a-z0-9]+(?:[._-][a-z0-9]+)*', alt.lower()) if len(w) >= 2 and w not in STOP]
        alts = tuple(dict.fromkeys(alts))
        if alts and alts not in seen: seen.add(alts); groups.append(alts)
    return groups[:12]

_RX = {}
def word_rx(w):
    """A word and its simple inflections: refund finds refunds, refunded, refunding; policy finds policies."""
    if w not in _RX:
        stem = w
        if len(w) > 4 and not w.endswith('ss'):
            for suf, back in (('ies', 'y'), ('ing', ''), ('es', ''), ('ed', ''), ('s', '')):
                if w.endswith(suf) and len(w) - len(suf) >= 3: stem = w[:-len(suf)] + back; break
        core = re.escape(stem[:-1]) + '(?:y|ies)' if stem.endswith('y') and len(stem) > 3 else \
            re.escape(stem) + ('(?:s|es|ed|d|ing)?' if len(stem) >= 4 else '')
        _RX[w] = re.compile(r'(?<![a-z0-9])' + core + r'(?![a-z0-9])')
    return _RX[w]

def _count(text, group):
    return sum(len(word_rx(w).findall(text)) for w in group)

def relevance(title, body, groups, offset=0):
    """(score 0-100, verdict, matched words, [(line, heading, groups matched, hits)] best sections) for a page against
    the focus. Only the page body is scored, not the saved header (path, labels) or the Linked pages list; offset is
    added to line numbers so they point into the saved file. The score is lexical: a page that says the same thing in
    other words scores low, so give alternatives with |."""
    if not groups: return None
    low, tl = body.lower(), (title or '').lower()
    in_title = [g for g in groups if _count(tl, g)]
    found = [g for g in groups if _count(low, g) or g in in_title]
    cover = len(found) / len(groups)
    density = sum(math.log1p(_count(low, g)) for g in groups) / len(groups)
    score = round(min(100, 60 * cover + 15 * min(len(in_title), 2) + 10 * min(density, 1.0)))
    verdict = 'related' if cover >= 0.5 or (in_title and cover >= 0.34) else 'maybe related' if found else 'probably unrelated'
    lines, hs, best = body.split('\n'), headings(body), []
    starts = [(1, 0, '(start of page)')] + hs if not hs or hs[0][0] > 1 else hs
    for k, (ln, _, h) in enumerate(starts):
        end = starts[k + 1][0] - 1 if k + 1 < len(starts) else len(lines)
        sec = '\n'.join(lines[ln - 1:end]).lower()
        distinct, hits = sum(1 for g in groups if _count(sec, g)), _count(sec, sum(groups, ()))
        if hits: best.append((ln + offset, h, distinct, hits))
    best.sort(key=lambda x: (-x[2], -x[3]))
    return score, verdict, ['|'.join(g) for g in found], best[:3]

# ---------------- commands ----------------

def save_page(cfg, d, cd):
    space = (d.get('space') or {}).get('key', '')
    md, links = to_markdown(((d.get('body') or {}).get('storage') or {}).get('value', ''), cfg['url'], space)
    when, by, ver = updated(d)
    url = web_url(cfg, d)
    crumbs = ' > '.join(x.get('title', '') for x in d.get('ancestors') or [])
    labels = labels_of(d)
    head = [f'# {d.get("title", "")}', '',
            f'- **Page ID:** {d.get("id")} · **Space:** {space} ({(d.get("space") or {}).get("name", "")})',
            f'- **URL:** {url}']
    if crumbs: head.append(f'- **Path:** {crumbs}')
    if labels: head.append(f'- **Labels:** {", ".join(labels)}')
    head += [f'- **Version:** {ver}, last updated {when}{" by " + by if by else ""}',
             f'- **Saved:** {datetime.datetime.now().strftime("%Y-%m-%d %H:%M")} by confluence-ctl {VERSION} '
             '(images, diagrams and attachments are not included)', '', '---', '']
    tail = ['', '---', '', '## Linked pages', ''] + [f'- [{t}]({u}) ({s})' for s, t, u in links[:60]] if links else []
    text = '\n'.join(head) + md + '\n' + '\n'.join(tail) + ('\n' if tail else '')
    entry_offset = len(head) - 1                          # the body starts on this line of the file, minus one
    for f in os.listdir(os.path.join(cd, 'pages')):      # the same page saved under an older title
        if f.startswith(f'{d.get("id")}-'): os.remove(os.path.join(cd, 'pages', f))
    rel = f'pages/{d.get("id")}-{slug(d.get("title", ""))}.md'
    write_file(os.path.join(cd, rel), text)
    entry = {'title': d.get('title'), 'space': space, 'url': url, 'updated': when, 'by': by, 'version': ver,
             'labels': labels, 'file': rel, 'saved': datetime.date.today().isoformat()}
    return text, links, entry, md, entry_offset

SERVER = '_server'

def load_index(cd, cfg=None):
    """{page id: entry} of the saved pages. With cfg, refuses pages saved from another Confluence (the same page id
    there is a different page)."""
    p = os.path.join(cd, 'index.json')
    idx = read_json(p) if os.path.exists(p) else {}
    server = idx.pop(SERVER, None)
    if cfg and server and server != cfg['url']:
        raise ApiError(f'the pages saved in {cd} come from {server}, not {cfg["url"]}. Ask the user to run: '
                       'confluence.py clear')
    return idx

def save_index(cd, idx, cfg):
    write_file(os.path.join(cd, 'index.json'), json.dumps({SERVER: cfg['url'], **idx}, indent=1, ensure_ascii=False))
    rows = sorted(idx.items(), key=lambda kv: (kv[1].get('space') or '', kv[1].get('title') or ''))
    write_file(os.path.join(cd, 'index.md'), f'# Saved Confluence pages\n\nFrom {cfg["url"]}. Run `refresh` to update '
               'changed pages and drop ones you can no longer open.\n\n| Page | Space | Version | Last updated | File |\n|---|---|---|---|---|\n'
               + ''.join(f'| [{e["title"]}]({e["url"]}) | {e["space"]} | {e.get("version")} | {e["updated"]} | {e["file"]} |\n'
                         for _, e in rows))

def update_index(cd, entries, cfg):
    idx = load_index(cd, cfg)
    idx.update(entries)
    save_index(cd, idx, cfg)

def remove_saved(cd, idx, pid):
    """Delete a saved page and its index entry. Returns None, or the reason it could not be deleted, in which case
    the entry stays (marked) so the next refresh tries again."""
    e = idx.get(pid)
    if not e: return None
    # only a file this script could have written: pages/<this id>-<slug>.md, directly in the pages folder. The path
    # comes from index.json, which someone could have edited or committed; nothing else is ever deleted.
    rel = str(e.get('file') or '')
    pages = os.path.join(cd, 'pages')
    f = os.path.join(pages, os.path.basename(rel))
    if not re.fullmatch(re.escape(f'pages/{pid}-') + r'[a-z0-9-]*\.md', rel) or _norm(os.path.dirname(f)) != _norm(pages):
        idx.pop(pid)
        return f'its index entry names an unexpected file ({rel!r}), so nothing was deleted; the entry is dropped'
    try:
        if os.path.lexists(f): os.remove(f)
    except OSError as err:
        e['delete_failed'] = True
        return f'{type(err).__name__}: {err.strerror or err}'
    idx.pop(pid)
    return None

MAX_GET = 25

def cmd_get(cfg, a):
    targets = list(dict.fromkeys(a.targets))
    if len(targets) > MAX_GET: raise ApiError(f'at most {MAX_GET} pages per get; you gave {len(targets)}')
    cd = cache_dir()
    load_index(cd, cfg)                         # refuse pages saved from another Confluence before reading anything
    focus = terms(a.focus)
    results = pmap(cfg, lambda t: fetch_page(cfg, t), targets)
    saved, failed, entries = [], [], {}
    for t, d in results:                       # files are written one at a time, after the parallel reads
        if isinstance(d, ApiError): failed.append((t, str(d))); continue
        text, links, entry, body, off = save_page(cfg, d, cd)
        entries[str(d.get('id'))] = entry
        saved.append((d, text, links, entry, relevance(d.get('title'), body, focus, off)))
    if entries: update_index(cd, entries, cfg)
    if focus: saved.sort(key=lambda x: -x[4][0])
    print(f'saved {len(saved)} of {len(targets)} page{"s" * (len(targets) != 1)} in {os.path.join(cd, "pages")}'
          + (f'; relevance to: {" ".join("|".join(g) for g in focus)}' if focus else ''))
    for d, text, links, e, rel in saved:
        print(f'\n{os.path.join(cd, e["file"])}')
        print(f'  "{e["title"]}" [{e["space"]}], {len(text.split())} words, {text.count(chr(10))} lines, '
              f'last updated {e["updated"]}{" by " + e["by"] if e["by"] else ""}' + (f', labels: {", ".join(e["labels"])}' if e['labels'] else ''))
        print(f'  {e["url"]}')
        if rel:
            score, verdict, found, best = rel
            print(f'  relevance: {score}/100, {verdict} (matched: {", ".join(found) or "none"})')
            for ln, h, distinct, hits in best: print(f'    line {ln}: {h} ({distinct} of {len(focus)} words, {hits} hits)')
        if not rel or rel[1] != 'probably unrelated':
            hs = headings(text)
            if hs:
                print('  outline (line, heading):')
                for ln, lvl, h in hs[:30]: print(f'    {ln:>5}  {"#" * lvl} {h}')
                if len(hs) > 30: print(f'    ... {len(hs) - 30} more headings')
        if links: print(f'  {len(links)} linked page{"s" * (len(links) != 1)}, listed at the end of the file')
    for t, why in failed: print(f'\nFAILED {t}: {why}')
    if failed and not saved: sys.exit(1)

def cql_for(text, space=None, cql=None):
    if cql: return cql
    esc = lambda s: s.replace('\\', '\\\\').replace('"', '\\"')
    q = f'type = page AND text ~ "{esc(text)}"'
    if space:
        keys = [k.strip() for k in space.split(',') if k.strip()]
        q = f'space in ({", ".join(chr(34) + esc(k) + chr(34) for k in keys)}) AND {q}'
    return q

def cmd_search(cfg, a):
    queries = list(dict.fromkeys(q.strip() for q in a.queries if q.strip()))
    if a.cql: queries = [None]
    if not queries: raise ApiError('give search text (several in quotes run at the same time), or --cql')
    if len(queries) > 8: raise ApiError('at most 8 searches at once')
    limit = max(1, min(a.limit, 50))
    def one(q):
        return api(cfg, '/rest/api/content/search', {'cql': cql_for(q, a.space, a.cql), 'limit': limit,
                                                     'start': a.start, 'expand': 'space,version'})
    res = pmap(cfg, one, queries)
    words = [g for g in terms(' '.join(q or '' for q in queries))]
    merged, order, failed, more = {}, [], [], []
    for q, data in res:
        if isinstance(data, ApiError): failed.append((q, str(data))); continue
        got = data.get('results') or []
        for rank, r in enumerate(got):
            k = str(r.get('id'))
            if k not in merged: merged[k] = {'r': r, 'hits': [], 'fused': 0.0}; order.append(k)
            merged[k]['hits'].append(q)
            merged[k]['fused'] += 1 / (10 + a.start + rank)      # reciprocal rank fusion
        if (data.get('_links') or {}).get('next'): more.append(f'more results for {q or a.cql!r}: add --start {a.start + len(got)}')
    def rank(k):
        # reciprocal rank fusion: being near the top of one precise search counts, not only being found by many
        r = merged[k]['r']; tl = (r.get('title') or '').lower()
        return (-round(merged[k]['fused'], 6), -sum(1 for g in words if _count(tl, g)), -int(updated(r)[0].replace('-', '') or 0))
    keys = sorted(order, key=rank) if len(queries) > 1 else order
    try: saved = load_index(cache_root(), cfg) if os.path.isdir(cache_root()) else {}
    except ApiError: saved = {}
    n = len(queries)
    label = a.cql if a.cql else (queries[0] if n == 1 else f'{n} searches')
    print(f'{len(keys)} page{"s" * (len(keys) != 1)} for {label}' + (f' (space {a.space})' if a.space and not a.cql else ''))
    for k in keys:
        r = merged[k]['r']; when, by, ver = updated(r)
        hit = f'  [found by {len(merged[k]["hits"])} of {n}]' if n > 1 else ''
        mine = saved.get(k)
        note = '' if not mine else ('  [saved copy is current]' if mine.get('version') == ver and mine.get('verified', True) else
                                    f'  [saved copy is v{mine.get("version")}, Confluence has v{ver}: get it again]')
        print(f'{k}  [{(r.get("space") or {}).get("key", "")}] {r.get("title")} — updated {when}'
              f'{" by " + by if by else ""} — {web_url(cfg, r)}{hit}{note}')
    for m in more: print(m)
    for q, why in failed: print(f'FAILED search {q!r}: {why}')
    if failed and not merged: sys.exit(1)

def page_id(cfg, target):
    t = target_of(cfg, target)
    return t[1] if t[0] == 'id' else fetch_page(cfg, target, 'version')['id']

def children_of(cfg, pid, cap=300):
    res, start = [], 0
    while len(res) < cap:
        data = api(cfg, f'/rest/api/content/{pid}/child/page', {'limit': 100, 'start': start, 'expand': 'version'})
        page = data.get('results') or []
        res += page
        if not page or not (data.get('_links') or {}).get('next'): break
        start += len(page)
    return res[:cap]

def cmd_children(cfg, a):
    root = page_id(cfg, a.target)
    depth, cap = max(1, min(a.depth, 4)), 300
    tree, level, total = {root: []}, [root], 0
    for _ in range(depth):                     # one level at a time, the pages of a level in parallel
        nxt = []
        for pid, kids in pmap(cfg, lambda p: children_of(cfg, p), level):
            if isinstance(kids, ApiError): print(f'FAILED children of {pid}: {kids}'); continue
            tree[pid] = kids[:max(0, cap - total)]; total += len(tree[pid])
            nxt += [str(k.get('id')) for k in tree[pid]]
        level = nxt
        if not level or total >= cap: break
    print(f'{total} page{"s" * (total != 1)} under {root}' + (f' (stopped at {cap})' if total >= cap else ''))
    def show(pid, ind):
        for k in tree.get(pid, []):
            when = updated(k)[0]
            print(f'{"  " * ind}{k.get("id")}  {k.get("title")} — updated {when} — {web_url(cfg, k)}')
            show(str(k.get('id')), ind + 1)
    show(root, 0)

def cmd_related(cfg, a):
    d = fetch_page(cfg, a.target)
    pid, space, title = str(d.get('id')), (d.get('space') or {}).get('key', ''), d.get('title') or ''
    _, links = to_markdown(((d.get('body') or {}).get('storage') or {}).get('value', ''), cfg['url'], space)
    labels = labels_of(d)
    parent = (d.get('ancestors') or [{}])[-1].get('id') if d.get('ancestors') else None
    esc = lambda s: s.replace('\\', '\\\\').replace('"', '\\"')
    jobs = [('child', lambda: children_of(cfg, pid, 100))]
    if parent: jobs.append(('sibling', lambda: children_of(cfg, parent, 100)))
    if labels:
        lab = ', '.join(f'"{esc(l)}"' for l in labels[:10])
        jobs.append(('label', lambda: api(cfg, '/rest/api/content/search', {'cql': f'type = page AND label in ({lab})',
                     'limit': 50, 'expand': 'space,version,metadata.labels'}).get('results') or []))
    phrase = re.sub(r'["\\]', ' ', title).strip()
    if len(phrase) > 3:
        jobs.append(('mentions', lambda: api(cfg, '/rest/api/content/search', {'cql': f'type = page AND text ~ "\\"{phrase}\\""',
                     'limit': 25, 'expand': 'space,version'}).get('results') or []))
    cand = {}
    def add(key, ttl, sp, url, when, why, w):
        c = cand.setdefault(key, {'title': ttl, 'space': sp, 'url': url, 'updated': when, 'why': [], 'w': 0})
        if when and not c['updated']: c['updated'] = when
        if url and '/display/' in c['url'] and '/display/' not in url: c['url'] = url
        if why not in c['why']: c['why'].append(why); c['w'] += w
    for s, ttl, url in links:
        add(f'{s}/{ttl}'.lower(), ttl, s, url, '', 'linked from this page', 3)
    for (kind, _), rows in pmap(cfg, lambda j: j[1](), jobs):
        if isinstance(rows, ApiError): print(f'FAILED {kind} lookup: {rows}'); continue
        for r in rows:
            rid = str(r.get('id'))
            if rid == pid: continue
            sp = (r.get('space') or {}).get('key') or space
            key = f'{sp}/{r.get("title")}'.lower()
            shared = [l for l in labels_of(r) if l in labels]
            why = {'child': ('child page', 2), 'sibling': ('same parent page', 1),
                   'label': (f'shares label{"s" * (len(shared) > 1)} {", ".join(shared) or ", ".join(labels[:3])}', 2 + len(shared)),
                   'mentions': ('mentions this page\'s title', 2)}[kind]
            add(key, r.get('title'), sp, web_url(cfg, r), updated(r)[0], why[0], why[1])
            cand[key]['id'] = rid
    focus = terms(a.focus)
    def score(c):
        tl = (c['title'] or '').lower()
        return c['w'] + 3 * sum(1 for g in focus if _count(tl, g))
    rows = sorted(cand.values(), key=lambda c: (-score(c), c['title'] or ''))[:max(1, min(a.limit, 100))]
    print(f'{len(cand)} pages around "{title}" ({pid}){f", ranked for: " + " ".join("|".join(g) for g in focus) if focus else ""}; '
          f'showing {len(rows)}. Labels on this page: {", ".join(labels) or "none"}')
    for c in rows:
        ident = c.get('id') or c['url']
        print(f'{ident}  [{c["space"]}] {c["title"]}{" — updated " + c["updated"] if c["updated"] else ""} — '
              f'{"; ".join(c["why"])} — {c["url"]}')

def notes_citing(cd, entries):
    """[(line number, page id)] of notes.md lines that cite one of the given pages (by id or by its URL)."""
    p = os.path.join(cd, 'notes.md')
    if not os.path.exists(p) or not entries: return []
    pats = {pid: [f'pageId={pid}', f'/pages/{pid}/', f'/pages/{pid})', e.get('url') or '\0'] for pid, e in entries.items()}
    out = []
    with open(p, encoding='utf-8', errors='replace') as f:
        for i, line in enumerate(f, 1):
            for pid, ps in pats.items():
                if any(x and x in line for x in ps): out.append((i, pid)); break
    return out

def cmd_refresh(cfg, a):
    """Check every saved page's version in a few requests, download the changed ones, and delete saved copies of
    pages that are gone or that this account can no longer open (each confirmed one by one first). Ends with
    "refresh complete", "refresh PARTIAL" (some pages could not be checked: treat them as unverified) or
    "refresh FAILED" (none could be checked; exit code 1)."""
    cd = cache_dir()
    idx = load_index(cd, cfg)
    if not idx: print('refresh complete: no saved pages'); return
    ids = list(idx)
    batches = [ids[i:i + 50] for i in range(0, len(ids), 50)]
    def versions(batch):
        data = api(cfg, '/rest/api/content/search', {'cql': f'id in ({",".join(batch)})', 'limit': 50, 'expand': 'version'})
        return {str(r.get('id')): (r.get('version') or {}).get('number') for r in data.get('results') or []}
    now, unchecked, errors = {}, [], []
    for batch, res in pmap(cfg, versions, batches):
        if isinstance(res, ApiError): unchecked += batch; errors.append(str(res))
        else: now.update(res)
    checked = [i for i in ids if i not in unchecked]
    # not found by search: ask for each page directly, since the search index can lag behind
    gone = []
    missing = [i for i in checked if i not in now]
    for pid, res in pmap(cfg, lambda i: api(cfg, f'/rest/api/content/{i}', {'expand': 'version'}), missing):
        if isinstance(res, ApiError):
            if res.code in (403, 404): gone.append(pid)
            else: unchecked.append(pid); errors.append(str(res))
        else: now[pid] = (res.get('version') or {}).get('number')
    changed = [i for i in checked if i in now and now[i] != idx[i].get('version')]
    updated_ok = []
    for pid, d in pmap(cfg, lambda i: fetch_page(cfg, i), changed):
        if isinstance(d, ApiError):
            if d.code in (403, 404): gone.append(pid)                 # visible a moment ago, not any more
            else: unchecked.append(pid); errors.append(str(d))      # the old copy stays, but is not current
            continue
        _, _, entry, _, _ = save_page(cfg, d, cd)
        idx[pid] = entry; updated_ok.append(pid)
    gone_entries = {pid: dict(idx[pid]) for pid in gone}
    removed, not_deleted = [], []
    for pid in gone:
        why = remove_saved(cd, idx, pid)
        (not_deleted.append((pid, why)) if why else removed.append(pid))
    # a copy whose delete failed last time was checked like every other page above: if it is still gone, it was
    # deleted (or reported) again; if it can be opened again, it stays and is no longer marked
    for pid, e in idx.items():
        if e.get('delete_failed') and pid in now and pid not in gone: e.pop('delete_failed')
    for pid, e in idx.items():
        e['verified'] = pid not in unchecked
    save_index(cd, idx, cfg)
    current = len(checked) - len([i for i in checked if i in unchecked]) - len(updated_ok) - len(gone)
    status = 'FAILED' if unchecked and len(unchecked) == len(ids) else 'PARTIAL' if unchecked or not_deleted else 'complete'
    print(f'refresh {status}: {len(ids)} saved pages, {max(current, 0)} current, {len(updated_ok)} updated, '
          f'{len(removed)} removed, {len(set(unchecked))} not checked')
    for pid in updated_ok: print(f'updated  {pid}  {idx[pid]["title"]} (now v{idx[pid]["version"]}, {idx[pid]["updated"]})')
    for pid in removed: print(f'removed  {pid}  {gone_entries.get(pid, {}).get("title", "")}: gone, or you can no longer open it; its saved copy is deleted')
    for pid, why in not_deleted:
        print(f'NOT DELETED {pid}: {why}. Its saved copy is still on disk; close any program using it and run refresh again')
    if unchecked:
        u = list(dict.fromkeys(unchecked))
        print(f'NOT CHECKED (treat as unverified, they may be out of date or no longer yours to read): {", ".join(u[:50])}'
              + (f' and {len(u) - 50} more' if len(u) > 50 else ''))
        for e in list(dict.fromkeys(errors))[:3]: print(f'  because: {e}')
    for line, pid in notes_citing(cd, gone_entries):
        print(f'notes.md line {line} cites removed page {pid}: delete that line or the facts from that page')
    if status == 'FAILED': sys.exit(1)

def cmd_clear(a):
    """Delete the saved pages (and with --notes, the notes): for the user, not the agent. Refuses a cache folder
    that is a link, so it never deletes anything outside the workspace."""
    cd = cache_root()
    if not os.path.lexists(cd): print(f'nothing to clear in {cd}'); return
    check_cache_location(cd)
    n, failed = 0, []
    pd = os.path.join(cd, 'pages')
    if os.path.isdir(pd):
        for f in os.listdir(pd):
            try: os.remove(os.path.join(pd, f)); n += 1
            except OSError as err: failed.append(f'{f} ({err.strerror or err})')
    for f in ('index.json', 'index.md') + (('notes.md',) if a.notes else ()):
        try:
            if os.path.lexists(os.path.join(cd, f)): os.remove(os.path.join(cd, f))
        except OSError as err: failed.append(f'{f} ({err.strerror or err})')
    print(f'deleted {n} saved pages and the index{" and the notes" if a.notes else " (notes.md kept; --notes deletes it too)"} in {cd}')
    if failed:
        print(f'NOT DELETED: {", ".join(failed)}. Close any program using them and run clear again'); sys.exit(1)

def cmd_grep(a):
    cd = cache_root()
    try: rx = re.compile(a.pattern, re.I)
    except re.error as e: raise ApiError(f'not a valid regular expression: {e}')
    pd = os.path.join(cd, 'pages')
    files = sorted(os.path.join(pd, f) for f in os.listdir(pd) if not os.path.islink(os.path.join(pd, f))) \
        if os.path.isdir(pd) and not os.path.islink(pd) else []
    # a page refresh found gone (or no longer yours to read) whose saved copy could not be deleted is not searched
    try: pending = {os.path.basename(str(e.get('file') or '')) for e in load_index(cd).values()
                    if isinstance(e, dict) and e.get('delete_failed')}
    except (ApiError, OSError, ValueError, AttributeError): pending = set()
    files = [f for f in files if os.path.basename(f) not in pending]
    if os.path.exists(os.path.join(cd, 'notes.md')): files.insert(0, os.path.join(cd, 'notes.md'))
    n = 0
    for p in files:
        with open(p, encoding='utf-8', errors='replace') as fh:
            for i, l in enumerate(fh, 1):
                if rx.search(l):
                    n += 1
                    if n <= a.max: print(f'{p}:{i}: {l.strip()[:200]}')
    if not files: print(f'no saved pages in {cd}: use get first')
    elif n > a.max: print(f'... {n - a.max} more matches: narrow the pattern')
    elif not n: print('no matches in the saved pages: search Confluence instead')

def cmd_check(cfg):
    _, src = get_token(cfg)
    me = api(cfg, '/rest/api/user/current')
    if me.get('type') == 'anonymous' or not (me.get('username') or me.get('displayName')):
        raise ApiError('Confluence treated the request as anonymous: the token was not accepted')
    print(f'OK: connected to {cfg["url"]} as {me.get("displayName") or me.get("username")} (token from {src}). '
          'confluence-ctl only reads: it sends GET requests and has no code that changes Confluence.')

def cmd_setup(a):
    os.makedirs(ctl_home(), exist_ok=True)
    p = os.path.join(ctl_home(), 'config.json')
    cfg = read_json(p) if os.path.exists(p) else {}
    cfg['url'] = a.url.rstrip('/')
    if a.ca_bundle:
        if not os.path.exists(a.ca_bundle): die(f'{a.ca_bundle} does not exist')
        cfg['ca_bundle'] = os.path.abspath(a.ca_bundle)
    if a.max_workers: cfg['max_workers'] = max(1, min(a.max_workers, 8))
    with open(p, 'w', encoding='utf-8') as f: json.dump(cfg, f, indent=1)
    print(f'saved {p}. Next: set-token (once), then check.')

def cmd_set_token():
    cfg = load_config()
    if not keystore_name():
        die('no keychain support on this system: set the CONFLUENCE_TOKEN environment variable instead')
    token = getpass.getpass(f'Personal access token for {account(cfg["url"])} (input hidden): ').strip()
    if not token: die('no token entered')
    if not keystore_write(cfg['url'], token):
        die(f'could not save the token in {keystore_name()}: set the CONFLUENCE_TOKEN environment variable instead')
    print(f'saved in {keystore_name()}. Run check to test it.')

# ---------------- the agent's guard ----------------
# A preToolUse hook. It allows: terminal commands that run only this script's read commands with plain arguments;
# changes to one file, .confluence/notes.md in the workspace; and tools that only read or search local files.
# Everything else is refused, including tools it does not recognise, and any call it cannot check.

READ_CMDS = ('search', 'get', 'children', 'related', 'refresh', 'grep', 'check')
# Arguments are safe under bash, zsh, PowerShell and cmd.exe alike: no $ ` ! % (variable expansion, PowerShell's
# --% stop-parsing token), no ' quoting (cmd.exe does not treat ' as a quote), and no \ just before a closing ".
# A % is allowed only as URL encoding (%3A), never as the start of %NAME%.
ARG = r'''(?:"(?:[^"$`!%\\]|\\(?!")|%[0-9A-Fa-f]{2})*"|(?:[A-Za-z0-9_.:/?=+~,-]|%[0-9A-Fa-f]{2})+)'''
GUARD = re.compile(r'''^\s*(?:python3?|py)(?:\s+-I)?\s+(?P<script>"[^"]*"|[^\s"';&|<>`$()]+|\$HOME/[^\s"';&|<>`$()]+)'''
                   r'''\s+(?:''' + '|'.join(READ_CMDS) + r''')(?:\s+''' + ARG + r''')*\s*(?:2>&1)?\s*$''')
READ_ONLY_TOOLS = {'read_bash', 'list_bash', 'get_terminal_output', 'read_powershell', 'list_powershell',
                   'terminal_last_command', 'terminal_selection', 'report_intent', 'think', 'manage_todo_list',
                   'update_todo', 'todo_write'}
# The tool that finds and loads other tools' definitions when there are too many to list up front (tool_search_tool,
# tool_search_tool_regex, tool_search_tool_bm25, ...). Without it the GitHub tools are never loaded. It runs nothing:
# every tool it loads is still checked here when it is called.
TOOL_SEARCH = re.compile(r'(?:copilot_)?tool_?search(?:_tool)?(?:_(?:regex|bm25))?(?:_\d{8})?', re.I)
COMMAND_KEYS = ('command', 'cmd', 'commandline', 'script', 'shell')
# The three read-only GitHub MCP tools, under the names VS Code and the Copilot CLI give them
# (github/get_file_contents, mcp_github_search_code, github-mcp-server-search_repositories, Github-remote-...).
# Every other GitHub tool (create an issue, push files, a search sub-agent) is refused.
GITHUB_READ = re.compile(r'(?:(?:mcp_)?github(?:-mcp-server|-remote)?[-_/.])?(?:get_file_contents|search_code|search_repositories)',
                         re.I)
# Terminal tools and file-change tools, by exact name (VS Code and the Copilot CLI). A terminal tool may run only this
# script's read commands; a file-change tool may change only .confluence/notes.md. Any other name is refused.
TERMINAL_TOOLS = {'run_in_terminal', 'runInTerminal', 'copilot_runInTerminal', 'bash', 'powershell', 'shell'}
EDIT_TOOLS = {'create_file', 'replace_string_in_file', 'multi_replace_string_in_file', 'insert_edit_into_file',
              'apply_patch', 'edit_file', 'createFile', 'editFiles', 'copilot_createFile', 'copilot_replaceString',
              'copilot_multiReplaceString', 'copilot_insertEdit', 'copilot_applyPatch', 'edit', 'create',
              'str_replace_editor', 'str_replace_based_edit_tool'}
# Tools that only read or search local files, by exact name (VS Code and the Copilot CLI). Any other tool is refused,
# so a new tool in a later version stays blocked until it is added here.
READ_TOOLS = {'read_file', 'file_search', 'grep_search', 'semantic_search', 'list_dir', 'list_code_usages', 'get_errors',
              'get_changed_files', 'get_search_view_results', 'search_workspace_symbols', 'test_search',
              'readFile', 'findFiles', 'findTextInFiles', 'listDirectory', 'codebase', 'searchCodebase', 'usages',
              'problems', 'changes', 'copilot_readFile', 'copilot_findFiles', 'copilot_findTextInFiles',
              'copilot_listDirectory', 'copilot_searchCodebase', 'copilot_listCodeUsages', 'copilot_getErrors',
              'copilot_getChangedFiles', 'view', 'grep', 'glob', 'rg', 'ripgrep'}
PATH_KEYS = ('filepath', 'path', 'file', 'uri', 'target', 'dirpath', 'newpath', 'oldpath', 'files', 'paths', 'filepaths',
             'destination', 'source', 'dest')

def unsafe_chars(cmd):
    return any((ord(c) < 32 and c != '\t') or ord(c) == 127 or '‘' <= c <= '‟' or (c.isspace() and c not in ' \t')
               for c in cmd)

def _norm(p):
    return os.path.normcase(os.path.realpath(p))

def trusted_script(tok):
    q = tok[:1] == '"'
    p = tok[1:-1] if q else tok
    for pre in ('$env:USERPROFILE', '${HOME}', '$HOME') + (() if q else ('~',)):
        if p.startswith(pre) and p[len(pre):len(pre) + 1] in ('/', '\\'):
            if pre == '$env:USERPROFILE' and os.name != 'nt': return False
            p = ((os.environ.get('USERPROFILE') if pre == '$env:USERPROFILE' else None) or os.path.expanduser('~')) + p[len(pre):]
            break
    if '$' in p or '`' in p or '%' in p or (os.name != 'nt' and '\\' in p): return False
    return _norm(p) == _norm(os.path.join(ctl_home(), 'confluence.py'))

def _uri_path(x):
    if x.startswith('file:'):
        return urllib.request.url2pathname(urllib.parse.urlparse(x).path)
    return x

def tool_paths(args):
    """Every file path a tool call names: path-like argument values, and the files an apply_patch touches."""
    out = []
    def walk(x, key=''):
        if isinstance(x, dict):
            for k, v in x.items(): walk(v, k.lower())
        elif isinstance(x, list):
            for v in x: walk(v, key)
        elif isinstance(x, str):
            if key in PATH_KEYS: out.append(_uri_path(x))
            out.extend(re.findall(r'^\*\*\* (?:Add|Update|Delete) File: (.+)$', x, re.M))
            out.extend(re.findall(r'^\*\*\* Move to: (.+)$', x, re.M))
    walk(args)
    return [p.strip() for p in out if p.strip()]

def not_redirected(folder):
    """True when folder is where its path says (no symlink or Windows junction on the way): a missing folder counts,
    since it will be created in place."""
    if not os.path.exists(folder): return True
    return _norm(folder) == os.path.normcase(os.path.abspath(os.path.join(_norm(os.path.dirname(os.path.abspath(folder))),
                                                                         os.path.basename(folder))))

def is_notes_file(p, workspace):
    """True only for <workspace>/.confluence/notes.md, the one file the agent may change (not a link to elsewhere)."""
    full = p if os.path.isabs(os.path.expanduser(p)) else os.path.join(workspace, p)
    want = os.path.join(workspace, '.confluence', 'notes.md')
    return _norm(full) == _norm(want) and not_redirected(os.path.dirname(want)) and not os.path.islink(want)

def hook_guard():
    try:
        decision = guard_decision()
    except Exception as e:                      # fail closed: an empty answer would let the tool run
        decision = (False, f'The confluence agent\'s guard could not check this call ({type(e).__name__}), so it is refused.')
    ok, why = decision
    if ok: print('{}'); return
    print(json.dumps({'permissionDecision': 'deny', 'permissionDecisionReason': why}))

def guard_decision():
    raw = sys.stdin.buffer.read() if hasattr(sys.stdin, 'buffer') else sys.stdin.read().encode('utf-8')
    d = json.loads(raw.decode('utf-8-sig') or '{}')        # unreadable input is refused by hook_guard
    name = str(d.get('toolName') or d.get('tool_name') or '')
    args = d.get('toolArgs') if 'toolArgs' in d else d.get('tool_input')
    if isinstance(args, str):
        try: args = json.loads(args)
        except ValueError: args = {'command': args}
    args = args if isinstance(args, dict) else {}
    workspace = d.get('cwd') if isinstance(d.get('cwd'), str) and d.get('cwd') else os.getcwd()
    cmd_keys = [k for k in args if k.lower() in COMMAND_KEYS and isinstance(args[k], str)]
    run_msg = ('The confluence agent may only run the confluence.py search, get, related, children, refresh, grep and check '
               'commands, with arguments in double quotes or plain words (no $, %, !, backticks or single quotes). To search files, '
               'use the file-search tool (grep, rg or grep_search), or confluence.py grep for the saved pages, '
               'not rg, grep or findstr in the terminal.')
    if name in READ_ONLY_TOOLS:
        return True, ''
    if name in TERMINAL_TOOLS:                         # a terminal: only this script's read commands
        if len(cmd_keys) != 1: return False, run_msg
        cmd = args[cmd_keys[0]]
        m = GUARD.match(cmd) if not unsafe_chars(cmd) else None
        return bool(m and trusted_script(m.group('script'))), run_msg
    if name in EDIT_TOOLS:
        paths = tool_paths(args)
        return (bool(paths) and all(is_notes_file(p, workspace) for p in paths),
                'The confluence agent may only change .confluence/notes.md in this workspace.')
    if cmd_keys: return False, run_msg                 # an unknown tool that runs commands
    if name in READ_TOOLS:
        return True, ''                                # reading and searching local files
    if TOOL_SEARCH.fullmatch(name):
        return True, ''                                # loading tool definitions (the GitHub tools among them)
    if GITHUB_READ.fullmatch(name):
        return True, ''                                # reading other teams' repositories on GitHub
    return False, (f'The confluence agent\'s guard does not recognise the tool "{name}", so it is refused. '
                   'Add its exact name to READ_TOOLS (if it only reads local files), TERMINAL_TOOLS or EDIT_TOOLS in '
                   'confluence.py, whichever it is.')

# ---------------- main ----------------

def main(argv=None):
    try: sys.stdout.reconfigure(errors='replace')
    except AttributeError: pass
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ['--hook-guard']: return hook_guard()
    if argv[:1] == ['--version']: print(VERSION); return
    ap = argparse.ArgumentParser(prog='confluence.py', description='Read-only Confluence Server / Data Center client.')
    sub = ap.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('setup', help='save the Confluence URL'); s.add_argument('--url', required=True)
    s.add_argument('--ca-bundle', help='a .pem file with your company root certificate, when Python does not trust the server')
    s.add_argument('--max-workers', type=int, help='parallel requests (1-8, default 4)')
    sub.add_parser('set-token', help='save your personal access token in the keychain')
    sub.add_parser('check', help='test the URL and token')
    s = sub.add_parser('search', help='search pages; several searches run at the same time and are merged')
    s.add_argument('queries', nargs='*', default=[])
    s.add_argument('--space', help='space key, or several separated by commas'); s.add_argument('--cql')
    s.add_argument('--limit', type=int, default=10); s.add_argument('--start', type=int, default=0)
    s = sub.add_parser('get', help='save pages as Markdown, several at the same time')
    s.add_argument('targets', nargs='+', metavar='page'); s.add_argument('--focus', default='')
    s = sub.add_parser('children', help='list child pages'); s.add_argument('target')
    s.add_argument('--depth', type=int, default=1)
    s = sub.add_parser('related', help='pages around a page: linked, children, siblings, shared labels, mentions')
    s.add_argument('target'); s.add_argument('--focus', default=''); s.add_argument('--limit', type=int, default=25)
    sub.add_parser('refresh', help='update saved pages that changed and delete ones you can no longer open')
    s = sub.add_parser('clear', help='delete the saved pages (for you, not the agent)')
    s.add_argument('--notes', action='store_true', help='delete notes.md too')
    s = sub.add_parser('grep', help='search the saved pages'); s.add_argument('pattern')
    s.add_argument('--max', type=int, default=60)
    a = ap.parse_args(argv)
    try:
        if a.cmd == 'setup': return cmd_setup(a)
        if a.cmd == 'set-token': return cmd_set_token()
        if a.cmd == 'grep': return cmd_grep(a)
        if a.cmd == 'clear': return cmd_clear(a)
        cfg = load_config()
        _token(cfg)                                # once, before any parallel request
        {'check': lambda: cmd_check(cfg), 'search': lambda: cmd_search(cfg, a), 'get': lambda: cmd_get(cfg, a),
         'children': lambda: cmd_children(cfg, a), 'related': lambda: cmd_related(cfg, a),
         'refresh': lambda: cmd_refresh(cfg, a)}[a.cmd]()
    except ApiError as e:
        die(str(e))

if __name__ == '__main__':
    main()

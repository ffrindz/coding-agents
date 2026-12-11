"""Saved run files, the journal and resume, the run log, problem reports and statistics."""
import argparse, difflib, hashlib, json, os, re, shlex, shutil, signal, subprocess, sys, time, uuid
from .state import *
from .criteria import *
from .reports import *
from .repo import *

def save(name, text):
    with open(os.path.join(G.S, name), 'w', encoding='utf-8') as f: f.write(text)
    return os.path.join(G.S, name)

def jwrite(entry):
    """The journal is written as the run goes, so an interrupted or stopped run can be resumed and reported."""
    with open(os.path.join(G.S, 'journal.jsonl'), 'a', encoding='utf-8') as f:
        f.write(json.dumps(entry) + '\n')

def phash(p):
    return hashlib.sha256(p.encode()).hexdigest()[:16]

def credits_in(log):
    return sum(float(x) for x in re.findall(r'AI Credits\s+([\d.]+)', log))

def total_credits():
    return sum(G.usage.values())

def elapsed():
    return G.prev_seconds + (time.monotonic() - G.t0)

def versions():
    out = {}
    for x in G.trace:
        if x[0] == 'task':
            m = re.search(r'\((investigate|implement|review|explain)\s+(v[\d.]+)\)', x[3] or '')
            if m: out.setdefault(m.group(1), m.group(2))
    return out

def outcome(result):
    for pre, o in (('Approved', 'approved'), ('Not approved', 'not approved'), ('Needs answers after', 'not approved'),
                   ('Stopped early', 'not approved'), ('Stopped at', 'stopped by you'), ('Interrupted', 'interrupted')):
        if result.startswith(pre): return o
    return 'stopped (problem)'

def log_path():
    if G.a.no_log: return None
    return G.a.log or os.environ.get('STORY_CTL_LOG') or os.path.expanduser('~/.story-ctl/runs.jsonl')

def dev_id():
    """A random ID for this machine's developer (made once, kept in ~/.story-ctl/dev-id): exports can say
    "developer 3" without saying who. It is not the secret that scrambles names (see export_key)."""
    return _home_file('dev-id', lambda: 'dev-' + os.urandom(3).hex())

def problem_of(result):
    """The kind of mechanical problem that ended a run, or ''."""
    for k, w in (('no valid verdict', 'invalid verdict'), ('changed the working tree', 'read-only agent changed files'),
                 ('failed twice', 'agent step failed twice'), ('no report after changing files', 'no report after partial edits'),
                 ('could not finish round', 'implement could not finish'), ('same changes', 'same changes asked twice')):
        if k in result: return w
    return ''

def run_summary():
    """Per-run detail for the run log, computed from the journal: steps with model, time and credits; stops by kind;
    time waiting for the developer vs time the agents worked."""
    j = load_journal(G.S)
    steps, fails = [], {}
    for e in j:
        if e['type'] == 'fail': fails.setdefault(e['label'], []).append(e)
        elif e['type'] == 'task':
            fails.pop(e['label'], None)         # its failed attempts are already in the task's attempts, time and credits
            steps.append({'label': e['label'], 'agent': e['agent'], 'model': e.get('model') or '', 'seconds': e.get('seconds', 0),
                          'credits': round(e.get('credits', 0), 2), 'attempts': e.get('attempts', 1), 'code': e.get('code', 0)})
    for label, fs in fails.items():             # a step that never produced a report
        steps.append({'label': label, 'agent': fs[-1]['agent'], 'model': fs[-1].get('model') or '', 'failed': True,
                      'seconds': sum(f.get('seconds', 0) for f in fs), 'credits': round(sum(f.get('credits', 0) for f in fs), 2),
                      'attempts': len(fs), 'code': fs[-1].get('code', 0)})
    replies = [e for e in j if e['type'] == 'reply']
    def kind(e):
        w, t = e['where'], e.get('text') or ''
        if w == 'the handoff':
            if re.match(r'\s*change the plan\b', t, re.I): return 'plan changed'
            if is_question(t): return 'question to explain'
            return 'handoff go' if is_go(t) else 'handoff answers'
        if 'review questions' in w: return 'question to explain' if is_question(t) else 'review answers'
        if 'implement could not finish' in w: return 'question to explain' if is_question(t) else 'implement could not finish'
        return 'other'
    stops = {}
    for e in replies: stops[kind(e)] = stops.get(kind(e), 0) + 1
    models = {}
    for x in steps:
        if x['model']: models.setdefault(x['agent'], [])
        if x['model'] and x['model'] not in models[x['agent']]: models[x['agent']].append(x['model'])
    return {'criteria': sum(1 for l in parse_criteria(G.meta.get('story_text', '')).splitlines() if AC_RE.match(l)),
            'steps': steps, 'stops': stops, 'models': models,
            'fallback': any('→' in x['model'] for x in steps),
            'agent_minutes': round(sum(x['seconds'] for x in steps) / 60, 1),
            'wait_minutes': round(sum(e.get('waited', 0) for e in replies) / 60, 1),
            'retries': sum(x['attempts'] - 1 for x in steps)}

def write_log(result):
    p = log_path()
    if not p: return
    os.makedirs(os.path.dirname(os.path.abspath(p)), exist_ok=True)
    e = {'run': os.path.abspath(G.S), 'version': VERSION, 'started': G.meta.get('started'), 'ended': time.strftime('%Y-%m-%d %H:%M'),
         'repo': os.path.basename(G.ROOT), 'story': G.meta.get('story_name'), 'result': result.split('\n')[0][:200],
         'outcome': outcome(result), 'problem': problem_of(result), 'rounds': len(G.cur['verdicts']),
         'verdicts': [(re.match(r'(Approve|Request changes|Needs answers)', v) or re.match(r'(\S+)', v)).group(1)
                      if not v.startswith('invalid') else 'invalid' for v in G.cur['verdicts']],
         'replies': sum(1 for x in G.trace if x[0] == 'user'), 'credits': {k: round(v, 2) for k, v in G.usage.items()},
         'credits_total': round(total_credits(), 2), 'minutes': round(elapsed() / 60, 1), 'agents': versions(),
         'resumed': G.meta.get('resumed', 0), 'dev': dev_id(), 'uid': G.meta.get('uid')}
    try: e.update(run_summary())
    except Exception as x: e['summary_error'] = repr(x)[:200]      # the log line is still written
    with open(p, 'a', encoding='utf-8') as f:
        f.write(json.dumps(e) + '\n')

def replay_next(kind):
    """During --resume: the next saved entry of this kind, or None once the saved run is used up."""
    while G.replay_i < len(G.replay) and G.replay[G.replay_i]['type'] in ('start', 'session', 'pause', 'fail'):
        if G.replay[G.replay_i]['type'] == 'start':
            G.step += 1                         # every attempt, finished or not, used one step number (its saved files)
        G.replay_i += 1
    if G.replay_i >= len(G.replay): return None
    e = G.replay[G.replay_i]
    if e['type'] != kind:
        sys.exit(f'Cannot resume: the saved run has a {e["type"]} where this run expects a {kind}. Start a new run.')
    G.replay_i += 1
    return e

def resolve_run(x):
    if x != 'last': return x
    d = runs_dir()
    runs = sorted((p for p in (os.path.join(d, n) for n in (os.listdir(d) if os.path.isdir(d) else []))
                   if os.path.exists(os.path.join(p, 'meta.json'))), key=os.path.getmtime)
    if not runs: sys.exit(f'No saved runs in {d}.')
    return runs[-1]

def load_journal(d):
    """The journal's entries. A last line cut off by a kill is dropped (that entry never finished); a damaged
    line anywhere else stops with a message instead of guessing."""
    p = os.path.join(d, 'journal.jsonl')
    if not os.path.exists(p): return []
    lines = open(p, encoding='utf-8', errors='replace').read().split('\n')
    out = []
    for i, l in enumerate(lines):
        if not l.strip(): continue
        try: out.append(json.loads(l))
        except ValueError:
            if any(x.strip() for x in lines[i + 1:]):
                sys.exit(f'The journal of {d} is damaged at line {i + 1}; the run cannot be resumed safely. Start a new run.')
    return out

def prepare_resume(d):
    """Cut the saved journal back to the point where the run can go on. Returns (entries, interrupted step)."""
    j = load_journal(d)
    ends = [i for i, e in enumerate(j) if e['type'] == 'end']
    if ends:
        e = j[ends[-1]]
        if not e['resumable']:
            sys.exit(f'This run already ended ({e["result"].splitlines()[0]}); there is nothing to resume. Start a new run.')
        cut = ends[-1]
        if e['by_reply']:
            cut = max(i for i in range(cut) if j[i]['type'] == 'reply')
        j = j[:cut] + [x for x in j[cut:] if x['type'] == 'session']
    last_done = max([i for i, e in enumerate(j) if e['type'] in ('task', 'reply')] or [-1])
    # killed mid-step: a step started after the last finished one and never failed or finished. An end written later
    # (a stop at the "retry or stop" question, or set aside) does not make its partial edits safe to run over.
    tail = j[last_done + 1:]
    si = [i for i, e in enumerate(tail) if e['type'] == 'start']
    interrupted = tail[si[-1]] if si and not any(e['type'] == 'fail' for e in tail[si[-1] + 1:]) else None
    tmp = os.path.join(d, 'journal.jsonl.tmp')
    with open(tmp, 'w', encoding='utf-8') as f:
        for e in j: f.write(json.dumps(e) + '\n')
        f.flush(); os.fsync(f.fileno())
    shutil.copyfile(os.path.join(d, 'journal.jsonl'), os.path.join(d, 'journal.prev.jsonl'))
    os.replace(tmp, os.path.join(d, 'journal.jsonl'))
    return j, interrupted

def report(d):
    m = json.load(open(os.path.join(d, 'meta.json'), encoding='utf-8')); j = load_journal(d)
    tasks = [e for e in j if e['type'] == 'task']
    vers = {}
    for t in tasks:
        v = re.search(r'\((investigate|implement|review|explain)\s+(v[\d.]+)\)', t['result'])
        if v: vers.setdefault(v.group(1), v.group(2))
    ends = [e for e in j if e['type'] == 'end']
    cr = sum(t['credits'] for t in tasks)
    L = ['# Problem report (story-ctl)', '',
         'Before sharing: replace system, service, field and people names with neutral ones (for example "Orders service",',
         '"field A"), but keep the shape: the wording of the criteria, your replies and the verdict lines. Then fill in the',
         'last three lines.', '', '```text',
         f'Agent and version:   ' + ', '.join(f'{k} {v}' for k, v in vers.items()) + f' (story-ctl v{m.get("version")})',
         'Model / effort:      (only if you changed the model lines in the agent files)',
         'Where:               Copilot CLI (story-ctl)',
         f'Result:              {ends[-1]["result"].splitlines()[0] if ends else "interrupted (no result)"}',
         f'Credits:             {cr:.0f} over {len(tasks)} agent runs', '',
         'Story shape (criteria as given):'] + ['  ' + l for l in parse_criteria(m['story_text']).splitlines()]
    L += ['', 'What the agents showed at each stop, and what you replied:']
    k = 0
    for e in j:
        if e['type'] == 'task':
            if e['label'] == 'explain-question':
                L.append(f'    explain answered: {re.sub(chr(10) + "+", " ", e["result"])[:300]}')
        if e['type'] == 'reply':
            k += 1
            asked = re.sub(r'\s+', ' ', e.get('asked') or '').strip() or '(none listed)'
            L.append(f'  Stop {k} ({e["where"]}): questions asked: {asked}')
            L.append(f'    you replied: {e["text"] or "(nothing)"}' + (f' [{e["failed"]}]' if e.get('failed') else ''))
    L += ['', "Each round's review:"]
    rn = 0
    for t in tasks:
        if t['label'].startswith('review-r'):
            rn += 1
            ed = field(t['result'], 'Edit')
            items = len([l for l in ed.splitlines() if re.match(r'\s*([-*]|\d+[.)])\s', l)]) or (0 if re.match(r'^(none|n/a)?\s*$', ed, re.I) else 1)
            L.append(f'  Round {rn}: {verdict_line(t["result"])}   Edit items: {items}')
    L += ['', 'What went wrong:', 'What you expected:', 'Did the code end up correct?   yes | no | not checked', '```']
    out = os.path.join(d, 'problem-report.md')
    with open(out, 'w', encoding='utf-8') as f: f.write('\n'.join(L) + '\n')
    print(f'Problem report: {out}\nIt contains your story text and replies: replace names before sharing it.')

def _home_file(name, make):
    d = os.environ.get('STORY_CTL_HOME') or os.path.expanduser('~/.story-ctl')
    p = os.path.join(d, name)
    try: return open(p, encoding='utf-8').read().strip()
    except OSError: pass
    v = make()
    try:
        os.makedirs(d, exist_ok=True); open(p, 'w', encoding='utf-8').write(v + '\n')
    except OSError: pass
    return v

def export_key():
    """A random secret kept on this machine (~/.story-ctl/export-key) and never exported: it scrambles names and run
    IDs in exports, so they cannot be guessed back from the file."""
    return _home_file('export-key', lambda: os.urandom(16).hex())

def run_id(run_path):
    return hashlib.sha256(f'{export_key()}:{run_path}'.encode()).hexdigest()[:12] if run_path else None

STEP_FIELDS = ('agent', 'model', 'seconds', 'credits', 'attempts', 'code', 'failed')
KNOWN_AGENTS = ('investigate', 'implement', 'review', 'explain')

def read_runs(paths):
    """Runs from run logs and exports: one per run and developer; for a run seen several times (resumed, or in both
    a log and its export) the line that ended last wins. A run is known by the random ID it got when it started
    (uid), so a log line and its export match on any machine; older lines without one fall back to their folder."""
    runs = {}
    here = os.path.abspath(log_path()) if log_path() else None
    for p in paths:
        mine = here and os.path.abspath(p) == here
        for l in open(p, encoding='utf-8', errors='replace'):
            try: e = json.loads(l)
            except ValueError: continue
            if not isinstance(e, dict) or 'outcome' not in e: continue
            if not e.get('dev'): e['dev'] = dev_id() if mine else 'file ' + os.path.abspath(p)
            if 'problem' not in e and e.get('result'): e['problem'] = problem_of(e['result'])     # older log lines
            rid = e.get('uid') or e.get('id') or (run_id(e['run']) if e.get('run') else json.dumps(e, sort_keys=True))
            e['id'] = rid
            k = (e['dev'], rid)
            order = (e.get('ended') or e.get('date') or '', e.get('resumed', 0))
            if k not in runs or order >= runs[k][0]: runs[k] = (order, e)
    return [e for _, e in runs.values()]

def export(path, names=False):
    """A shareable copy of this machine's run log: no story text, replies, code, paths or result wording ever;
    repository, story and custom agent names replaced by codes unless names=True. Codes use a secret that stays here."""
    p = log_path()
    if not p or not os.path.exists(p): sys.exit('No run log yet.')
    if os.path.abspath(path) == os.path.abspath(p): sys.exit('That is your run log itself; choose another file name for the export.')
    key = export_key()
    code = lambda kind, v: (v if names else f'{kind}-' + hashlib.sha256(f'{key}:{kind}:{v}'.encode()).hexdigest()[:8]) if v else None
    ag = lambda a: a if (names or a in KNOWN_AGENTS) else code('agent', a)
    keep = ('version', 'outcome', 'problem', 'rounds', 'verdicts', 'replies', 'credits_total', 'minutes', 'resumed', 'criteria',
            'stops', 'fallback', 'agent_minutes', 'wait_minutes', 'retries', 'ended')
    rs = read_runs([p]); out = []
    for e in sorted(rs, key=lambda e: e.get('ended') or ''):
        x = {k: e[k] for k in keep if k in e}
        x.update(id=e['id'], dev=e['dev'], date=(e.get('ended') or '')[:10], repo=code('repo', e.get('repo')), story=code('story', e.get('story')),
                 credits={ag(k): v for k, v in (e.get('credits') or {}).items()},
                 agents={ag(k): v for k, v in (e.get('agents') or {}).items()},
                 models={ag(k): v for k, v in (e.get('models') or {}).items()})
        if 'steps' in e:
            x['steps'] = [{k: (ag(st[k]) if k == 'agent' else st[k]) for k in STEP_FIELDS if k in st}
                          | {'step': ag(re.sub(r'-r\d.*$', '', st.get('label', '')))} for st in e['steps']]
        out.append(x)
    try: f = open(path, 'x', encoding='utf-8')  # created only if it does not exist yet, in one step
    except FileExistsError: sys.exit(f'{path} already exists; delete it or choose another name (an export never overwrites a file).')
    with f:
        for x in out: f.write(json.dumps(x) + '\n')
    print(f'{len(out)} runs written to {path}: no story text, replies, code or file paths; '
          + ('repository and story names included.' if names else 'repository, story and custom agent names replaced by codes.'))

def stats(files=None):
    """Summarise this machine's run log, or several developers' exports together (files)."""
    paths = files or ([log_path()] if log_path() else [])
    missing = [p for p in paths if not (p and os.path.exists(p))]
    if files and missing: sys.exit('Not found: ' + ', '.join(missing))
    paths = [p for p in paths if p and os.path.exists(p)]
    if not paths: sys.exit('No run log yet.')
    rs = read_runs(paths)
    if not rs: sys.exit('No runs in the log.')
    avg = lambda xs: sum(xs) / len(xs) if xs else 0
    def block(title, rs):
        n = len(rs); by = {}
        for e in rs: by[e['outcome']] = by.get(e['outcome'], 0) + 1
        ap_ = [e for e in rs if e['outcome'] == 'approved']
        per = {}
        for e in rs:
            for k, v in (e.get('credits') or {}).items(): per.setdefault(k, []).append(v)
        print(f'{title}: {n} runs')
        print('  outcomes: ' + ', '.join(f'{k} {v}' for k, v in sorted(by.items(), key=lambda x: -x[1])))
        if ap_:
            print(f'  approved: {len(ap_)} of {n}; in round 1: {sum(1 for e in ap_ if e["rounds"] == 1)}; average rounds {avg([e["rounds"] for e in ap_]):.1f}')
        print(f'  credits per run: average {avg([e["credits_total"] for e in rs]):.0f} (' + ', '.join(f'{k} {avg(v):.0f}' for k, v in per.items()) + ')')
        line = f'  minutes per run: average {avg([e["minutes"] for e in rs]):.0f}; replies per run: {avg([e["replies"] for e in rs]):.1f}'
        w = [e for e in rs if 'wait_minutes' in e]
        if w: line += f'; agents working {avg([e["agent_minutes"] for e in w]):.0f} min, waiting for the developer {avg([e["wait_minutes"] for e in w]):.0f} min'
        print(line)
        probs = {}
        for e in rs:
            if e.get('problem'): probs[e['problem']] = probs.get(e['problem'], 0) + 1
        if probs: print('  problems: ' + ', '.join(f'{k} {v}' for k, v in sorted(probs.items(), key=lambda x: -x[1])))
        stops = {}
        for e in rs:
            for k, v in (e.get('stops') or {}).items(): stops[k] = stops.get(k, 0) + v
        if stops: print('  stops: ' + ', '.join(f'{k} {v}' for k, v in sorted(stops.items(), key=lambda x: -x[1])))
        models = {}
        for e in rs:
            for st in e.get('steps') or []:
                if st.get('model'): models[(st['agent'], st['model'])] = models.get((st['agent'], st['model']), 0) + 1
        if models: print('  models: ' + '; '.join(f'{a} {m} ×{c}' for (a, m), c in sorted(models.items())))
        fb = sum(1 for e in rs if e.get('fallback'))
        if fb: print(f'  runs where a step fell back to another model: {fb}')
    devs = sorted({e['dev'] for e in rs})
    print(f'{len(rs)} runs from {len(paths)} file(s)' + (f', {len(devs)} developers' if len(devs) > 1 else ''))
    if any(d.startswith('file ') for d in devs):
        print('  (some lines come from older run logs without a developer ID: they are grouped by file. '
              'Exports made with --export always carry the ID.)')
    block('All runs', rs)
    if len(devs) > 1:
        for i, d in enumerate(devs, 1): block(f'Developer {i} ({d})', [e for e in rs if e['dev'] == d])
    vers = {}
    for e in rs:
        k = ', '.join(f'{a} {v}' for a, v in sorted((e.get('agents') or {}).items())) or 'unknown'
        vers.setdefault(k, []).append(e)
    if len(vers) > 1:
        print('By agent versions:')
        for k, es in sorted(vers.items()):
            ap_ = [e for e in es if e['outcome'] == 'approved']
            rounds = f'average rounds {avg([e["rounds"] for e in ap_]):.1f}' if ap_ else 'no approved runs'
            print(f'  {k}: {len(es)} runs, approved {len(ap_)}, {rounds}, credits {avg([e["credits_total"] for e in es]):.0f}')
    if not files:
        print('  last runs:')
        for e in sorted(rs, key=lambda e: e.get('ended') or '')[-10:]:
            print(f'    {e.get("ended")}  {(e.get("repo") or ""):<18.18} {(e.get("story") or ""):<22.22} {e["outcome"]:<16} rounds {e["rounds"]}  {e["credits_total"]:.0f} cr')

__all__ = [n for n in dir() if not n.startswith('__')]

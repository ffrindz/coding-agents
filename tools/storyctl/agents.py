"""Running one agent, stops and replies, and ending a run."""
import argparse, difflib, hashlib, json, os, re, shlex, shutil, signal, subprocess, sys, time, uuid
from .state import *
from .criteria import *
from .reports import *
from .repo import *
from .journal import *
from .activity import *
from .progress import *
from .notify import *

ROLES = ('investigate', 'implement', 'review', 'explain')

def effort_problem():
    """Why a STORY_CTL_EFFORT_<ROLE> setting is not usable, or ''."""
    for role in ROLES:
        lvl = os.environ.get(f'STORY_CTL_EFFORT_{role.upper()}', '').strip().lower()
        if lvl and lvl != 'default' and lvl not in EFFORT_LEVELS:
            return f'STORY_CTL_EFFORT_{role.upper()}={lvl} is not an effort level: use one of {", ".join(EFFORT_LEVELS)} or default.'
    return ''

def efforts(roles):
    """Reasoning effort per agent name, from roles {'implement': name, ...}: implement and review at high,
    the others at the model's default. STORY_CTL_EFFORT_<ROLE>=<level> or =default overrides one role."""
    if effort_problem(): sys.exit(effort_problem())
    out, role_of = {}, {}
    for role, name in roles.items():
        lvl = os.environ.get(f'STORY_CTL_EFFORT_{role.upper()}', '').strip().lower() or EFFORT_DEFAULT.get(role, 'default')
        lvl = None if lvl == 'default' else lvl
        if name in role_of:
            print(f'[story-ctl] {name} is both {role_of[name]} and {role}; it runs at the {role_of[name]} effort '
                  f'({out.get(name) or "default"})', file=sys.stderr)
            continue
        role_of.setdefault(name, role)
        if lvl: out[name] = lvl
    return out

# the longest command line the system accepts: Windows 32,767 characters for the whole line (CreateProcess);
# Linux 131,072 bytes for one argument (MAX_ARG_STRLEN). A little room is kept for the rest of the command.
CMD_LIMIT = 32000 if os.name == 'nt' else 120000

def stop_requested():
    """True when the chat asked this run to stop (its `stop` writes stop.request into the run folder). On Windows a
    signal cannot reach the worker, which runs without a console, so the worker checks for this file instead."""
    return bool(G.S) and os.path.exists(os.path.join(G.S, 'stop.request'))

def cmd_length(cmd, nt=os.name == 'nt'):
    # Windows counts the line in UTF-16 code units, so a character outside the Basic Multilingual Plane (an emoji) counts twice
    if nt: return len(subprocess.list2cmdline(cmd).encode('utf-16-le')) // 2
    return max(len(x.encode('utf-8')) for x in cmd)

GROUP_KW = {'creationflags': 0x00000200} if os.name == 'nt' else {'start_new_session': True}   # CREATE_NEW_PROCESS_GROUP

def kill_tree(p):
    """Stop an agent and everything it started (a build, a test JVM, a dev server), not only the agent process."""
    if os.name == 'nt':
        r = subprocess.run(['taskkill', '/T', '/F', '/PID', str(p.pid)], capture_output=True, text=True, errors='replace')
        if r.returncode not in (0, 128):     # 128: the process had already ended
            print(f'[story-ctl] could not stop every process the agent started (taskkill exit {r.returncode}: '
                  f'{(r.stdout + r.stderr).strip()[:200]}); check Task Manager for java, node or copilot processes', file=sys.stderr)
    else:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try: os.killpg(p.pid, sig)
            except OSError: break
            try: p.wait(timeout=5); break
            except subprocess.TimeoutExpired: pass
        try: os.killpg(p.pid, signal.SIGKILL)          # children that outlived the agent itself
        except OSError: pass
    try: p.kill()
    except OSError: pass
    p.wait()

def npm_entry(wrapper):
    """[node, script] for an npm wrapper (copilot.cmd from `npm install -g`), or None. The wrapper runs
    "%dp0%\\node_modules\\...\\<entry>.js" with node.exe beside it or node on PATH; starting that directly avoids cmd.exe,
    which mangles a prompt's quotes, %, ^ and newlines and cuts the command line at 8191 characters."""
    try:
        with open(wrapper, encoding='utf-8', errors='replace') as f: text = f.read()
    except OSError: return None
    m = re.search(r'"%~?dp0%?\\?([^"%]+\.(?:c|m)?js)"', text, re.I)
    if not m: return None
    here = os.path.dirname(os.path.abspath(wrapper))
    script = os.path.normpath(os.path.join(here, m.group(1).replace('\\', os.sep).lstrip(os.sep)))
    node = os.path.join(here, 'node.exe')
    node = node if os.path.isfile(node) else shutil.which('node')
    return [node, script] if node and os.path.isfile(script) else None

_COPILOT = []
def copilot_exe():
    """The command that starts the Copilot CLI without a shell, with full paths: on Windows copilot.exe (the standalone
    CLI) or, for an npm install, node and the package's entry script read from copilot.cmd; elsewhere copilot on PATH.
    A full path matters on Windows, where a bare name is looked up in the current folder (the repository being worked
    on) before PATH. When nothing is found it stays "copilot", and --copilot-path says so."""
    if not _COPILOT:
        found = None
        if os.name == 'nt':
            exe = shutil.which('copilot.exe')
            found = [os.path.abspath(exe)] if exe else None
            for name in ('copilot.cmd', 'copilot.bat'):
                if found: break
                w = shutil.which(name)
                found = npm_entry(w) if w else None
        else:
            exe = shutil.which('copilot')
            found = [os.path.abspath(exe)] if exe else None
        _COPILOT[:] = found or ['copilot']
    return list(_COPILOT)

def copilot_path():
    """--copilot-path: how story-ctl will start the Copilot CLI, and whether it starts (for the installers). Returns the
    process exit code: 0 when copilot --version succeeds, else 1."""
    cmd = copilot_exe()
    if cmd == ['copilot']:
        print('copilot not found: no ' + ('copilot.exe, or npm copilot.cmd with its script,' if os.name == 'nt' else 'copilot')
              + ' on PATH'); return 1
    try:
        r = subprocess.run(cmd + ['--version'], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f'copilot does not start: {" ".join(cmd)} ({e})'); return 1
    out = (r.stdout + r.stderr).strip().splitlines()
    if r.returncode != 0:
        print(f'copilot does not start: {" ".join(cmd)} exited with {r.returncode} ({(out or [""])[0][:200]})'); return 1
    print(f'{(out or [""])[0]} ({" ".join(cmd)})')
    return 0

def copilot_cmd(agent, prompt, sid, deny):
    cmd = copilot_exe() + ['--agent', agent, '-p', prompt, '--allow-all-tools', '--session-id', sid]
    if G.effort.get(agent): cmd += ['--reasoning-effort', G.effort[agent]]
    for d in deny: cmd += ['--deny-tool', d]
    return cmd + ['--max-ai-credits', str(G.a.cap), '--disable-client-telemetry']

def run_agent(agent, prompt, label, read_only):
    """One fresh copilot session; returns (final message, exit code). Retries once when nothing came back,
    unless the working tree changed during the failed attempt."""
    saved = replay_next('task')
    if saved is not None:
        if saved['agent'] != agent or saved['label'] != label or saved['phash'] != phash(prompt):
            sys.exit(f'Cannot resume: the saved {saved["label"]} step does not match this run ({label}). Start a new run.')
        G.usage[agent] = G.usage.get(agent, 0) + saved['credits']
        G.trace.append(['task', agent, prompt, saved['result'], [], saved['code']])
        print(f'[story-ctl] resumed: {label} (saved result)')
        return saved['result'], saved['code']
    if G.pending and G.pending['label'] == label and not G.pending['read_only']:
        r = ask(f'{agent} ({label}) was interrupted while it was running, so it may have left partial edits. Files changed '
                f'now:\n{changed_files()}\n\nReply "retry" to run that step again over the current files, or "stop".',
                'resume', 'the resume of an interrupted step', record=False)
        if not re.fullmatch(r'\s*(retry|go|resume|continue)\.?\s*', r, re.I):
            stop_with(f'Stopped at the resume of an interrupted step (reply was not "retry")', resumable=True)
    G.pending = None
    deny = READ_ONLY_DENY if read_only else WRITE_DENY
    if not G.a.fake:
        n = cmd_length(copilot_cmd(agent, prompt, 'x' * 36, deny))
        if n > CMD_LIMIT:
            save(f'{G.step + 1:02d}-{label}.prompt.md', prompt)
            stop_with(f'Stopped — the {label} prompt is too long to pass to the Copilot CLI ({n} characters on the command '
                      f'line; this system allows about {CMD_LIMIT}). Long answers and reports are carried into every later '
                      f'prompt: start a new run with shorter answers. The prompt is saved in {G.S}.')
    spent, t_start = 0.0, time.monotonic()
    for attempt in (1, 2):
        if stop_requested(): raise KeyboardInterrupt     # the chat's stop came between two steps
        a_start = time.monotonic()
        G.LIVE = {'label': label, 'agent': agent, 'since': time.time(), 'acts': []}
        set_status('running', step=label, agent=agent)
        G.step += 1
        pf = save(f'{G.step:02d}-{label}.prompt.md', prompt)
        before = snapshot()
        final, tools, code, cr = '', [], 0, 0.0
        jwrite({'type': 'start', 'agent': agent, 'label': label, 'read_only': read_only, 'effort': G.effort.get(agent)})
        if G.a.fake:
            k = G.fake_count[agent] = G.fake_count.get(agent, 0) + 1
            base = os.path.join(os.path.abspath(G.a.fake), f'{agent}-{k}')
            if os.path.exists(base + '.events'):
                G.LIVE['act'] = Activity(base + '.events'); G.LIVE['acts'] = G.LIVE['act'].read(); set_status('running', step=label, agent=agent)
            if os.path.exists(base + '.sh'):
                p = subprocess.Popen(['sh', base + '.sh'], cwd=G.ROOT, **GROUP_KW)
                try:
                    while True:
                        try: p.wait(timeout=0.2); break
                        except subprocess.TimeoutExpired: pass
                        if stop_requested(): raise KeyboardInterrupt
                except BaseException:
                    kill_tree(p); raise
            if os.path.exists(base + '.exit'):
                code = int(open(base + '.exit', encoding='utf-8').read().strip() or 0)
            if os.path.exists(base + '.credits'):
                cr = float(open(base + '.credits', encoding='utf-8').read().strip() or 0)
            final = open(base + '.md', encoding='utf-8').read().strip() if os.path.exists(base + '.md') else ''
            if not final: print(f'[story-ctl] fake: no {base}.md', file=sys.stderr)
        else:
            sid = str(uuid.uuid4())
            cmd = copilot_cmd(agent, prompt, sid, deny)
            ev = session_log(sid)
            act = Activity(ev); G.LIVE['acts'] = act.acts; G.LIVE['act'] = act
            lf = os.path.join(G.S, f'{G.step:02d}-{label}.stdout.txt')
            with open(lf, 'w', encoding='utf-8') as out_f:
                try: p = subprocess.Popen(cmd, stdout=out_f, stderr=subprocess.STDOUT, cwd=G.ROOT, **GROUP_KW)
                except OSError as e:            # copilot missing, or the system refused the command line
                    jwrite({'type': 'fail', 'agent': agent, 'label': label, 'code': -1, 'credits': 0, 'seconds': 0, 'model': ''})
                    stop_with(f'Stopped — the Copilot CLI could not be started for {label}: {e}. Check that `copilot` runs '
                              f'in this terminal, then resume with --resume {G.S}', resumable=True)
                try:
                    seen, tick, warned = -1, 0, False
                    while True:
                        try: p.wait(timeout=2); break
                        except subprocess.TimeoutExpired: pass
                        if stop_requested(): raise KeyboardInterrupt
                        tick += 1
                        try:                            # the live view is best effort: it never stops the agent
                            act.read()
                            if act.rev != seen or tick % 5 == 0:
                                seen = act.rev; set_status('running', step=label, agent=agent)
                        except (Exception, SystemExit) as e:
                            if not warned: print(f'[story-ctl] live view not updated: {e!r}', file=sys.stderr); warned = True
                except BaseException:
                    kill_tree(p); raise
            code = p.returncode
            log = open(lf, encoding='utf-8', errors='replace').read()
            cr = credits_in(log)
            try: act.read()
            except Exception: pass
            ev = ev if os.path.exists(ev) else None
            if not ev:
                old_sid = (re.findall(r'resume=([0-9a-f-]+)', log) or [None])[-1]
                ev = session_log(old_sid) if old_sid else None
            if ev and os.path.exists(ev):
                for l in open(ev, encoding='utf-8', errors='replace'):
                    try: e = json.loads(l)
                    except ValueError: continue
                    d = e.get('data') or {}
                    if e.get('type') == 'assistant.message' and d.get('content'):
                        final = d['content']
                    if e.get('type') == 'tool.execution_start':
                        tools.append(d.get('toolName'))
            final = re.sub(r'\n*\[cost:[^\]]*\]\s*$', '', final).strip()
        spent += cr; G.usage[agent] = G.usage.get(agent, 0) + cr
        after = snapshot()
        touched = before is not None and after != before
        G.trace.append(['task', agent, prompt, final, tools, code])
        actf, mdesc = None, model_desc(G.LIVE.get('act')) if G.LIVE else ''
        if G.LIVE and G.LIVE['acts']:
            actf = f'{G.step:02d}-{label}.activity.md'
            save(actf, f'# What {agent} did ({step_name(label)})\n\n' + (f'Model: {mdesc}\n\n' if mdesc else '') + '```text\n' + '\n'.join(activity_lines(G.LIVE['acts'], short=False)) + '\n```\n')
        G.LIVE = None
        if final and read_only and code:        # never route on (or approve from) a process that failed
            save(f'{G.step:02d}-{label}.failed.md', final)
            print(f'\n[story-ctl] {agent} exited with code {code}, so its report is not used (attempt {attempt}); '
                  f'see {G.step:02d}-{label}.failed.md', file=sys.stderr)
            final = ''
        if not final:                           # a failed attempt still counts in the statistics
            jwrite({'type': 'fail', 'agent': agent, 'label': label, 'code': code, 'credits': round(cr, 2),
                    'seconds': round(time.monotonic() - a_start), 'model': mdesc})
        if final:
            save(f'{G.step:02d}-{label}.result.md', final)
            jwrite({'type': 'task', 'agent': agent, 'label': label, 'phash': phash(prompt), 'result': final, 'code': code,
                    'credits': spent, 'attempts': attempt, 'seconds': round(time.monotonic() - t_start),
                    'file': f'{G.step:02d}-{label}.result.md', 'activity': actf, 'model': mdesc})
        if read_only and touched:
            stop_with(f'Stopped — the {agent} step changed the working tree, but it must not edit. Nothing was '
                      f'reverted; check these files:\n{changed_files()}')
        if final:
            if code: print(f'[story-ctl] {agent} exited with code {code}', file=sys.stderr)
            return final, code
        if touched:
            stop_with(f'Stopped — the {agent} step returned no report after changing files, so it was not retried '
                      f'over the partial edits. Nothing was reverted; its output is in {G.S}. Changed files:\n{changed_files()}')
        print(f'\n[story-ctl] {agent} returned no usable report (attempt {attempt}, exit code {code}); see {pf}', file=sys.stderr)
    stop_with(f'Stopped — the {agent} step failed twice; its output is in {G.S}. When the service is back, resume with '
              f'--resume {G.S}', resumable=True)

def ask(text, n, where, asked='', record=True):
    """Show a stop and get the developer's reply. An empty reply, end of input, "stop" or a failed reply
    command ends the run here (it can be resumed at this stop later). In chat mode (--step) the run pauses
    here instead, and the next chat message resumes it with --reply-file."""
    if record:
        saved = replay_next('reply')
        if saved is not None:
            G.trace.append(['reply', text]); G.trace.append(['user', saved['text']])
            print(f'[story-ctl] resumed: your reply at {where} (saved)')
            return saved['text']
    text = text + f'\n\n(so far: {total_credits():.0f} credits, {elapsed() / 60:.0f} min)'
    shown = re.sub(r'\]\((?!https?:|/|#|mailto:)([^)\s]+)\)', lambda m: f']({G.ROOT}/{m.group(1)})', text)
    stop_file = save(f'stop-{n}.md', shown)
    failed = ''; shown_at = time.time()
    moved = repo_moved(where) if G.reply_text is not None else ''
    if moved:                                   # do not act on a reply given for a repository that has changed since
        G.reply_text = None
        text = (f'**Your reply was not used:** {moved} since this stop opened. Check that this is what you want, then reply '
                'again (go, your answers, or stop) to continue on the repository as it is now.\n\n---\n\n' + text)
        shown = re.sub(r'\]\((?!https?:|/|#|mailto:)([^)\s]+)\)', lambda m: f']({G.ROOT}/{m.group(1)})', text)
        stop_file = save(f'stop-{n}.md', shown)
    if G.reply_text is not None:                  # chat mode: the developer's message, captured by the hook
        r, G.reply_text = G.reply_text, None
        pauses = [e for e in load_journal(G.S) if e['type'] == 'pause' and e['where'] == where and e.get('ts')]
        if pauses: shown_at = pauses[-1]['ts']    # the stop opened in an earlier process; the developer replied now
        print(f'[story-ctl] your reply at {where} (from the chat)')
    elif G.a.step:                                # chat mode: pause; the next chat message resumes the run
        jwrite({'type': 'session', 'seconds': round(time.monotonic() - G.t0)})
        jwrite({'type': 'pause', 'where': where, 'ts': time.time(), **repo_state()})
        set_status('paused', where=where, stop_file=stop_file)
        open_in_editor(stop_file); notify(stop_note(where))
        print(f'[story-ctl] paused at {where}: {stop_file}')
        sys.exit(10)
    else:
        print('\n' + '=' * 78 + '\n' + text + '\n' + '=' * 78)
        print(f'[story-ctl] this stop is also in {stop_file} (Markdown preview: Cmd+Shift+V; links open the code)')
        if G.a.reply_cmd:
            p = subprocess.run(G.a.reply_cmd.format(stop_file=stop_file, n=n), shell=True, capture_output=True, text=True)
            r = p.stdout.strip()
            if p.returncode: failed = f'the reply command exited with code {p.returncode}'
            print(f'[reply] {r}')
        else:
            open_in_editor(stop_file); notify(stop_note(where).replace('in the chat', 'in the terminal'))
            print('Your reply (empty line to finish; "stop" to end the run):')
            lines = []
            for l in sys.stdin:
                if not l.strip() and lines: break
                lines.append(l.rstrip('\n'))
            r = '\n'.join(lines).strip()
    G.trace.append(['reply', text]); G.trace.append(['user', r]); save(f'reply-{n}.md', r)
    if record:
        jwrite({'type': 'reply', 'where': where, 'asked': asked, 'text': r, 'failed': failed,
                'waited': round(time.time() - shown_at)})
    if record and (failed or is_stop(r)):
        why = failed or ('no reply' if not r.strip() else 'you')
        stop_with(f'Stopped at {where} ({why}); nothing further was changed. To continue from this stop later: '
                  + ('reply resume in the chat' if G.a.step else f'--resume {G.S}'), resumable=True, by_reply=True)
    return r

def repo_moved(where):
    """What changed in the repository since the run paused at this stop: a branch switch or a new commit."""
    pauses = [e for e in load_journal(G.S) if e['type'] == 'pause' and e['where'] == where]
    if not pauses or 'head' not in pauses[-1]: return ''
    was, now = pauses[-1], repo_state()
    if was['branch'] != now['branch']: return f"the branch changed from {was['branch']} to {now['branch']}"
    if was['head'] != now['head']: return f"{now['branch']} moved from commit {was['head'][:9]} to {now['head'][:9]}"
    return ''

def answers_block():
    if not G.answers: return ''
    return ('\n\nAnswers from the user (verbatim; a later answer replaces an earlier one on the same point):\n'
            + '\n'.join(f'{lab}:\n{txt}' for lab, txt in G.answers))

def answer_question(q, context, what):
    ans, _ = run_agent(G.a.explain_agent, f'A developer reviewing this {what} asks (verbatim): {q}\n\nAnswer the question from the code and the {what} below. Do not change anything, and do not plan new work.\n\n{what.capitalize()}:\n{context}', 'explain-question', True)
    return ans

def stop_with(result, resumable=False, by_reply=False):
    impl, rev, rounds = G.cur['impl'], G.cur['rev'], G.cur['verdicts']
    by = ', '.join(f'{k} {v:.0f}' for k, v in G.usage.items())
    rep = [f'# Story (story-ctl v{VERSION})', f'- **Result:** {result}',
           f'- **Rounds:** {len(rounds)} implement + review rounds; ' + '; '.join(f'round {i+1}: {v}' for i, v in enumerate(rounds)),
           f'- **Credits and time:** {total_credits():.0f} credits ({by or "none"}); {elapsed() / 60:.0f} min']
    if rev:
        rep += ['- **Criteria:**\n' + field(rev, 'Criteria'),
                '- **Open items:**', '  - Findings: ' + (field(rev, 'Findings') or 'none'),
                '  - Questions: ' + (field(rev, 'Questions for the author or analyst') or 'none'),
                '  - Not verified / risks: ' + (field(rev, 'Not verified / risks') or 'none')]
    hq = field(G.cur['handoff'], 'Questions for the analyst') if G.cur['handoff'] else ''
    if hq and not re.match(r'^(none|n/a)\b', hq, re.I):
        rep += ['  - Handoff questions (check that each was answered, or that its assumption is what you want):\n' + hq]
    rep += ['  - Your answers so far:' + (answers_block() or ' none')]
    if impl: rep += ['\n## Last implement report\n', impl]
    if rev: rep += ['\n## Last review\n', rev]
    final = '\n'.join(rep)
    save('final.md', final); G.trace.append(['reply', final])
    with open(os.path.join(G.S, 'trace.json'), 'w', encoding='utf-8') as f: json.dump(G.trace, f)
    jwrite({'type': 'end', 'result': result, 'resumable': resumable, 'by_reply': by_reply})
    jwrite({'type': 'session', 'seconds': round(time.monotonic() - G.t0)})
    write_log(result)
    set_status('ended', result=result, resumable=resumable, final=os.path.join(G.S, 'final.md'))
    if not by_reply:                            # you stopped it yourself: no need to tell you
        open_in_editor(os.path.join(G.S, 'final.md'))
        notify(_short(result.splitlines()[0], 120).rstrip('.') + '. The final report is open in an editor tab.')
    print('\n' + final + f'\n\n[story-ctl] everything is saved in {G.S}; a problem report for this run: --report {G.S}')
    sys.exit(0)

__all__ = [n for n in dir() if not n.startswith('__')]

"""Mutation testing (PIT) of the Java code a round changed, as evidence for review.

After an implement round, PIT makes small changes ("mutants") to the classes the branch changed and runs their tests
against each one. A mutant on a changed line that no test notices shows a line whose behaviour no test checks: review
gets those as evidence instead of judging the tests by reading them. It never edits the project: PIT runs from a
temporary copy of pom.xml (.story-ctl-pit.pom.xml, deleted afterwards) that adds the PIT plugin and its JUnit 5
support and replaces any PIT setup of the project's own, so projects that do not configure PIT work too. Off unless
the run was started with --pit (or STORY_CTL_PIT=1); the choice is saved with the run, so a resume keeps it.
Single-module Maven projects only for now. The result is journaled, so a resumed run gives review the same evidence."""
import argparse, difflib, hashlib, json, os, re, shlex, shutil, signal, subprocess, sys, time, uuid
from .state import *
from .criteria import *
from .reports import *
from .repo import *
from .journal import *
from .activity import *
from .progress import *
from .notify import *

PIT_VERSION = '1.17.4'
PIT_JUNIT5_VERSION = '1.2.3'
PIT_POM = '.story-ctl-pit.pom.xml'
QUIET_BUILD = ['-Dspotless.apply.skip=true', '-Dspotless.check.skip=true', '-Dskip.npm', '-Dskip.installnodenpm',
               '-Dcheckstyle.skip=true', '-Dmodernizer.skip=true']         # no formatter rewrites, no frontend build
NOTICED = {'KILLED', 'TIMED_OUT'}                       # a test failed (or hung) when the line behaved differently
UNCLEAR = {'RUN_ERROR', 'MEMORY_ERROR', 'NOT_STARTED', 'STARTED'}      # PIT could not tell
IGNORED = {'NON_VIABLE'}                                # the mutant could not even load: says nothing about the tests
TOP_TYPE_RE = re.compile(r'^\s*(?:(?:public|protected|private|static|final|abstract|sealed|non-sealed|strictfp)\s+)*(?:class|interface|enum|record|@interface)\s+(\w+)', re.M)

def pit_enabled():
    """Whether this run uses PIT: what the run started with (saved in meta.json), else --pit or STORY_CTL_PIT."""
    if isinstance(G.meta, dict) and 'pit' in G.meta: return bool(G.meta['pit'])
    return bool(getattr(G.a, 'pit', False)) or os.environ.get('STORY_CTL_PIT', '').strip().lower() in ('1', 'on', 'yes', 'true')

def gitq(*args):
    return git('-c', 'core.quotePath=false', *args)     # non-ASCII paths unquoted

def changed_java_lines(base):
    """{path: set of changed line numbers (new side)} for Java files under src/main/java changed since base,
    including new files that are not committed yet."""
    out = {}
    _, d = gitq('diff', '--unified=0', '--no-color', base, '--', 'src/main/java')
    cur = None
    for l in d.decode('utf-8', errors='replace').splitlines():
        if l.startswith('+++ '):
            p = l[4:].rstrip('\t').strip()
            cur = p[2:] if p.startswith('b/') else (None if p == '/dev/null' else p)
            if cur and not cur.endswith('.java'): cur = None
        elif l.startswith('@@') and cur:
            m = re.search(r'\+(\d+)(?:,(\d+))?', l)
            start, count = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
            if count: out.setdefault(cur, set()).update(range(start, start + count))
    _, u = gitq('ls-files', '--others', '--exclude-standard', '--', 'src/main/java')
    for p in u.decode('utf-8', errors='replace').splitlines():
        if p.endswith('.java'):
            try: n = sum(1 for _ in open(os.path.join(G.ROOT, p), encoding='utf-8', errors='replace'))
            except OSError: continue
            out[p] = set(range(1, n + 1))
    return out

def class_of(path, root='src/main/java'):
    """src/main/java/com/x/Foo.java -> com.x.Foo (either kind of slash)."""
    path = path.replace('\\', '/')
    rel = path[len(root) + 1:] if path.startswith(root + '/') else path
    return rel[:-5].replace('/', '.')

def classes_in(path):
    """Every top-level type a changed file declares (com.x.Foo, and a second class Helper in Foo.java)."""
    main = class_of(path); pkg = main.rsplit('.', 1)[0] + '.' if '.' in main else ''
    try: src = open(os.path.join(G.ROOT, path), encoding='utf-8', errors='replace').read()
    except OSError: return [main]
    names = {pkg + n for n in TOP_TYPE_RE.findall(src)}
    return sorted(names | {main})

def tests_for(classes, base):
    """Test classes for the changed classes: those named after one (FooTest, FooIT, FooResourceIT, ...) and every
    test file the branch added or changed."""
    names = {c.rsplit('.', 1)[-1] for c in classes}
    found = set()
    for dp, _, fs in os.walk(os.path.join(G.ROOT, 'src', 'test', 'java')):
        for f in fs:
            if f.endswith('.java') and any(f.startswith(n) and re.match(r'(?:\w*)(?:Test|Tests|IT|IntTest|Spec)\.java$', f[len(n):] or 'x') for n in names):
                found.add(class_of(os.path.relpath(os.path.join(dp, f), G.ROOT), 'src/test/java'))
    _, d = gitq('diff', '--name-only', base, '--', 'src/test/java')
    _, u = gitq('ls-files', '--others', '--exclude-standard', '--', 'src/test/java')
    for p in (d + b'\n' + u).decode('utf-8', errors='replace').splitlines():
        if p.endswith('.java'):                 # every changed test file; a helper class among them just runs no tests
            found.add(class_of(p, 'src/test/java'))
    return sorted(found)

def with_nested(names):
    """Each class and its nested, inner and anonymous classes (PIT matches class names exactly)."""
    return [x for n in names for x in (n, n + '$*')]

def pit_pom(classes, tests, report_dir, threads):
    """The project's pom.xml with our PIT plugin (and JUnit 5 support) added, written next to it; the real file is
    never changed. Any PIT setup of the project's own (plugins, pluginManagement, profiles) is left out, so its
    settings cannot change what is measured; Surefire's include and exclude lists are not copied, so *IT tests count."""
    import xml.etree.ElementTree as ET
    src = os.path.join(G.ROOT, 'pom.xml')
    ns = re.match(r'\{(.*)\}', ET.parse(src).getroot().tag)
    NS = ns.group(1) if ns else ''
    if NS: ET.register_namespace('', NS)
    q = lambda t: f'{{{NS}}}{t}' if NS else t
    tree = ET.parse(src); root = tree.getroot()
    for parent in root.iter():
        for child in list(parent):
            if child.tag == q('plugin') and (child.findtext(q('artifactId')) or '').strip() == 'pitest-maven':
                parent.remove(child)
    build = root.find(q('build'))
    if build is None: build = ET.SubElement(root, q('build'))
    plugins = build.find(q('plugins'))
    if plugins is None: plugins = ET.SubElement(build, q('plugins'))
    p = ET.SubElement(plugins, q('plugin'))
    for k, v in (('groupId', 'org.pitest'), ('artifactId', 'pitest-maven'), ('version', PIT_VERSION)): ET.SubElement(p, q(k)).text = v
    conf = ET.SubElement(p, q('configuration'))
    def lst(name, items):
        e = ET.SubElement(conf, q(name))
        for x in items: ET.SubElement(e, q('param')).text = x
    lst('targetClasses', with_nested(classes)); lst('targetTests', with_nested(tests)); lst('outputFormats', ['XML'])
    for k, v in (('parseSurefireConfig', 'false'), ('timestampedReports', 'false'), ('reportsDirectory', report_dir),
                 ('threads', str(threads)), ('failWhenNoMutations', 'false'), ('skip', 'false')):
        ET.SubElement(conf, q(k)).text = v
    d = ET.SubElement(ET.SubElement(p, q('dependencies')), q('dependency'))
    for k, v in (('groupId', 'org.pitest'), ('artifactId', 'pitest-junit5-plugin'), ('version', PIT_JUNIT5_VERSION)): ET.SubElement(d, q(k)).text = v
    tree.write(os.path.join(G.ROOT, PIT_POM), xml_declaration=True, encoding='UTF-8')

def read_mutations(xml_path, changed):
    """Mutants on changed lines: [{'file', 'line', 'method', 'what', 'status'}], from PIT's mutations.xml. A mutant
    belongs to the changed file with its package and source file name (so a second class in Foo.java maps to it)."""
    import xml.etree.ElementTree as ET
    by_src = {}
    for p in changed:
        c = class_of(p); pkg = c.rsplit('.', 1)[0] if '.' in c else ''
        by_src[(pkg, os.path.basename(p.replace('\\', '/')))] = p
    out = []
    for m in ET.parse(xml_path).getroot():
        status = m.get('status') or ''
        if status in IGNORED: continue
        cls = (m.findtext('mutatedClass') or '').split('$')[0]
        pkg = cls.rsplit('.', 1)[0] if '.' in cls else ''
        path = by_src.get((pkg, m.findtext('sourceFile') or ''))
        try: line = int(m.findtext('lineNumber') or 0)
        except ValueError: continue
        if not path or line not in changed[path]: continue
        out.append({'file': path, 'line': line, 'method': m.findtext('mutatedMethod') or '',
                    'what': m.findtext('description') or '', 'status': status})
    return out

def pit_text(muts, note=''):
    """The evidence block for review."""
    head = ('\n\nMutation testing (PIT, run by the workflow controller on the Java classes this branch changed; only '
            'mutants on lines the branch changed are counted):\n')
    if note: return head + f'- {note}\n'
    if not muts: return head + '- No mutants on changed lines (nothing PIT can mutate there).\n'
    surv = [m for m in muts if m['status'] == 'SURVIVED']
    nocov = [m for m in muts if m['status'] == 'NO_COVERAGE']
    unclear = [m for m in muts if m['status'] in UNCLEAR]
    ok = [m for m in muts if m['status'] in NOTICED]
    lines = [f'- {len(muts)} mutants on changed lines: {len(ok)} noticed by a test, {len(surv)} survived, '
             f'{len(nocov)} not run by any test' + (f', {len(unclear)} PIT could not judge (run or memory error)' if unclear else '') + '.']
    for label, ms in (('Survived (tests ran and still passed)', surv), ('Not run by any test', nocov)):
        if not ms: continue
        lines.append(f'- {label}:')
        lines += [f"  - {m['file']}:{m['line']} ({m['method']}) — {m['what']}" for m in sorted(ms, key=lambda x: (x['file'], x['line']))]
    if surv or nocov:
        lines.append('- A survived or not-run mutant on a changed line means no test fails when that line behaves differently. '
                     'For each, judge whether it shows a missing or weak test for the story (then ask for the test under Edit) '
                     'or is harmless (for example logging), and say which.')
    return head + '\n'.join(lines) + '\n'

def mvn_cmd():
    w = os.path.join(G.ROOT, 'mvnw.cmd' if os.name == 'nt' else 'mvnw')
    if os.path.exists(w): return [w]
    return [shutil.which('mvn')] if shutil.which('mvn') else None

def remove_pit_pom():
    """A temporary POM left by a killed run must not stay in the project (implement could commit it)."""
    p = os.path.join(G.ROOT or '.', PIT_POM)
    if os.path.exists(p):
        try: os.remove(p)
        except OSError: pass

def pit_timeout():
    try: return max(30, int(os.environ.get('STORY_CTL_PIT_TIMEOUT', '900').strip()))
    except ValueError: return 900

def _dur(s):
    return f'{s // 60} minutes' if s >= 120 else f'{s} seconds'

def mutation_evidence(n, base):
    """The PIT evidence for review in round n ('' when PIT is off). Journaled, so a resume gives the same text."""
    nxt = next((e for e in G.replay[G.replay_i:] if e['type'] not in ('start', 'session', 'pause')), None)
    if nxt is not None:                         # still replaying a saved run: give review exactly what it got then
        return replay_next('pit')['text'] if nxt['type'] == 'pit' else ''
    if not pit_enabled(): return ''
    set_status('running', step=f'mutation testing r{n}', agent='PIT')
    t = time.monotonic(); before = snapshot()
    try: text = run_pit(n, base)
    except Exception as e: text = pit_text([], f'PIT could not run ({e!r}).')     # never let mutation testing stop the story
    finally: remove_pit_pom()
    if before is not None and snapshot() != before:
        text += (f'- Note: the build PIT ran changed files in the working tree (a formatter or code generator); nothing was '
                 f'reverted. Changed files now:\n{changed_files()}\n')
    jwrite({'type': 'pit', 'round': n, 'text': text, 'seconds': round(time.monotonic() - t)})
    save(f'pit-r{n}.md', text.strip() + '\n')
    return text

def run_pit(n, base):
    remove_pit_pom()
    if G.a and getattr(G.a, 'fake', None):
        f = os.path.join(os.path.abspath(G.a.fake), f'pit-{n}.xml')
        if not os.path.exists(f): return pit_text([], 'PIT was not run (no fake result).')
        return pit_text(read_mutations(f, changed_java_lines(base)))
    if not os.path.exists(os.path.join(G.ROOT, 'pom.xml')): return pit_text([], 'PIT was not run: this is not a Maven project (no pom.xml).')
    if '<modules>' in open(os.path.join(G.ROOT, 'pom.xml'), encoding='utf-8', errors='replace').read():
        return pit_text([], 'PIT was not run: multi-module Maven projects are not supported yet.')
    mvn = mvn_cmd()
    if not mvn: return pit_text([], 'PIT was not run: neither ./mvnw nor mvn was found.')
    changed = changed_java_lines(base)
    if not changed: return pit_text([], 'No Java code under src/main/java changed, so there was nothing to mutate.')
    classes = sorted({c for p in changed for c in classes_in(p)})
    tests = tests_for(classes, base)
    if not tests: return pit_text([], f'No tests were found for the changed classes ({", ".join(c.rsplit(".", 1)[-1] for c in classes)}): '
                                      'no test is named after them and the branch added or changed none.')
    rep = os.path.join(G.S, f'pit-r{n}')
    limit = pit_timeout(); deadline = time.monotonic() + limit
    left = lambda: max(1, deadline - time.monotonic())
    log = open(os.path.join(G.S, f'pit-r{n}.log'), 'w')
    try:
        if subprocess.run([*mvn, '-q', '-DskipTests', *QUIET_BUILD, 'test-compile'], cwd=G.ROOT, stdout=log, stderr=subprocess.STDOUT, timeout=left()).returncode:
            return pit_text([], f'PIT was not run: the project does not compile (see pit-r{n}.log).')
        pit_pom(classes, tests, rep, min(4, os.cpu_count() or 1))
        rc = subprocess.run([*mvn, '-q', *QUIET_BUILD, '-f', PIT_POM, f'org.pitest:pitest-maven:{PIT_VERSION}:mutationCoverage'],
                            cwd=G.ROOT, stdout=log, stderr=subprocess.STDOUT, timeout=left()).returncode
    except subprocess.TimeoutExpired:
        return pit_text([], f'PIT did not finish within {_dur(limit)} and was stopped; no result.')
    except Exception as e:                      # never let mutation testing stop the story
        return pit_text([], f'PIT could not run ({e!r}).')
    finally:
        log.close(); remove_pit_pom()
    x = os.path.join(rep, 'mutations.xml')
    if rc or not os.path.exists(x):
        return pit_text([], f'PIT failed (exit code {rc}); see pit-r{n}.log in the run folder.')
    try: return pit_text(read_mutations(x, changed))
    except Exception as e: return pit_text([], f'PIT ran but its report could not be read ({e!r}).')

__all__ = [n for n in dir() if not n.startswith('__')]

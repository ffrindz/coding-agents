"""Reading the agents' reports: verdicts, fields, replies (pure functions)."""
import argparse, difflib, hashlib, json, os, re, shlex, shutil, signal, subprocess, sys, time, uuid
from .state import *
from .criteria import *

def strip_fences(r):
    return re.sub(r'^(```|~~~).*?^\1[^\n]*$', '', r, flags=re.M | re.S)

EXCL_RE = re.compile(r'exclud|out of scope|not in scope|descop|de-scop|waived|deferred|dropped by|removed by your|by your answer', re.I)
DOC_RE = re.compile(r'left to the documentation agent', re.I)
CRIT_LINE_RE = re.compile(r'^\s*(?:[-*]\s+)?[`*]{0,2}AC(\d+)[`*]{0,2}\s*(?:—|–|-|:)\s*(.*)$', re.M)

def criteria_results(r):
    """[(n, result text)] from the Criteria field, one per AC line; [] when it has none."""
    out = []
    for m in CRIT_LINE_RE.finditer(field(strip_fences(r), 'Criteria')):
        res = re.split(r'\s+(?:—|–)\s+', re.sub(r'[*`]', '', m.group(2)).strip(), maxsplit=1)[0].strip()
        out.append((int(m.group(1)), res))
    return out

def criterion_ok(res):
    """The result starts with Met (and never says untested or partial), with "left to the documentation agent", or with an
    out-of-scope word: no shortfall. Anything else, or an exempt phrase later in the text, is a shortfall."""
    if re.match(r'met\b', res, re.I):
        return not re.search(r'untested|partial|not met', res, re.I)
    return bool(re.match(r'(?:left to the documentation agent|out of scope|not in scope|excluded|descoped|de-scoped|waived)\b', res, re.I))

def blocker_findings(r):
    f = field(strip_fences(r), 'Findings')
    return len(re.findall(r'(?:^|\n)\s*(?:[-*]\s+)?[*`]{0,2}\bblocker\b[*`]{0,2}\s*(?:—|–|-|:)(?!\s*(?:none|n/a)\b)', f, re.I))

def verdict_check(r, n_criteria=None):
    """(verdict, problem). The verdict comes only from the single '- **Verdict:**' line outside code fences."""
    body = strip_fences(r)
    lines = re.findall(r'^\s*-\s*\*\*Verdict:\*\*[ \t]*(.*)$', body, re.M)
    if len(lines) != 1:
        return None, f'{len(lines)} verdict lines (expected exactly one)'
    m = re.match(r'(Approve|Request changes|Needs answers)(?=\s*(?:—|–|-|;|,|\.|$))', lines[0].strip())
    if not m:
        return None, f'unknown verdict "{lines[0].strip()[:60]}"'
    v = m.group(1)
    b = re.search(r'blockers:\s*(\d+)', lines[0])
    if v == 'Approve' and b and int(b.group(1)) > 0:
        return None, f'Approve with {b.group(1)} blocker(s)'
    c = re.search(r'(\d+)\s+of\s+(\d+)\s+criteri', lines[0])
    if c and (EXCL_RE.search(lines[0]) or DOC_RE.search(lines[0])):
        c = None                                # out of scope, or left to the documentation agent: the count is not a shortfall
    res = criteria_results(r)
    short = [(n, t) for n, t in res if not criterion_ok(t)]
    if v == 'Approve' and short:
        n, t = short[0]
        return None, f'Approve while AC{n} is "{t[:40]}"'
    if v == 'Approve' and blocker_findings(r):
        return None, f'Approve with {blocker_findings(r)} blocker finding(s)'
    if v == 'Approve' and c and int(c.group(1)) < int(c.group(2)) and not (res and len(res) >= int(c.group(2))):
        return None, f'Approve with only {c.group(1)} of {c.group(2)} criteria met'
    if v == 'Approve' and c and n_criteria and int(c.group(2)) < n_criteria:
        return None, f'Approve counting {c.group(2)} criteria, but the story has {n_criteria}'
    if v == 'Approve' and n_criteria:                  # every criterion of the story judged, each exactly once
        nums = [n for n, _ in res]
        missing = [n for n in range(1, n_criteria + 1) if n not in nums]
        twice = sorted({n for n in nums if nums.count(n) > 1})
        if missing: return None, 'Approve without a Criteria line for ' + ', '.join(f'AC{n}' for n in missing)
        if twice: return None, 'Approve with more than one Criteria line for ' + ', '.join(f'AC{n}' for n in twice)
    return v, ''

def verdict(r):
    return verdict_check(r)[0]

def verdict_line(r):
    m = re.search(r'^\s*- \*\*Verdict:\*\*.*$', strip_fences(r), re.M)
    return m.group(0).strip() if m else '(no verdict line)'

def field(text, name):
    m = re.search(r'\*\*' + re.escape(name) + r'[^*]*:\*\*(.*?)(?=\n- \*\*|\nFor implement|\Z)', text, re.S)
    return m.group(1).strip() if m else ''

def has_questions(r):
    q = re.sub(r'\s+', ' ', field(r, 'Questions for the author or analyst'))
    return bool(q) and not re.match(r'^(none|n/a)\b', q, re.I)

def is_question(r):
    t = re.sub(r'\s+', ' ', r).strip()
    if not t or re.fullmatch(r'go\.?', t, re.I): return False
    parts = [p.strip() for p in re.findall(r'[^.!?]+[.!?]*', t) if p.strip()]
    return bool(parts) and all(p.endswith('?') for p in parts)

def is_stop(r):
    return not r.strip() or bool(re.fullmatch(r'\s*(stop|cancel|abort|quit)\.?\s*', r, re.I))

def is_go(r):
    return bool(re.fullmatch(r'\s*go\.?\s*', r, re.I))

def impl_incomplete(rep, exit_code=0):
    if exit_code:
        return f'the Copilot CLI exited with code {exit_code}'
    if 'Report (implement' not in rep: return 'the implement report is missing or cut off'
    # failures implement is not responsible for (a broken unrelated module, a lint run elsewhere) are not its own failure
    rep = re.sub(r'\*\*Failing for other reasons[^*]*:\*\*.*?(?=\n- \*\*|\n\s*\n|\nFor implement|\Z)', '', rep, flags=re.S)
    m = re.search(r'circuit breaker|attempt limit|ask (?:the user|you) how to proceed|please advise how to proceed|could not (?:compile|run (?:the )?tests)|tests could not run|build (?:is )?(?:broken|failing)|BUILD FAILURE', rep, re.I)
    return m.group(0) if m else ''

def edit_norm(r):
    """The Edit field without links, line references, list numbers and formatting; other numbers are kept."""
    e = field(r, 'Edit')
    e = re.sub(r'\]\([^)]*\)', ']', e)
    e = re.sub(r'(?<=\w):\d+(?:-\d+)?', '', e)          # File.java:42-50
    e = re.sub(r'(?m)^\s*(?:[-*]|\d+[.)])\s+', ' ', e)  # list markers
    e = re.sub(r'[`*]', '', e)
    return re.sub(r'\s+', ' ', e).strip().lower()

def same_edits(prev, cur):
    """Same requested changes: at least 90% similar text and the same numbers (a changed limit is progress)."""
    if not (prev and cur) or sorted(re.findall(r'\d+', prev)) != sorted(re.findall(r'\d+', cur)):
        return False
    return difflib.SequenceMatcher(None, prev, cur).ratio() >= 0.9

__all__ = [n for n in dir() if not n.startswith('__')]

"""Run state shared by every part (G), versions and tool permissions."""
import argparse, difflib, hashlib, json, os, re, shlex, shutil, signal, subprocess, sys, time, uuid

class State:
    """Everything a run shares between its parts: the parsed options (a), the repository root, the run folder (S),
    the trace, the developer's answers, the step counter, replay position, usage, and the agent step running now."""
    def __init__(self):
        self.a = None; self.ROOT = None; self.S = None; self.trace = []; self.answers = []; self.step = 0
        self.fake_count = {}; self.cur = {}; self.usage = {}; self.t0 = 0.0; self.prev_seconds = 0
        self.replay = []; self.replay_i = 0; self.pending = None; self.meta = {}; self.reply_text = None
        self.effort = {}                        # agent name -> reasoning effort passed to copilot
        self.LIVE = None                        # the agent step running now: {'label', 'agent', 'since', 'acts', 'act'}

G = State()

VERSION = '1.19'
ENTRY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'story-ctl.py')   # the script the chat starts runs with

READ_ONLY_DENY = ['write', 'shell(git push)', 'shell(git commit)', 'shell(git reset)', 'shell(git checkout)',
                  'shell(git stash)', 'shell(git clean)', 'shell(git restore)']

WRITE_DENY = ['shell(git push)']

EFFORT_DEFAULT = {'implement': 'high', 'review': 'high'}   # what the agents were tested at; the others use the model's default
EFFORT_LEVELS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')

def session_log(sid):
    """Copilot's session log for a session id: under $COPILOT_HOME when set (as the Copilot CLI does), else ~/.copilot."""
    base = os.environ.get('COPILOT_HOME') or os.path.expanduser('~/.copilot')
    return os.path.join(base, 'session-state', sid, 'events.jsonl')

def write_json_atomic(path, data):
    """Write JSON so a reader sees the old file or the new one, never a cut-off one (a write killed half way)."""
    tmp = f'{path}.{os.getpid()}.tmp'                 # one per process: two writers never share a temporary file
    try:
        with open(tmp, 'w', encoding='utf-8') as f: json.dump(data, f)
        for i in range(20):
            try: os.replace(tmp, path); break
            except PermissionError:               # Windows: another process (a chat reading status, antivirus) has it open
                if i == 19 or os.name != 'nt': raise
                time.sleep(0.05)
    except BaseException:
        try: os.remove(tmp)
        except OSError: pass
        raise

__all__ = [n for n in dir() if not n.startswith('__')]

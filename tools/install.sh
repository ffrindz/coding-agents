#!/bin/sh
# Install the agents and the story-ctl controller for VS Code and the Copilot CLI (macOS, Linux), then check the install.
# usage: sh tools/install.sh        (from the root of this repository)
set -e
cd "$(dirname "$0")/.."
CH="${COPILOT_HOME:-$HOME/.copilot}"          # where the Copilot CLI looks (COPILOT_HOME, else ~/.copilot)
AG="$CH/agents"; SC="$HOME/.story-ctl"
[ -n "$COPILOT_HOME" ] && echo "NOTE: COPILOT_HOME is set, so the agents go to $AG. VS Code may still read ~/.copilot/agents; if the story agent is missing from its agent picker, copy them there too."
mkdir -p "$AG" "$SC"
if [ "$(cd "$AG" && pwd -P)" != "$(pwd -P)" ]; then
  cp ./*.agent.md "$AG/"
  echo "agents copied to $AG"
else
  echo "agents: $AG already points at this repository"
fi
cp tools/story-ctl.py "$SC/story-ctl.py"
rm -rf "$SC/storyctl" && mkdir -p "$SC/storyctl" && cp tools/storyctl/*.py "$SC/storyctl/"
echo "controller copied to $SC (story-ctl.py and the storyctl package)"
CC="$HOME/.confluence-ctl"; mkdir -p "$CC"; cp tools/confluence.py "$CC/confluence.py"
echo "confluence script copied to $CC"
command -v code >/dev/null || echo "NOTE: the 'code' command is not on PATH, so stops will not open in an editor tab by themselves (VS Code: Shell Command: Install 'code' command in PATH); use the link in the chat instead"

# ---- check the install ----
FAILED=0
fail() { echo "FAILED: $1"; FAILED=1; }
if ! command -v python3 >/dev/null; then
  echo "FAILED: python3 not found; the story agent runs python3. Install Python 3, then run this script again."; exit 1
fi
echo "python: $(python3 --version 2>&1)"
if command -v copilot >/dev/null && copilot --version >/dev/null 2>&1; then echo "copilot: $(copilot --version 2>&1 | head -1)"
else fail "the Copilot CLI (copilot) is not on PATH or does not start; story-ctl runs every agent through it. Install it and sign in, then run this script again"; fi
if command -v git >/dev/null; then echo "git: $(git --version)"; else fail "git is not on PATH; story-ctl needs it to track the working tree"; fi
for f in ./*.agent.md; do
  [ -f "$AG/$(basename "$f")" ] || fail "agent file $(basename "$f") is missing from $AG"
done
WANT=$(sed -n "s/^VERSION = '\(.*\)'/\1/p" tools/storyctl/state.py)
GOT=$(python3 -c "import sys; sys.path.insert(0, sys.argv[1]); from storyctl.state import VERSION; print(VERSION)" "$SC" 2>&1) || true
[ "$GOT" = "$WANT" ] || fail "installed controller is version '$GOT', this repository has $WANT"
python3 "$SC/story-ctl.py" --help >/dev/null 2>&1 || fail "the installed controller does not start: run python3 $SC/story-ctl.py --help to see why"
# the story agent's guard, fed the exact command story.agent.md runs, and one it must refuse
ALLOW=$(printf '%s' '{"toolName":"bash","toolArgs":{"command":"python3 ~/.story-ctl/story-ctl.py --chat"}}' | python3 "$SC/story-ctl.py" --hook-guard 2>&1) || true
DENY=$(printf '%s' '{"toolName":"bash","toolArgs":{"command":"rm -rf src"}}' | python3 "$SC/story-ctl.py" --hook-guard 2>&1) || true
[ "$ALLOW" = "{}" ] || fail "the story agent's guard refuses its own command, so every story would be blocked ($ALLOW)"
case "$DENY" in *'"deny"'*) ;; *) fail "the story agent's guard allows other commands ($DENY)";; esac
# the confluence agent's script: its version, and its guard fed a command from confluence.agent.md and one it must refuse
CWANT=$(sed -n "s/^VERSION = '\(.*\)'/\1/p" tools/confluence.py)
CGOT=$(python3 "$CC/confluence.py" --version 2>&1) || true
[ "$CGOT" = "$CWANT" ] || fail "installed confluence script is version '$CGOT', this repository has $CWANT"
CALLOW=$(printf '%s' '{"toolName":"bash","toolArgs":{"command":"python3 ~/.confluence-ctl/confluence.py search \"onboarding\" --space PAY"}}' | python3 "$CC/confluence.py" --hook-guard 2>&1) || true
CDENY=$(printf '%s' '{"toolName":"bash","toolArgs":{"command":"curl https://example.com"}}' | python3 "$CC/confluence.py" --hook-guard 2>&1) || true
[ "$CALLOW" = "{}" ] || fail "the confluence agent's guard refuses its own command ($CALLOW)"
case "$CDENY" in *'"deny"'*) ;; *) fail "the confluence agent's guard allows other commands ($CDENY)";; esac

if [ "$FAILED" = 1 ]; then
  echo "Install NOT verified: fix the items above and run this script again."; exit 1
fi
echo "Install verified (story-ctl $WANT, confluence script $CWANT). In VS Code, open a new chat, choose the story agent and paste a story."
[ -f "$CC/config.json" ] || echo "For the confluence agent, once: python3 ~/.confluence-ctl/confluence.py setup --url https://<your confluence>, then set-token, then check (see the README)."

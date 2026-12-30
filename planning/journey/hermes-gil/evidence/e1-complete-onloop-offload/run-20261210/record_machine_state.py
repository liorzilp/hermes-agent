"""Record the machine state of the E1-M1 run into machine-state.txt."""
import datetime
import subprocess
from pathlib import Path

LANE = Path(__file__).resolve().parent
REPO = Path(__file__).resolve().parents[6]  # the hermes-agent checkout root
ADP = Path('/Users/user/projects/zbubu/adp')


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True,  # health: allow HX006 -- recorded probe script: local subprocess with no network
                          check=False).stdout.strip()


def venv(*args):
    return subprocess.run([str(REPO / '.venv/bin/python'), *args], capture_output=True,  # health: allow HX006 -- recorded probe script: local subprocess with no network
                          text=True, check=False).stdout.strip()


lines = [
    '# machine state at the 2026-12-10 E1-M1 run',
    f'date: {datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}',
    f'hermes-agent HEAD: {git(REPO, "rev-parse", "HEAD")}',
    f'hermes-agent branch: {git(REPO, "branch", "--show-current")}',
    f'hermes-agent clean-tree files at run: {git(REPO, "status", "--porcelain").splitlines() and "see run notes" or "clean before the E1 files"}',
    f'adp HEAD: {git(ADP, "rev-parse", "HEAD")}',
    f'python: {venv("--version")}',
    f'pytest: {venv("-m", "pytest", "--version").splitlines()[0]}',
    f'guard module hermes_state_loop_guard.py last touched by: {git(REPO, "log", "-1", "--format=%h %s", "--", "hermes_state_loop_guard.py")}',
]
(LANE / 'machine-state.txt').write_text("\n".join(lines) + "\n")
print("\n".join(lines))

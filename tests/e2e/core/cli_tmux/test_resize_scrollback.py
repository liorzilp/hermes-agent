"""#95375 on a reflowing terminal: resizing the classic CLI leaves every transcript line in
tmux's scrollback + screen exactly once, with no stray blank or prompt rows.

A real ``hermes chat --cli`` runs in a private tmux server against the scripted fake provider.
One session goes through a resize storm while a reply streams, a shrink while idle, and a
two-step shrink while the next reply streams; ``capture-pane -J`` then joins tmux's re-wrapped
rows back into lines. Reply lines are 146 columns, so each one wraps at every width here, and
the two-step shrink lands as a line is committed — when the chrome may reach tmux before or
after it narrows. Mocked-renderer unit tests cannot see this: what lands in scrollback is
decided by how the terminal re-wraps the rows prompt_toolkit already wrote.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections import Counter
from pathlib import Path

import pytest

from tests.e2e.core.cli_tmux._classic import require_tmux
from tests.fakes.fake_llm_provider import FakeLLMServer, Text, write_hermes_home

REPO_ROOT = Path(__file__).resolve().parents[4]
WORDS = {1: 60, 2: 260, 3: 130}


def _reply(turn: int) -> str:
    words = [f"t{turn}w{i:03d}" for i in range(WORDS[turn])]
    return "\n".join(" ".join(words[j:j + 21]) for j in range(0, len(words), 21))


# The streaming partial-line preview (`… <tail of the unfinished line>`) is the only chrome that
# writes an ellipsis followed by a space; the status bar's shortened cwd writes `…` with no space
# (`…p_each_transcr0/work`). A resize mid-stream can leave one preview row behind in scrollback
# (#95375): benign chrome, but its words mirror the line being streamed and must not be counted.
# Match the marker, never the row's first glyph: the classic layout paints a bare `… <preview>`
# row, the glyph layout embeds the same text in its top rule (`── ⠴ … <preview> · 2s ──── title ─`).
_PREVIEW_MARK = "\u2026 "


def split_transcript(transcript: str) -> tuple[list[str], str]:
    """Split a captured tmux transcript into its stale streaming-preview rows and the transcript.

    Returns ``(stale_preview_rows, committed_transcript)``: the first are the benign leftovers of
    #95375 (a preview painted as tmux narrowed is left rather than erased), the second is what the
    transcript assertions count words in. Only the preview marker decides the split, so the same
    preview row is recognised inside whichever chrome layout painted it.
    """
    lines = transcript.split("\n")
    stale = [line for line in lines if _PREVIEW_MARK in line]
    return stale, "\n".join(line for line in lines if _PREVIEW_MARK not in line)


def test_stale_preview_rows_leave_the_word_count_to_the_transcript() -> None:
    """A mid-stream resize's leftover preview row is excluded in either layout's chrome.

    CI job 162149090568 (2026-12-29) flagged the second turn's tail (`t2w033..t2w040`): the glyph
    layout kept the preview as its top rule, which starts with the rule, not `…`, so the eight
    words it mirrors were counted twice while the transcript itself was complete (no line lost).
    """
    reply = _reply(2).split("\n")
    preview = " ".join(f"t2w{i:03d}" for i in range(33, 41))
    glyph_row = (
        "\u2500\u2500 \u2834 \u2026  t2w033 t2w034 t2w035 t2w036 t2w037 t2w038 t2w039 t2w040 t2w "
        "\u00b7 2s " + "\u2500" * 22 + " Scri"
    )  # exact row from the failing CI transcript (100 columns = the drag's last width)
    classic_row = f"  \u2026 {preview}  (  2.3s \u00b7 \u2193 40 tok)"
    transcript = "\n".join([
        "Welcome to Hermes Agent! Type your message or /help for commands.",
        *reply,
        glyph_row,
        classic_row,
        " \u2624 fake-model \u00b7 0% \u00b7 31s \u00b7 \u26a0 YOLO \u00b7 \u2026p_each_transcr0/work",
    ])
    stale, committed = split_transcript(transcript)
    assert stale == [glyph_row, classic_row]  # the status bar's `…cwd` is not a preview row
    expected = {f"t2w{i:03d}" for i in range(WORDS[2])}
    words = Counter(re.findall(r"\bt\dw\d{3}\b", committed))
    assert sorted(w for w in expected if words[w] != 1) == []
    # The exclusion is not a blanket pass: a genuinely lost transcript word still fails the count.
    lost = Counter(re.findall(r"\bt\dw\d{3}\b", committed.replace("t2w150", "", 1)))
    assert sorted(w for w in expected if lost[w] != 1) == ["t2w150"]


def test_resizes_keep_each_transcript_line_once_in_tmux_scrollback(tmp_path: Path) -> None:
    require_tmux()
    sock = f"hermes-e2e-{uuid.uuid4().hex[:8]}"
    home = tmp_path / "home"
    (tmp_path / "work").mkdir()

    def tmux(*args: str) -> str:
        return subprocess.run(["tmux", "-L", sock, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False).stdout

    def transcript() -> str:
        return tmux("capture-pane", "-p", "-J", "-t", "p", "-S", "-", "-E", "-")

    script = [Text(_reply(t), chunk_chars=10, delay_per_chunk=0.03) for t in WORDS]
    llm = FakeLLMServer(script, aux=lambda _r: Text("Scripted session title"))

    def diagnostics() -> str:
        # What a red needs to be actionable: did the turn reach the provider, what did the CLI log,
        # and where is every thread of the CLI parked (faulthandler dump on SIGABRT, into the pane).
        kinds = Counter(r["kind"] for r in llm.requests)
        out = [f"fake provider requests: main={kinds['main']} aux={kinds['aux']}"]
        for name in ("agent.log", "errors.log"):
            log = home / ".hermes" / "logs" / name
            tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-40:] if log.exists() else ["<missing>"]
            out += [f"--- {name} (tail) ---", *tail]
        pid = tmux("display-message", "-p", "-t", "p", "#{pane_pid}").strip()
        if pid.isdigit():
            os.kill(int(pid), signal.SIGABRT)
            time.sleep(2.0)
            out += ["--- CLI thread dump ---", transcript()[-6000:]]
        return "\n".join(out)

    def wait_for(needle: str, timeout: float = 60.0) -> None:
        end = time.monotonic() + timeout
        while needle not in transcript():
            if time.monotonic() >= end:
                screen = transcript()[-3000:]
                pytest.fail(f"{needle!r} never appeared:\n{screen}\n{diagnostics()}")
            time.sleep(0.1)

    def resize(cols: int) -> None:
        tmux("resize-window", "-t", "p", "-x", str(cols), "-y", "24")

    def ask(turn: int) -> None:
        question = f"question zq{turn}q please"
        tmux("send-keys", "-t", "p", "-l", question)
        # The CLI reads an Enter processed within 50 ms of the last buffer change as a pasted
        # newline. A fixed sleep after send-keys is not enough on a starved runner: a CLI still
        # busy with the typed batch reads the Enter right after it. The question on the composer
        # row proves the app processed every typed key (a bare match could be the tty's own echo
        # of keys typed before prompt_toolkit took raw mode); the gap after it is then real time
        # the Enter cannot fall inside.
        wait_for(f"\u276f {question}")
        time.sleep(0.5)
        tmux("send-keys", "-t", "p", "Enter")

    def reply_done(turn: int) -> None:
        wait_for(f"t{turn}w{WORDS[turn] - 1:03d}")
        time.sleep(2.0)

    with llm:
        write_hermes_home(home / ".hermes", llm.base_url)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_", "TMUX"))}
        env.update(HOME=str(home), HERMES_HOME=str(home / ".hermes"), PYTHONPATH=str(REPO_ROOT),
                   TERM="xterm-256color", HERMES_STATE_DB_GUARD_BYPASS="1", PYTHONFAULTHANDLER="1")
        argv = [sys.executable, "-m", "hermes_cli.main", "chat", "--cli", "--yolo"]
        subprocess.run(["tmux", "-L", sock, "-f", os.devnull, "new-session", "-d", "-s", "p", "-x", "120",
                        "-y", "24", "-c", str(tmp_path / "work"), *argv], env=env, check=True, timeout=30)
        try:
            tmux("set", "-g", "window-size", "manual")
            tmux("set", "-g", "remain-on-exit", "on")  # keeps a crash or the diagnostics' dump readable
            wait_for("Welcome to Hermes", timeout=120)
            # The welcome line is printed before the input loop exists. Keys typed then land in the
            # still-cooked tty: the kernel echoes them (a plain transcript row) and hands the app
            # text + Enter in one read, which it takes for a pasted newline — the question sits
            # unsent in a two-line draft. The status bar is painted by the running app, in raw mode;
            # its separator after the model differs by layout (glyph `·`, classic `│`), so match the name.
            wait_for("\u2624 fake-model", timeout=120)
            time.sleep(2.0)

            ask(1)
            reply_done(1)
            ask(2)
            wait_for("t2w040")
            for cols in (110, 95, 80, 70, 90, 85, 100):  # a drag: 7 resizes in 0.35 s
                resize(cols)
                time.sleep(0.05)
            reply_done(2)
            resize(80)  # idle shrink
            time.sleep(1.5)
            ask(3)
            wait_for("t3w020")  # the end of the first line: its commit repaints the chrome
            resize(70)  # two-step shrink mid-stream
            time.sleep(0.8)
            resize(60)
            reply_done(3)
            final = transcript()
        finally:
            tmux("kill-server")

    # A streaming-preview row painted as tmux narrowed may have been re-wrapped or clipped: it is
    # left rather than erased (a stale chrome row is benign, an erased transcript row is lost) —
    # at most one per mid-stream recovery: the drag's and each step's (#95375).
    stale_preview, committed = split_transcript(final)
    assert len(stale_preview) <= 3, final
    words = Counter(re.findall(r"\bt\dw\d{3}\b", committed))
    expected = {f"t{t}w{i:03d}" for t, n in WORDS.items() for i in range(n)}
    assert sorted(w for w in expected if words[w] != 1) == [], final
    assert [final.count(f"zq{t}q") for t in WORDS] == [1, 1, 1], final
    # One composer row. The glyph layout also prints each sent message as a `❯ question` row.
    sent = {f"question zq{t}q please" for t in WORDS}
    assert sum(1 for line in final.split("\n")
               if line.lstrip().startswith("❯") and line.strip()[1:].strip() not in sent) == 1, final
    # Resizes touch only the transcript, so blank runs are judged from the first question on (the
    # glyph layout's startup spacing under the welcome banner is printed before any resize).
    turns = final[final.index("\u276f question zq1q"):]
    blank_runs = [len(run) for run in re.findall(r"(?:^[ \t]*\n)+", turns, flags=re.MULTILINE)]
    assert max(blank_runs, default=0) <= 2, final  # the reply panel's own spacing, nothing more

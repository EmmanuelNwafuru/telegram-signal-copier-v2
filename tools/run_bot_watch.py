"""
run_bot_watch.py — Wrapper that launches the bot and restarts it when new
commits are detected on `origin/main`.

Usage:
    python tools/run_bot_watch.py

How it works:
  1. Launches `python main.py` as a subprocess.
  2. Every 60s runs `git fetch` and compares local HEAD vs origin/main.
  3. If there are new commits:
       - Stops the bot (SIGTERM, waits 10s, SIGKILL if unresponsive).
       - Runs `git pull --ff-only`.
       - Relaunches the bot.
  4. If the bot exits unexpectedly, relaunches it after 5s.

Why: the 2026-05-06 session left the bot running all day with pre-f985140
code because nobody restarted it after the pull. Those commits included
event-loop blocking fixes. Result: 115min frozen + 13 missed signals +
1 orphaned position without SL/TP.

Stop the wrapper: Ctrl+C (also shuts down the bot).
"""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

# Force UTF-8 on stdout/stderr to avoid crashing on non-ASCII characters
# when the Windows console uses cp1252 (or another narrow codec).
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

REPO_DIR = Path(__file__).resolve().parent.parent
MAIN_PY  = REPO_DIR / "main.py"
POLL_SEC = 60   # how often to check for new commits
RESTART_GRACE_SEC = 10  # time to wait after SIGTERM before SIGKILL
RELAUNCH_DELAY_SEC = 5  # delay between bot exit and relaunch


def _git(*args: str, capture: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=REPO_DIR, capture_output=capture, text=True, check=False
    )


def _local_head() -> str:
    return _git("rev-parse", "HEAD").stdout.strip()


def _remote_head() -> str:
    return _git("rev-parse", "origin/main").stdout.strip()


def _spawn_bot() -> subprocess.Popen:
    print(f"[Watch] Launching bot: python {MAIN_PY}", flush=True)
    # Use the same interpreter that runs this script.
    # creationflags on Windows to be able to send Ctrl-Break to the subprocess.
    kwargs = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    return subprocess.Popen([sys.executable, str(MAIN_PY)], cwd=REPO_DIR, **kwargs)


def _stop_bot(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return  # already exited
    print("[Watch] Stopping bot...", flush=True)
    try:
        if sys.platform == "win32":
            # Ctrl-Break is the "polite" way to stop process groups on Windows
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            proc.terminate()
    except Exception as e:
        print(f"[Watch] Error sending signal: {e}", flush=True)

    try:
        proc.wait(timeout=RESTART_GRACE_SEC)
        print("[Watch] Bot exited cleanly.", flush=True)
    except subprocess.TimeoutExpired:
        print(f"[Watch] Bot did not respond in {RESTART_GRACE_SEC}s, killing.", flush=True)
        proc.kill()
        proc.wait()


def _regenerate_ledger() -> None:
    """Runs reconcile.py to regenerate data/ledger.jsonl.

    The ledger cross-references the bot's journal with MT5 history and produces
    the reconciled SOURCE OF TRUTH (1 row per trade, verified P&L). It is
    regenerated before every push so the session uploaded to GitHub already
    includes the ledger, ready to audit with no manual work.

    The bot is stopped when this runs (push_session_data is called after
    stopping/restarting) → MT5 is free. Best-effort: on failure, log and continue.
    """
    try:
        rec = subprocess.run(
            [sys.executable, "reconcile.py", "--quiet"],
            cwd=REPO_DIR, capture_output=True, text=True, timeout=180,
        )
        if rec.returncode == 0:
            print("[Watch] reconciled ledger regenerated.", flush=True)
        else:
            print(f"[Watch] reconcile.py failed (rc={rec.returncode}): "
                  f"{(rec.stderr or '')[:200]}", flush=True)
    except Exception as e:
        print(f"[Watch] error running reconcile.py: {e}", flush=True)


def _push_session_data() -> None:
    """Uploads data/trade_events.jsonl + ledger + journal to GitHub if changed.

    Replicates the behavior of the original run_bot.bat (which only ran when
    the bot exited). With the watcher the bot can run for days without stopping,
    so without this the logs would never be uploaded and we could not analyze
    the session. We call this function after every bot stop/restart.

    Before uploading, regenerates the reconciled ledger (reconcile.py).
    """
    _regenerate_ledger()
    files = [
        "data/trade_events.jsonl",
        "data/ledger.jsonl",
        "data/trade_events_TEST.jsonl",
        "data/trade_journal.csv",
        "data/trade_journal_TEST.csv",
    ]
    try:
        for f in files:
            _git("add", "-f", f)  # -f in case data/ is in .gitignore
        # Nothing to commit?
        diff = _git("diff", "--cached", "--quiet")
        if diff.returncode == 0:
            return  # no changes

        from datetime import datetime
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        msg = _git("commit", "-m", f"data: session {ts}")
        if msg.returncode != 0:
            print(f"[Watch] git commit failed: {msg.stderr}", flush=True)
            return
        # Pull --rebase before the push: if the remote repo advanced (e.g. a new
        # fix), rebase our data onto the new code instead of being rejected
        # with a non-fast-forward error.
        _git("pull", "--rebase", "origin", "main")
        push = _git("push", "origin", "main")
        if push.returncode != 0:
            print(f"[Watch] git push failed: {push.stderr}", flush=True)
        else:
            print(f"[Watch] session data uploaded to GitHub.", flush=True)
    except Exception as e:
        print(f"[Watch] _push_session_data error: {e}", flush=True)


def main() -> int:
    if not MAIN_PY.exists():
        print(f"[Watch] Cannot find {MAIN_PY}", flush=True)
        return 1

    # Initial fetch to get a clear reference of the remote
    _git("fetch", "origin", "main")
    last_local  = _local_head()
    last_remote = _remote_head()
    print(f"[Watch] HEAD local={last_local[:8]} remote={last_remote[:8]}", flush=True)
    if last_local != last_remote:
        print("[Watch] Local is out of date — pull before starting.", flush=True)
        _git("pull", "--ff-only", capture=False)
        last_local = _local_head()
        last_remote = _remote_head()

    proc = _spawn_bot()
    last_check = time.time()

    try:
        while True:
            # If the bot died unexpectedly, relaunch it
            if proc.poll() is not None:
                print(f"[Watch] Bot exited with code {proc.returncode}. "
                      f"Relaunching in {RELAUNCH_DELAY_SEC}s.", flush=True)
                _push_session_data()  # upload data before relaunching
                time.sleep(RELAUNCH_DELAY_SEC)
                proc = _spawn_bot()
                continue

            # Every POLL_SEC seconds, check for new commits
            now = time.time()
            if now - last_check >= POLL_SEC:
                last_check = now
                _git("fetch", "origin", "main")
                remote = _remote_head()
                if remote != last_remote:
                    print(f"[Watch] New commit detected: {last_remote[:8]} -> "
                          f"{remote[:8]}. Restarting.", flush=True)
                    _stop_bot(proc)
                    _push_session_data()  # upload data before the pull
                    pull = _git("pull", "--ff-only")
                    print(pull.stdout, end="", flush=True)
                    if pull.returncode != 0:
                        print(f"[Watch] git pull failed:\n{pull.stderr}", flush=True)
                        # Relaunch anyway with whatever code is present
                    # _push_session_data() may have created and pushed a new
                    # commit. Refresh both baselines from the actual refs so
                    # our own upload is not detected as a remote change on the
                    # next poll, which would restart the bot every minute.
                    last_local = _local_head()
                    last_remote = _remote_head()
                    proc = _spawn_bot()

            time.sleep(2)
    except KeyboardInterrupt:
        print("\n[Watch] Ctrl+C — shutting down bot.", flush=True)
        _stop_bot(proc)
        _push_session_data()
        return 0


if __name__ == "__main__":
    sys.exit(main())

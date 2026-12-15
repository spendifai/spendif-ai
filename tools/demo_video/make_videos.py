#!/usr/bin/env python3
"""Make the three product videos end to end (documents/03_marketing/10_video_flussi.md):
for each video and language, the demo database, the app on it, the
recording and the edit.

The app never sees the user's data: it runs with HOME pointed at a scratch
folder, so its logs, its settings files and its database all live there;
the only thing taken from the real home is the local model, linked
read-only into the scratch folder's model directory. The port is a free one,
never 8501, so an installed app keeps running undisturbed.

Usage:
  python tools/demo_video/make_videos.py WORK_DIR OUT_DIR [--videos A B C] [--langs it en]
  python tools/demo_video/make_videos.py WORK_DIR serve VIDEO LANG   (prepare and serve only, to look around)
APP_PYTHON (default: the venv of the main checkout) runs the app; the
recorder runs with the Python that has Playwright (this one).
"""
from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
REAL_MODEL = Path.home() / ".spendifai" / "models" / "google_gemma-3-12b-it-Q4_K_M.gguf"
DEFAULT_APP_PYTHON = "/Users/lcorsaro/Documents/Progetti/PERSONALE/Spendif-ai/sw_artifacts/.venv/bin/python"
# The account names per language, as a person would write them.
ACCOUNTS = {"it": ("Conto corrente", "Carta di credito"), "en": ("Current account", "Credit card")}
SLUGS = {"A": "conferma-spesa", "B": "import", "C": "primo-uso"}


def demo_env(work: Path, db: Path) -> dict[str, str]:
    """The environment the app and its helpers run in: a scratch home with
    the model linked in, the demo database, nothing of the user's.

    Args:
        work: the scratch folder of this video and language.
        db: the demo database file.
    """
    home = work / "home"
    models = home / ".spendifai" / "models"
    models.mkdir(parents=True, exist_ok=True)
    link = models / REAL_MODEL.name
    if not link.exists():
        link.symlink_to(REAL_MODEL)
    env = dict(os.environ)
    env.update({"HOME": str(home), "SPENDIFAI_DB": f"sqlite:///{db}", "STREAMLIT_BROWSER_GATHER_USAGE_STATS": "false",
                "SPENDIFAI_VOICE_MODELS": str(home / "voice_models_none")})
    return env


def prepare(video: str, lang: str, work: Path, app_python: str, today: date) -> tuple[Path, dict[str, str], list[Path]]:
    """Build the statements and the database of one video.

    Args:
        video: "A", "B" or "C".
        lang: "it" or "en".
        work: the scratch folder of this video and language, emptied first.
        app_python: the Python of the app's environment.
        today: the day the statements are made on.

    Returns:
        The database, the environment to run the app in, the statements the
        recording uploads (none for A and C).
    """
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    db = work / "demo.db"
    env = demo_env(work, db)
    account, card = ACCOUNTS[lang]
    files = []
    for kind, name in (("account", "estratto_conto" if lang == "it" else "bank_statement"),
                       ("card", "carta_di_credito" if lang == "it" else "credit_card")):
        path = work / f"{name}.csv"
        subprocess.run([sys.executable, str(HERE / "make_demo_statement.py"), str(path), "--kind", kind, "--lang", lang,
                        "--today", today.isoformat()], check=True)
        files.append(path)
    cmd = [app_python, str(HERE / "prepare_demo_db.py"), str(db), str(env["HOME"] + "/.spendifai/models/" + REAL_MODEL.name),
           "--lang", lang]
    if video == "C":
        cmd.append("--fresh")
    else:
        cmd += ["--account", f"{account}:in_and_out", "--account", f"{card}:payments"]
    if video == "A":
        cmd += ["--cash", "--import", f"{account}={files[0]}"]
    subprocess.run(cmd, check=True, env=env, cwd=REPO)
    return db, env, files if video == "B" else []


def free_port() -> int:
    """A port nobody listens on, from the system."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def serve(env: dict[str, str], app_python: str, work: Path) -> tuple[subprocess.Popen, str]:
    """Start the app on a free port and wait until it answers.

    Args:
        env: the demo environment.
        app_python: the Python of the app's environment.
        work: where the server's output is written (server.log).

    Returns:
        The server process and its URL.
    """
    port = free_port()
    with open(work / "server.log", "w") as log:     # the child keeps its own copy of the handle
        proc = subprocess.Popen([app_python, "-m", "streamlit", "run", str(REPO / "app.py"), "--global.developmentMode=false",
                                 "--server.port", str(port), "--server.headless", "true", "--server.fileWatcherType", "none",
                                 "--browser.gatherUsageStats", "false"], env=env, cwd=REPO, stdout=log, stderr=subprocess.STDOUT)
    url = f"http://127.0.0.1:{port}"
    for _ in range(120):
        try:
            urllib.request.urlopen(url + "/_stcore/health", timeout=2)
            return proc, url
        except OSError:
            time.sleep(1)
    proc.terminate()
    raise RuntimeError(f"the app did not start, see {work / 'server.log'}")


def make_one(video: str, lang: str, work_root: Path, out_dir: Path, app_python: str, today: date) -> None:
    """Prepare, record and edit one video in one language.

    Args:
        video: "A", "B" or "C".
        lang: "it" or "en".
        work_root: the scratch folder; this video works in WORK/<video>_<lang>.
        out_dir: where the finished files go.
        app_python: the Python of the app's environment.
        today: the day the statements are made on.
    """
    work = work_root / f"{video}_{lang}"
    _db, env, files = prepare(video, lang, work, app_python, today)
    proc, url = serve(env, app_python, work)
    try:
        subprocess.run([sys.executable, str(HERE / "record.py"), video, url, str(work / "rec"), lang, *map(str, files)], check=True)
    finally:
        proc.terminate()
        proc.wait(timeout=30)
    subprocess.run([sys.executable, str(HERE / "make_video.py"), video, str(work / "rec"), lang, str(out_dir),
                    f"spendifai-{video}-{SLUGS[video]}-{lang}"], check=True)


def main() -> None:
    """Command line: all the videos asked for, or one app served to look at."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("work", type=Path, help="scratch folder (databases, recordings)")
    parser.add_argument("out", help="output folder, or 'serve'")
    parser.add_argument("serve_args", nargs="*", help="with 'serve': VIDEO LANG")
    parser.add_argument("--videos", nargs="+", default=["A", "B", "C"])
    parser.add_argument("--langs", nargs="+", default=["it", "en"])
    parser.add_argument("--today", type=date.fromisoformat, default=date.today())
    args = parser.parse_args()
    app_python = os.environ.get("APP_PYTHON", DEFAULT_APP_PYTHON)
    if args.out == "serve":
        video, lang = args.serve_args
        work = args.work / f"{video}_{lang}"
        _db, env, files = prepare(video, lang, work, app_python, args.today)
        proc, url = serve(env, app_python, work)
        print(url, *files, flush=True)
        proc.wait()
        return
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    for video in args.videos:
        for lang in args.langs:
            make_one(video, lang, args.work, out_dir, app_python, args.today)


if __name__ == "__main__":
    main()

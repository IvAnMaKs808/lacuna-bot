"""FastAPI wrapper that runs the LACUNA Telegram bot in a child process.

Why a child process?
- The deploy tool launches us via `fastapi run main.py`, which keeps the
  FastAPI[standard] CLI loaded (~80 MB).
- Running the bot inline would push the FastAPI process over the 256 MB
  machine limit (we OOM'd at ~140 MB rss in tests).
- Spawning the bot as a separate Python process keeps each process small.

Bot env vars (BOT_TOKEN, ADMIN_SECRET, DB_PATH) are read from a `.env`
file shipped with the image. We export them into the parent environment
so the child process inherits them.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

log = logging.getLogger("lacuna.app")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s · %(levelname)s · %(name)s · %(message)s",
)


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        v = v.strip().strip('"').strip("'")
        if k.strip() and k.strip() not in os.environ:
            os.environ[k.strip()] = v


_load_dotenv(Path(__file__).parent / ".env")
_load_dotenv(Path("/data/.env"))


_proc: subprocess.Popen | None = None


_LOG_PATH = Path("/tmp/bot.log")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _proc
    log.info("Starting bot subprocess…")
    bot_path = str(Path(__file__).parent / "bot.py")
    log.info(
        "BOT_TOKEN set=%s, ADMIN_SECRET set=%s, DB_PATH=%s",
        bool(os.environ.get("BOT_TOKEN")),
        bool(os.environ.get("ADMIN_SECRET")),
        os.environ.get("DB_PATH"),
    )
    _LOG_PATH.write_text("starting\n")
    f = _LOG_PATH.open("a")
    _proc = subprocess.Popen(
        [sys.executable, "-u", bot_path],
        env=os.environ.copy(),
        stdout=f,
        stderr=subprocess.STDOUT,
    )
    log.info("Bot subprocess pid=%s", _proc.pid)
    try:
        yield
    finally:
        if _proc and _proc.poll() is None:
            log.info("Stopping bot subprocess (pid=%s)…", _proc.pid)
            try:
                _proc.send_signal(signal.SIGTERM)
                _proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                _proc.kill()


app = FastAPI(title="LACUNA Bot", lifespan=lifespan)


@app.get("/")
def root() -> dict:
    alive = _proc is not None and _proc.poll() is None
    return {
        "service": "LACUNA Telegram bot",
        "bot": "@lacuna_studio_bot",
        "site": "https://makstheonly.ru/portfolio/3",
        "status": "running" if alive else "stopped",
        "pid": _proc.pid if _proc else None,
    }


@app.get("/healthz")
def healthz() -> dict:
    alive = _proc is not None and _proc.poll() is None
    return {"ok": alive}


@app.get("/debug/log")
def debug_log() -> dict:
    if not _LOG_PATH.exists():
        return {"log": ""}
    return {
        "log": _LOG_PATH.read_text()[-4000:],
        "exit_code": _proc.poll() if _proc else None,
    }

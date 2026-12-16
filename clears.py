import asyncio
import json
import os
import signal
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).with_name("forensics") / "image_forensics.py"
MAX_PX = 3_000_000  # RAM guard: one check peaks near 360 MB at 2.7 MP; 1080p screenshots are 2.1 MP
MAX_BYTES = 15 * 2**20
MAX_IMAGES = 5
TIMEOUT = 600
CPU_SHARE = 0.5  # share of each second the check may run; lower it if the host still flags high CPU
ONE_THREAD = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}
WELCOME_LOOKBACK = 200  # ponytail: messages searched back for the welcome ping; older pings are missed
lock = asyncio.Semaphore(1)  # one check at a time, so RAM peaks never add up


def is_welcome_reply(message, ref, bot_id, welcome_channel_id):
    """ref is the bot's welcome message in the welcome channel, and it pinged the author of message."""
    return (message.channel.id == welcome_channel_id and ref.author.id == bot_id
            and ref.content.startswith("Welcome ") and message.author.id in [m.id for m in ref.mentions])


def images(attachments):
    return [a for a in attachments if (a.content_type or "").startswith("image/") and a.size <= MAX_BYTES
            and (a.width or 0) * (a.height or 0) <= MAX_PX][:MAX_IMAGES]


def verdict(r):
    worst = max(r["edited_percent"], r["ai_generated_percent"])
    return "likely faked" if worst >= 80 else "check by hand" if worst >= 40 else "no signs found"


def summary(r):
    c = r["clears"]
    if not c or not c["found"]:
        return "no \"Your clears\" line"
    return f"Your clears: {c['raw']}: {verdict(r)} (edited {r['edited_percent']:.0f}%, AI {r['ai_generated_percent']:.0f}%)"


def report(r, who, url):
    c = r["clears"]
    prefix = f'"Your clears: {c["raw"]}": '
    found = [s.removeprefix(prefix) for s in r["edit_evidence"] + r["ai_evidence"] if not s.startswith("No EXIF at all")]
    notes = [n for n in c["notes"] if not n.startswith("Leaderboard values read")]
    text = f"🔎 Clears check on {who}'s reply ({url})\n{summary(r)}" + "".join(f"\n• {s}" for s in found[:4] + notes)
    return text[:2000]


async def throttle(proc):
    # ponytail: pause/resume duty cycle caps average CPU (Linux only); a cgroup quota would be exact but needs root
    try:
        while True:
            await asyncio.sleep(CPU_SHARE)
            proc.send_signal(signal.SIGSTOP)
            try:
                await asyncio.sleep(1 - CPU_SHARE)
            finally:
                proc.send_signal(signal.SIGCONT)
    except ProcessLookupError:
        pass


async def check(data, suffix):
    """Run the forensics tool on one image in its own low-priority process, so its RAM is freed when it ends."""
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as f:
        f.write(data)
    try:
        async with lock:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, str(SCRIPT), "--json", "--no-report", f.name,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env={**os.environ, **ONE_THREAD},
                preexec_fn=(lambda: os.nice(19)) if hasattr(os, "nice") else None)
            pacer = asyncio.create_task(throttle(proc)) if hasattr(signal, "SIGSTOP") else None
            try:
                out, err = await asyncio.wait_for(proc.communicate(), TIMEOUT)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                raise
            finally:
                if pacer:
                    pacer.cancel()
        results = json.loads(out or b"[]")
        if not results:
            raise RuntimeError(err.decode(errors="replace").strip()[-300:] or f"exit code {proc.returncode}")
        return results[0]
    finally:
        Path(f.name).unlink(missing_ok=True)

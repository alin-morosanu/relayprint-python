"""A minimal Relay Print agent for Linux/macOS: shares this machine's CUPS printers with your
account and prints the jobs sent to them, much like the desktop client does but with no window.

    pip install relayprint
    RELAYPRINT_API_KEY=rp_... python agent.py

Runs until Ctrl+C. Keep the computer id in ~/.relayprint-agent so restarts reuse it.
"""

import json
import os
import platform
import signal
import socket
import subprocess
import tempfile
import time
from pathlib import Path

import httpx

from relayprint import JobState, PrinterReport, RelayPrint, RelayPrintError

STATE_FILE = Path.home() / ".relayprint-agent"
POLL_SECONDS = 3
VERSION = "example-agent/1.0"


def cups_printers():
    """Printers known to CUPS, via lpstat."""
    out = subprocess.run(["lpstat", "-e"], capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"}).stdout
    default = subprocess.run(["lpstat", "-d"], capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"}).stdout
    default_name = default.split(":", 1)[1].strip() if ":" in default else ""
    return [PrinterReport(name=n, description=n.replace("_", " "), default=(n == default_name)) for n in out.split()]


def print_file(printer, path, copies, raw):
    cmd = ["lp", "-d", printer, "-n", str(copies)]
    if raw:
        cmd += ["-o", "raw"]
    subprocess.run(cmd + [str(path)], check=True, capture_output=True, text=True)


def handle(rp, job):
    rp.agent.update_job_state(job, JobState.DOWNLOADING, client_version=VERSION)
    data = rp.agent.job_content(job)
    if job.content_type.endswith("_uri"):
        data = httpx.get(data.decode(), follow_redirects=True, timeout=60).raise_for_status().content
    raw = job.content_type.startswith("raw")
    with tempfile.NamedTemporaryFile(suffix=".bin" if raw else ".pdf", delete=False) as f:
        f.write(data)
    try:
        if rp.agent.update_job_state(job, JobState.PRINTING, client_version=VERSION).get("cancelled"):
            return
        print_file(job.printer_name, f.name, job.qty, raw)
        rp.agent.update_job_state(job, JobState.DONE, client_version=VERSION)
    finally:
        os.unlink(f.name)


def main():
    rp = RelayPrint()
    saved = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    computer = rp.agent.hello(name=platform.node(), hostname=socket.gethostname(), os=platform.system().lower(),
                              version=VERSION, computer_id=saved.get("computer_id"))
    STATE_FILE.write_text(json.dumps({"computer_id": computer.id}))
    print(f"Connected as computer {computer.id} ({computer.name}) to {rp.base_url}")

    running = True

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    last_report = 0.0
    while running:
        try:
            if time.monotonic() - last_report > 60:  # refresh the printer list every minute
                printers = rp.agent.report_printers(computer, cups_printers())
                print("Sharing:", ", ".join(p.name for p in printers) or "(no printers)")
                last_report = time.monotonic()
            for job in rp.agent.take_jobs(computer):
                print(f"Job {job.id}: {job.title!r} -> {job.printer_name}")
                try:
                    handle(rp, job)
                except Exception as e:  # report the failure, keep the agent alive
                    rp.agent.update_job_state(job, JobState.ERROR, message=str(e)[:300], client_version=VERSION)
        except RelayPrintError as e:
            print("Server problem, retrying:", e)
        time.sleep(POLL_SECONDS)

    rp.agent.bye(computer)
    rp.close()


if __name__ == "__main__":
    main()

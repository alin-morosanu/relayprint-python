# relayprint

Python client for the [Relay Print](https://relayprint.lolaswebdev.co.uk) API. Send PDFs, raw printer data (ZPL, ESC/POS, PCL…) and test pages from your Python code to printers on other computers, and follow each job until it has printed.

```python
from relayprint import RelayPrint

with RelayPrint("rp_your_api_key") as rp:
    printer = rp.find_printer("Office LaserJet")
    job_id = rp.printjobs.print_pdf(printer, "invoice.pdf")
    job = rp.printjobs.wait(job_id)          # raises JobFailedError if it fails
    print(job.state)                         # done
```

- Covers the whole API: printing, jobs, computers, printers, API keys, webhooks, administration and the print-agent protocol
- Sync (`RelayPrint`) and asyncio (`AsyncRelayPrint`) clients with the same methods
- Typed models (`PrintJob`, `Printer`, `JobState`…) with `datetime` helpers
- Clear exceptions per HTTP status, plus automatic retries for safe requests (never for new print jobs)
- Webhook parsing and verification
- A `relayprint` command for the terminal

## How Relay Print works

1. On each computer that has printers, install the **Relay Print desktop client** (from the Downloads page of the dashboard) and sign in. Its printers show up in your account.
2. Your software uses this library with an **API key** to send print jobs to those printers.
3. The desktop client receives each job, prints it and reports back: `new` → `sent_to_client` → `downloading` → `printing` → `done` (or `error`/`cancelled`).

## Install

```sh
pip install relayprint
```

Python 3.9 or newer. The only dependency is [httpx](https://www.python-httpx.org).

## Authentication

Create an API key in the dashboard (**API keys** page) and pass it in, or set `RELAYPRINT_API_KEY`:

```python
rp = RelayPrint("rp_...")                 # explicit
rp = RelayPrint()                         # from RELAYPRINT_API_KEY
```

The client connects to the hosted service at `https://relayserver.lolaswebdev.co.uk` by default. For a self-hosted server, pass `base_url=` or set `RELAYPRINT_BASE_URL`.

You can also sign in with an email and password, which is handy for admin scripts. The session lasts 30 days:

```python
rp = RelayPrint()
rp.login("you@example.com", "password")
...
rp.logout()
```

## Printing

```python
printer = rp.find_printer("Zebra ZD420")        # by name or description, case-insensitive
printer = rp.find_printer(default=True, online=True)
printer = rp.printers.get(17)                     # or use ids directly: every method takes an id or an object

rp.printjobs.print_pdf(printer, "invoice.pdf")                     # path
rp.printjobs.print_pdf(printer, pdf_bytes, title="Invoice 1001", qty=2)
with open("label.pdf", "rb") as f:
    rp.printjobs.print_pdf(printer, f)                              # open file

rp.printjobs.print_raw(printer, "^XA^FO50,50^ADN,36,20^FDHello^FS^XZ")   # ZPL as text
rp.printjobs.print_raw(printer, escpos_bytes, title="Receipt")

rp.printjobs.print_url(printer, "https://example.com/files/report.pdf")  # the printing computer downloads it
rp.printjobs.print_url(printer, "https://example.com/label.zpl", raw=True)

rp.printjobs.print_test_page(printer)
```

Each call returns the new job's id. Documents are limited to about 75 MB. Use `print_url` for anything larger.

### Following a job

```python
job = rp.printjobs.wait(job_id, timeout=120, on_change=lambda j: print(j.state, j.message))
job.state            # JobState.DONE
job.succeeded        # True

rp.printjobs.get(job_id)          # current state
rp.printjobs.states(job_id)       # full history: [JobStateEvent(state=new...), ...]
rp.printjobs.cancel(job_id)       # only before it starts printing

for job in rp.printjobs.iterate(limit=500):     # newest first, paged for you
    print(job.id, job.title, job.state, job.created_at)
```

`wait()` raises `JobFailedError` if the job ends as `error` or `cancelled` (pass `raise_on_failure=False` to get the job back instead), and `JobTimeoutError` if the job hasn't finished by `timeout`. Both carry the job as `.job`.

## Computers and printers

```python
for c in rp.computers.list():
    print(c.name, c.os, c.state, c.last_seen_at)
    for p in rp.computers.printers(c):
        print("  ", p.name, p.state, "default" if p.default else "")

p = rp.printers.get(17)
p.online, p.shared, p.can_print
```

## Async

```python
import asyncio
from relayprint import AsyncRelayPrint

async def main():
    async with AsyncRelayPrint("rp_...") as rp:
        printer = await rp.find_printer(default=True)
        job_id = await rp.printjobs.print_pdf(printer, "invoice.pdf")
        await rp.printjobs.wait(job_id)
        async for job in rp.printjobs.iterate(limit=10):
            print(job.id, job.state)

asyncio.run(main())
```

## Errors

Every error derives from `relayprint.RelayPrintError`:

| Exception | When |
|---|---|
| `ConnectionError` | The server couldn't be reached (DNS, refused, TLS, timeout) |
| `BadRequestError` (400) | Refused input: unknown or unshared printer, invalid content, a job that can't be cancelled… |
| `AuthenticationError` (401) | Missing, unknown or revoked key, wrong password, expired session |
| `PermissionDeniedError` (403) | Suspended account, sign-ups closed, admin-only call |
| `NotFoundError` (404) | No such printer, job, computer… in this account |
| `PayloadTooLargeError` (413) | Body over the server's 100 MB limit |
| `ServerError` (5xx) | The server, or a proxy in front of it, failed |
| `JobFailedError` / `JobTimeoutError` | Raised by `printjobs.wait()` |

API errors carry `.status_code`, `.message` (the server's explanation) and `.body`.

```python
try:
    rp.printjobs.print_pdf(17, "x.pdf")
except relayprint.BadRequestError as e:
    print("Refused:", e.message)
```

GET, PUT and DELETE requests are retried (twice by default) on connection errors and HTTP 429/502/503/504. POST requests, including new print jobs, are never retried, so a job is never printed twice. Change this with `RelayPrint(max_retries=...)`. The `timeout=` setting is passed to httpx.

## Webhooks

Have the server notify you instead of polling:

```python
hook = rp.webhooks.create("https://your.app/relayprint", secret="long-random-string", events=["printjobs"])
rp.webhooks.test(hook)
rp.webhooks.list()        # includes how the last delivery went
rp.webhooks.delete(hook)
```

Each delivery is a JSON list of events, with your secret in the `X-Relay-Webhook-Secret` header. To receive them, with Flask for example:

```python
from relayprint.webhooks import parse_webhook, WebhookVerificationError

@app.post("/relayprint")
def relayprint_hook():
    try:
        events = parse_webhook(request.get_data(), request.headers, secret=SECRET)
    except WebhookVerificationError:
        abort(401)
    for e in events:
        if e.event == "printjob.state":
            update_order(e.print_job_id, e.state)
        elif e.event in ("computer.connected", "computer.disconnected"):
            alert(e.data["name"], e.state)
    return "", 204
```

## Live updates

Or keep one connection open and get every change as it happens (Server-Sent Events). No public URL is needed:

```python
for ev in rp.events():                  # reconnects by itself; a "ready" event follows every (re)connect
    if ev.event == "printjob.state":
        print(ev.print_job_id, ev.state)
    elif ev.event in ("computer.connected", "computer.disconnected"):
        print(ev.computer_id, ev.state)
```

`async for ev in arp.events():` works the same with `AsyncRelayPrint`. Other events are `computer.updated`, `computer.deleted` and `printers.updated`. Print agents pass `computer=` to stay marked as connected while listening, and administrators can pass `all_accounts=True`.

## Your account and API keys

```python
rp.whoami()                                   # account + counts of computers, printers, jobs
rp.account.get()
rp.account.update(name="Shop floor")
rp.account.update(password="new-password", current_password="old-password")

key = rp.account.api_keys.create("warehouse script")     # "rp_..." — store it safely
rp.account.api_keys.list()
rp.account.api_keys.revoke(key)
```

## Administration

These methods need an admin account. For anyone else they raise `PermissionDeniedError`.

```python
rp.admin.stats()                                       # accounts, connected computers, jobs in 24h…
rows = rp.admin.accounts.list()                        # [AccountSummary(account=..., computers=2, ...)]
new = rp.admin.accounts.create("ops@example.com", name="Ops")   # new.password (generated), new.api_key
rp.admin.accounts.get(new.id)                          # keys, computers, printers
rp.admin.accounts.update(new.id, role="admin")
rp.admin.accounts.suspend(new.id); rp.admin.accounts.unsuspend(new.id)
rp.admin.accounts.create_api_key(new.id, "made for Ops")
rp.admin.revoke_api_key("rp_...")
rp.admin.accounts.delete(new.id)

rp.admin.computers.list()                              # every computer with its owner and printers
rp.admin.settings.update(allow_signup=False, contact_email="help@example.com")

rp.admin.downloads.upload("Relay-Print-0.2.0-mac.dmg", "dist/Relay-Print-0.2.0-mac.dmg")
rp.downloads()                                         # public list of installers
rp.download("Relay-Print-0.2.0-mac.dmg", to="~/Downloads")
```

## Building your own print agent

`rp.agent` speaks the protocol the desktop client uses, so you can write your own agent, for example a headless Raspberry Pi next to a label printer:

```python
from relayprint import RelayPrint, PrinterReport

rp = RelayPrint("rp_...")
computer = rp.agent.hello(name="Warehouse Pi", hostname="pi-01", os="linux", version="my-agent/1.0")
rp.agent.report_printers(computer, [PrinterReport(name="zebra", description="Zebra ZD420", default=True)])

while True:
    for job in rp.agent.take_jobs(computer):        # also keeps the computer "connected"
        data = rp.agent.job_content(job)
        rp.agent.update_job_state(job, "printing")
        send_to_printer(data)
        rp.agent.update_job_state(job, "done")
    time.sleep(3)
```

For a complete agent that prints through CUPS, see [`examples/agent.py`](examples/agent.py).

## Command line

```sh
export RELAYPRINT_API_KEY=rp_...
relayprint printers
relayprint print "Office LaserJet" invoice.pdf --wait
relayprint print 17 label.zpl --raw
relayprint print 17 --test-page
relayprint jobs --limit 20
relayprint job 42
relayprint cancel 42
relayprint whoami --json
```

## Development

```sh
uv venv && uv pip install -e ".[test]"
pytest
```

The integration tests start a real `relay-print-server` with a throwaway data folder. They look for the program in `RELAYPRINT_SERVER_BIN`, in `../relayprint-server/target/release/`, or on your `PATH`. Without it, only the offline unit tests run.

## License

MIT

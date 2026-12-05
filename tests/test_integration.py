"""End-to-end tests against a real relay-print-server (see conftest.py)."""

import base64

import pytest

import relayprint
from relayprint import AsyncRelayPrint, JobState, PrinterReport, RelayPrint

from .conftest import ADMIN_EMAIL, ADMIN_PASSWORD

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


@pytest.fixture(scope="module")
def admin(server):
    rp = RelayPrint(base_url=server, max_retries=0)
    rp.login(ADMIN_EMAIL, ADMIN_PASSWORD)
    yield rp
    rp.close()


@pytest.fixture(scope="module")
def user(admin, server):
    created = admin.admin.accounts.create("user@test.invalid", name="Test User", password="user-password-1")
    rp = RelayPrint(created.api_key, base_url=server, max_retries=0)
    yield rp
    rp.close()


@pytest.fixture(scope="module")
def agent_setup(user):
    """A fake computer with two printers, registered through the agent protocol."""
    comp = user.agent.hello(name="Test PC", hostname="test-pc", os="linux", version="test")
    printers = user.agent.report_printers(comp, [
        PrinterReport(name="Laser", description="Office Laser", default=True),
        PrinterReport(name="Zebra", description="Label printer", shared=True),
        PrinterReport(name="Private", description="Not shared", shared=False),
    ])
    return comp, {p.name: p for p in printers}


def test_public_endpoints(server):
    with RelayPrint(base_url=server) as rp:
        assert rp.ping()
        info = rp.info()
        assert info.service and info.version
        assert rp.downloads() == []
        with pytest.raises(relayprint.AuthenticationError):
            rp.whoami()


def test_bad_key(server):
    with RelayPrint("rp_nope", base_url=server) as rp:
        with pytest.raises(relayprint.AuthenticationError):
            rp.printers.list()


def test_wrong_password(server):
    with RelayPrint(base_url=server) as rp:
        with pytest.raises(relayprint.AuthenticationError):
            rp.login(ADMIN_EMAIL, "wrong-password")


def test_whoami_and_account(user):
    me = user.whoami()
    assert me.account.email == "user@test.invalid" and me.account.role == "user"
    assert user.account.get().name == "Test User"
    assert user.account.update(name="Renamed").name == "Renamed"
    with pytest.raises(relayprint.BadRequestError):
        user.account.update(email="new@test.invalid")  # needs current_password


def test_api_keys(user):
    key = user.account.api_keys.create("ci")
    assert key.startswith("rp_")
    assert any(k.key == key for k in user.account.api_keys.list())
    user.account.api_keys.revoke(key)
    assert next(k for k in user.account.api_keys.list() if k.key == key).revoked
    with RelayPrint(key, base_url=user.base_url) as revoked:
        with pytest.raises(relayprint.AuthenticationError):
            revoked.whoami()


def test_computers_and_printers(user, agent_setup):
    comp, printers = agent_setup
    assert user.computers.get(comp).connected
    assert {p.name for p in user.computers.printers(comp)} == {"Laser", "Zebra", "Private"}
    assert user.find_printer("office laser").id == printers["Laser"].id
    assert user.find_printer(default=True).name == "Laser"
    with pytest.raises(relayprint.NotFoundError):
        user.find_printer("nope")
    with pytest.raises(relayprint.NotFoundError):
        user.printers.get(999999)


def test_full_print_flow(user, agent_setup):
    _, printers = agent_setup
    job_id = user.printjobs.print_pdf(printers["Laser"], PDF, title="Invoice 1", qty=2)
    job = user.printjobs.get(job_id)
    assert job.state is JobState.NEW and job.qty == 2 and job.printer_name == "Laser"

    # The agent side picks it up, downloads it and reports progress.
    comp = agent_setup[0]
    taken = user.agent.take_jobs(comp)
    assert [j.id for j in taken] == [job_id] and taken[0].state is JobState.SENT_TO_CLIENT
    assert user.agent.job_content(job_id) == PDF
    user.agent.update_job_state(job_id, "printing")
    user.agent.update_job_state(job_id, JobState.DONE, message="ok", client_version="test")

    final = user.printjobs.wait(job_id, timeout=5, poll_interval=0.1)
    assert final.succeeded
    assert [e.state for e in user.printjobs.states(job_id)] == [JobState.NEW, JobState.SENT_TO_CLIENT, JobState.PRINTING, JobState.DONE]


def test_raw_url_and_test_page(user, agent_setup):
    comp, printers = agent_setup
    raw_id = user.printjobs.print_raw(printers["Zebra"], "^XA^FDHello^FS^XZ", title="Label")
    url_id = user.printjobs.print_url(printers["Laser"], "https://example.com/doc.pdf")
    tp_id = user.printjobs.print_test_page(printers["Laser"])
    taken = {j.id: j for j in user.agent.take_jobs(comp)}
    assert set(taken) >= {raw_id, url_id, tp_id}
    assert user.agent.job_content(raw_id) == b"^XA^FDHello^FS^XZ"
    assert user.agent.job_content(url_id) == b"https://example.com/doc.pdf"
    assert user.agent.job_content(tp_id).startswith(b"%PDF")
    assert taken[tp_id].content_type == "pdf_base64"


def test_failure_and_cancel(user, agent_setup):
    comp, printers = agent_setup
    fail_id = user.printjobs.print_pdf(printers["Laser"], PDF)
    user.agent.take_jobs(comp)
    user.agent.update_job_state(fail_id, "error", message="Paper jam")
    with pytest.raises(relayprint.JobFailedError, match="Paper jam"):
        user.printjobs.wait(fail_id, timeout=5, poll_interval=0.1)

    cancel_id = user.printjobs.print_pdf(printers["Laser"], PDF)
    user.printjobs.cancel(cancel_id)
    assert user.printjobs.get(cancel_id).state is JobState.CANCELLED
    assert user.agent.update_job_state(cancel_id, "printing") == {"cancelled": True}
    with pytest.raises(relayprint.BadRequestError):
        user.printjobs.cancel(cancel_id)


def test_unshared_printer_refused(user, agent_setup):
    with pytest.raises(relayprint.BadRequestError, match="shared"):
        user.printjobs.print_test_page(agent_setup[1]["Private"])


def test_job_listing(user):
    newest_first = user.printjobs.list(limit=3)
    assert len(newest_first) == 3 and newest_first[0].id > newest_first[1].id
    assert len(list(user.printjobs.iterate(page_size=2))) == len(user.printjobs.list(limit=1000))


def test_webhooks(user):
    hook = user.webhooks.create("https://example.invalid/hook", secret="s3cret", events=["printjobs"])
    assert hook.events == ["printjobs"] and hook.secret == "s3cret"
    assert any(h.id == hook.id for h in user.webhooks.list())
    user.webhooks.test(hook)
    user.webhooks.delete(hook)
    assert all(h.id != hook.id for h in user.webhooks.list())
    with pytest.raises(relayprint.BadRequestError):
        user.webhooks.create("ftp://nope")


def test_admin(admin, user, tmp_path):
    with pytest.raises(relayprint.PermissionDeniedError):
        user.admin.stats()
    stats = admin.admin.stats()
    assert stats.accounts >= 2
    rows = admin.admin.accounts.list()
    uid = next(r.account.id for r in rows if r.account.email == "user@test.invalid")
    detail = admin.admin.accounts.get(uid)
    assert detail.computers and detail.printers

    extra = admin.admin.accounts.create("temp@test.invalid")
    assert extra.password and extra.api_key.startswith("rp_")
    assert admin.admin.accounts.suspend(extra.id).suspended
    with RelayPrint(extra.api_key, base_url=admin.base_url) as suspended:
        with pytest.raises(relayprint.PermissionDeniedError):
            suspended.whoami()
    admin.admin.accounts.unsuspend(extra.id)
    k = admin.admin.accounts.create_api_key(extra.id, "by admin")
    admin.admin.revoke_api_key(k)
    admin.admin.accounts.delete(extra.id)
    with pytest.raises(relayprint.NotFoundError):
        admin.admin.accounts.get(extra.id)

    assert any(c.account and c.account.id == uid for c in admin.admin.computers.list())

    s = admin.admin.settings.update(contact_email="help@test.invalid")
    assert s.contact_email == "help@test.invalid" and admin.admin.settings.get().contact_email == "help@test.invalid"

    admin.admin.downloads.upload("Relay-Print-test-mac.dmg", b"fake dmg")
    listed = admin.downloads()
    assert listed[0].name == "Relay-Print-test-mac.dmg" and listed[0].os == "macos"
    assert admin.download("Relay-Print-test-mac.dmg") == b"fake dmg"
    saved = admin.download(listed[0], to=tmp_path)
    assert saved.read_bytes() == b"fake dmg"
    admin.admin.downloads.delete("Relay-Print-test-mac.dmg")
    assert admin.downloads() == []


def test_signup_and_logout(admin, server):
    admin.admin.settings.update(allow_signup=True)
    with RelayPrint(base_url=server) as rp:
        res = rp.signup("new@test.invalid", "new-password-1", name="New")
        assert res.account.email == "new@test.invalid" and rp.whoami().account.name == "New"
        assert len(rp.account.api_keys.list()) == 1  # signup makes a first key
        rp.logout()
        with pytest.raises(relayprint.AuthenticationError):
            rp.whoami()
    admin.admin.settings.update(allow_signup=False)
    with RelayPrint(base_url=server) as rp:
        with pytest.raises(relayprint.PermissionDeniedError):
            rp.signup("x@test.invalid", "x-password-1")


async def test_async_flow(user, agent_setup):
    comp, printers = agent_setup
    async with AsyncRelayPrint(user.api_key, base_url=user.base_url, max_retries=0) as rp:
        assert (await rp.whoami()).account.email == "user@test.invalid"
        p = await rp.find_printer("Laser")
        job_id = await rp.printjobs.print_pdf(p, PDF)
        taken = await rp.agent.take_jobs(comp)
        assert job_id in [j.id for j in taken]
        await rp.agent.update_job_state(job_id, "done")
        assert (await rp.printjobs.wait(job_id, timeout=5, poll_interval=0.1)).succeeded
        ids = [j.id async for j in rp.printjobs.iterate(limit=2)]
        assert len(ids) == 2


def test_live_events(user, agent_setup):
    import threading

    comp, printers = agent_setup
    seen, ready = [], threading.Event()

    def listen():
        with RelayPrint(user.api_key, base_url=user.base_url) as rp:
            for ev in rp.events(computer=comp):
                seen.append(ev)
                ready.set()
                if ev.event == "printjob.state" and ev.state == "done":
                    return

    t = threading.Thread(target=listen, daemon=True)
    t.start()
    assert ready.wait(5) and seen[0].event == "ready"
    job_id = user.printjobs.print_pdf(printers["Laser"], PDF, title="live")
    user.agent.take_jobs(comp)
    user.agent.update_job_state(job_id, "done")
    t.join(5)
    states = [e.state for e in seen if e.event == "printjob.state" and e.print_job_id == job_id]
    assert states == ["new", "sent_to_client", "done"]
    assert all(e.account_id == user.whoami().account.id for e in seen[1:])


async def test_async_live_events(user, agent_setup):
    comp, printers = agent_setup
    async with AsyncRelayPrint(user.api_key, base_url=user.base_url) as rp:
        stream = rp.events()
        assert (await stream.__anext__()).event == "ready"
        job_id = await rp.printjobs.print_pdf(printers["Laser"], PDF)
        ev = await stream.__anext__()
        assert (ev.event, ev.print_job_id, ev.state) == ("printjob.state", job_id, "new")
        await stream.aclose()

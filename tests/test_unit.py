"""Offline tests: request building, errors, retries, models and webhook parsing."""

import base64
import json

import httpx
import pytest

import relayprint
from relayprint import JobState, PrintJob, RelayPrint, AsyncRelayPrint
from relayprint.webhooks import WebhookVerificationError, parse_webhook, verify_webhook

PDF = b"%PDF-1.4\n%test\n"


def make(handler, **kw):
    return RelayPrint("rp_test", base_url="https://print.example", http_client=httpx.Client(transport=httpx.MockTransport(handler)), **kw)


def test_auth_header_and_user_agent():
    seen = {}

    def handler(req):
        seen.update(req.headers)
        return httpx.Response(200, json=[])

    make(handler).printers.list()
    assert seen["x-api-key"] == "rp_test"
    assert seen["user-agent"].startswith("relayprint-python/")


def test_token_wins_over_key():
    seen = {}

    def handler(req):
        seen.update(req.headers)
        return httpx.Response(200, json=[])

    c = make(handler)
    c.token = "abc"
    c.printers.list()
    assert seen["authorization"] == "Bearer abc" and "x-api-key" not in seen


def test_print_pdf_body():
    body = {}

    def handler(req):
        body.update(json.loads(req.content))
        return httpx.Response(201, json=42)

    job_id = make(handler).printjobs.print_pdf(7, PDF, title="Inv", qty=2)
    assert job_id == 42
    assert body["printerId"] == 7 and body["contentType"] == "pdf_base64" and body["qty"] == 2 and body["title"] == "Inv"
    assert base64.b64decode(body["content"]) == PDF


def test_print_pdf_rejects_non_pdf():
    with pytest.raises(ValueError):
        make(lambda r: httpx.Response(201, json=1)).printjobs.print_pdf(1, b"hello")


def test_print_raw_text_and_url():
    bodies = []

    def handler(req):
        bodies.append(json.loads(req.content))
        return httpx.Response(201, json=1)

    c = make(handler)
    c.printjobs.print_raw(1, "^XA^FDHi^FS^XZ")
    c.printjobs.print_url(1, "https://x.example/a.pdf")
    c.printjobs.print_url(1, "https://x.example/a.zpl", raw=True)
    assert base64.b64decode(bodies[0]["content"]) == b"^XA^FDHi^FS^XZ" and bodies[0]["contentType"] == "raw_base64"
    assert bodies[1]["contentType"] == "pdf_uri" and bodies[1]["title"] == "a.pdf"
    assert bodies[2]["contentType"] == "raw_uri"


@pytest.mark.parametrize("status,exc", [(400, relayprint.BadRequestError), (401, relayprint.AuthenticationError), (403, relayprint.PermissionDeniedError),
                                        (404, relayprint.NotFoundError), (413, relayprint.PayloadTooLargeError), (500, relayprint.ServerError)])
def test_errors(status, exc):
    c = make(lambda r: httpx.Response(status, json={"error": "nope"}), max_retries=0)
    with pytest.raises(exc) as e:
        c.printers.get(1)
    assert e.value.status_code == status and e.value.message == "nope"


def test_get_is_retried_post_is_not(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    calls = {"GET": 0, "POST": 0}

    def handler(req):
        calls[req.method] += 1
        if req.method == "GET" and calls["GET"] < 3:
            return httpx.Response(503)
        return httpx.Response(503) if req.method == "POST" else httpx.Response(200, json=[])

    c = make(handler, max_retries=2)
    assert c.printers.list() == []
    assert calls["GET"] == 3
    with pytest.raises(relayprint.ServerError):
        c.printjobs.print_test_page(1)
    assert calls["POST"] == 1


def test_connection_error():
    def handler(req):
        raise httpx.ConnectError("refused")

    with pytest.raises(relayprint.ConnectionError):
        make(handler, max_retries=0).printers.list()


def test_models_tolerate_unknown_fields_and_states():
    j = PrintJob.from_dict({"id": 1, "state": "done", "brand_new_field": 1, "created": 1796454302000})
    assert j.state is JobState.DONE and j.is_final and j.created_at.year == 2026
    odd = PrintJob.from_dict({"id": 2, "state": "teleporting"})
    assert odd.state == "teleporting" and not odd.is_final
    assert j.raw["brand_new_field"] == 1


def test_wait_raises_on_failure(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    states = iter(["new", "printing", "error"])
    c = make(lambda r: httpx.Response(200, json={"id": 5, "state": next(states), "message": "Paper jam"}))
    seen = []
    with pytest.raises(relayprint.JobFailedError) as e:
        c.printjobs.wait(5, on_change=lambda j: seen.append(j.state))
    assert "Paper jam" in str(e.value) and seen == [JobState.NEW, JobState.PRINTING, JobState.ERROR]


def test_iterate_pages():
    def handler(req):
        off = int(req.url.params["offset"])
        n = {0: 2, 2: 1}.get(off, 0)
        return httpx.Response(200, json=[{"id": off + i} for i in range(n)])

    assert [j.id for j in make(handler).printjobs.iterate(page_size=2)] == [0, 1, 2]


def test_webhooks():
    body = json.dumps([{"event": "printjob.state", "time": 1, "data": {"printJobId": 9, "state": "done"}}]).encode()
    ev = parse_webhook(body, {"X-Relay-Webhook-Secret": "s3"}, secret="s3")
    assert ev[0].print_job_id == 9 and ev[0].state == "done"
    assert verify_webhook({"x-relay-webhook-secret": "s3"}, "s3")
    with pytest.raises(WebhookVerificationError):
        parse_webhook(body, {"X-Relay-Webhook-Secret": "wrong"}, secret="s3")


def test_base_url_env(monkeypatch):
    monkeypatch.setenv("RELAYPRINT_BASE_URL", "print.example.org/")
    monkeypatch.setenv("RELAYPRINT_API_KEY", "rp_env")
    c = RelayPrint()
    assert c.base_url == "https://print.example.org" and c.api_key == "rp_env"
    c.close()


async def test_async_print():
    async def handler(req):
        return httpx.Response(201, json=11) if req.method == "POST" else httpx.Response(200, json=[{"id": 3, "name": "P", "state": "online", "shared": True}])

    async with AsyncRelayPrint("rp_x", base_url="https://print.example", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))) as rp:
        p = await rp.find_printer("p")
        assert p.id == 3 and p.can_print
        assert await rp.printjobs.print_pdf(p, PDF) == 11


def test_events_stream_parsing():
    body = (b"retry: 3000\nevent: ready\ndata: {\"accountId\":4}\n\n: keep-alive\n\n"
            b"event: printjob.state\ndata: {\"event\":\"printjob.state\",\"accountId\":4,\"time\":5,\"data\":{\"printJobId\":9,\"state\":\"done\"}}\n\n")

    def handler(req):
        assert req.url.path == "/events" and req.url.params.get("computer") == "7"
        return httpx.Response(200, content=body, headers={"Content-Type": "text/event-stream"})

    with RelayPrint("rp_x", base_url="https://print.example", http_client=httpx.Client(transport=httpx.MockTransport(handler))) as rp:
        evs = list(rp.events(computer=7, reconnect=False))
    assert [e.event for e in evs] == ["ready", "printjob.state"]
    assert evs[0].data == {"accountId": 4}
    assert (evs[1].print_job_id, evs[1].state, evs[1].account_id, evs[1].time) == (9, "done", 4, 5)


def test_events_auth_error_is_raised():
    def handler(req):
        return httpx.Response(401, json={"error": "Unknown API key"})

    with RelayPrint("rp_bad", base_url="https://print.example", http_client=httpx.Client(transport=httpx.MockTransport(handler))) as rp:
        with pytest.raises(relayprint.AuthenticationError):
            next(rp.events())

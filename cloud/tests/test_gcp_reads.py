"""`gcp._get` / `_post`: a read is tried again on a rate limit, a server error or a dropped connection, and on nothing else
(one 500 from `entries:list` cost hf a run's whole cost report, 2026-12-10)."""
from __future__ import annotations

import pytest
import requests

from disky_cloud import gcp

LIST = "https://logging.googleapis.com/v2/entries:list"


def answer(status: int, body: bytes = b"{}") -> requests.Response:
    r = requests.Response()
    r.status_code, r._content, r.url = status, body, LIST
    return r


@pytest.fixture
def api(monkeypatch):
    """`api(*answers)`: a session giving each in turn (an exception is raised); returns the requests and the waits."""
    def install(*answers):
        sent, waits, left = [], [], list(answers)

        def send(method):
            def call(url, **kw):
                sent.append((method, url, kw))
                a = left.pop(0)
                if isinstance(a, Exception):
                    raise a
                return a
            return call
        monkeypatch.setattr(gcp, "session", lambda: type("S", (), {"get": staticmethod(send("GET")), "post": staticmethod(send("POST"))}))
        monkeypatch.setattr(gcp.time, "sleep", waits.append)
        return sent, waits
    return install


def test_log_entries_survives_server_errors_and_a_dropped_connection(api, capsys):
    sent, waits = api(answer(500), requests.ConnectionError("reset"), answer(429), answer(200, b'{"entries": [{"textPayload": "a"}]}'))
    assert gcp.log_entries("f", "p") == [{"textPayload": "a"}]
    body = {"resourceNames": ["projects/p"], "filter": "f", "orderBy": "timestamp desc", "pageSize": 50}
    assert (sent, waits) == ([("POST", LIST, {"json": body})] * 4, [2, 4, 8])
    assert capsys.readouterr().err.splitlines() == [
        f"note: {LIST}: HTTP 500; reading again in 2s",
        f"note: {LIST}: ConnectionError: reset; reading again in 4s",
        f"note: {LIST}: HTTP 429; reading again in 8s",
    ]


def test_get_gives_up_after_its_last_wait(api):
    sent, waits = api(*[answer(503)] * 5)
    with pytest.raises(requests.HTTPError) as e:
        gcp._get(LIST, pageToken="t")
    assert (e.value.response.status_code, sent, waits) == (503, [("GET", LIST, {"params": {"pageToken": "t"}})] * 5, [2, 4, 8, 16])


def test_a_dropped_connection_on_the_last_try_is_raised(api):
    sent, waits = api(*[requests.ConnectionError(f"reset {n}") for n in range(5)])
    with pytest.raises(requests.ConnectionError) as e:
        gcp._get(LIST)
    assert (str(e.value), len(sent), waits) == ("reset 4", 5, [2, 4, 8, 16])


@pytest.mark.parametrize("status", [400, 403, 404])
def test_a_refusal_is_raised_at_once(api, status):
    sent, waits = api(answer(status))
    with pytest.raises(requests.HTTPError) as e:
        gcp._post(LIST, {})
    assert (e.value.response.status_code, len(sent), waits) == (status, 1, [])


def test_any_other_exception_is_raised_at_once(api):
    sent, waits = api(ValueError("bad"))
    with pytest.raises(ValueError):
        gcp._get(LIST)
    assert (len(sent), waits) == (1, [])

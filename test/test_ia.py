"""The Internet Archive backend, against saved archive.org replies."""
import gzip
import json
import logging
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from media_archivist import ia
from media_archivist.cli import main
from media_archivist.ia import IAArchivist

FIXTURES = Path(__file__).parent / "fixtures" / "ia"
ITEM = "BettyBoop-IHeared1932"
DOWNLOAD = f"https://archive.org/download/{ITEM}/"
AUTH = "LOW dummy-access:dummy-secret"


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    """No test reads the ``ia.ini`` or the keys of the machine."""
    folder = tmp_path / "home"
    folder.mkdir()
    monkeypatch.setenv("HOME", str(folder))
    for name in ("XDG_CONFIG_HOME", "IA_CONFIG_FILE", "IA_ACCESS_KEY_ID", "IA_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(name, raising=False)
    return folder


@pytest.fixture(autouse=True)
def _loggers():
    """Take off the handlers that the ``[logging]`` settings add."""
    loggers = [logging.getLogger(name) for name in ("media_archivist.ia", "urllib3")]
    before = [(logger, list(logger.handlers), logger.level) for logger in loggers]
    yield
    for logger, handlers, level in before:
        for handler in set(logger.handlers) - set(handlers):
            logger.removeHandler(handler)
            handler.close()
        logger.setLevel(level)


def _write_config(path, access="dummy-access", secret="dummy-secret"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"[s3]\naccess = {access}\nsecret = {secret}\n\n"
                    "[cookies]\nlogged-in-user = dummy-user; path=/\nlogged-in-sig = dummy-sig\n")


def _page(number):
    return gzip.decompress((FIXTURES / f"prelinger_page{number}.json.gz").read_bytes())


def _reply(status, body):
    response = requests.Response()
    response.status_code = status
    response._content = body
    return response


def _serve(monkeypatch, answer):
    """Answer every HTTP request of requests with ``answer(url) -> (status, body)``."""
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send",
                        lambda self, request, **kwargs: _reply(*answer(request.url)))


def _archive(tmp_path):
    return IAArchivist(db_path=str(tmp_path / "ia.json"))


def test_the_backend_does_not_need_internetarchive(monkeypatch):
    monkeypatch.setitem(sys.modules, "internetarchive", None)
    monkeypatch.delitem(sys.modules, "media_archivist.ia")
    import media_archivist.ia  # noqa: F401


def test_an_item_gives_the_same_record(monkeypatch, tmp_path):
    body = (FIXTURES / f"item_{ITEM}.json").read_bytes()
    _serve(monkeypatch, lambda url: (200, body))
    archive = _archive(tmp_path)
    archive.archive_item(ITEM)
    entry = archive.db[ITEM]
    assert entry["title"] == "betty boop - I heared (1932)."
    assert entry["url"] == f"https://archive.org/details/{ITEM}"
    assert entry["collection"] == ["classic_cartoons", "animationandcartoons"]
    assert entry["tags"] == ["(betty boop) (max fleischer) (funny) (cartoons)"]
    assert entry["streams"] == [DOWNLOAD + f"{ITEM}..ogv", DOWNLOAD + f"{ITEM}._512kb.mp4"]


def test_a_collection_of_two_pages_gives_every_member(monkeypatch, tmp_path):
    pages = [_page(1), _page(2)]
    _serve(monkeypatch, lambda url: (200, pages["cursor=" in url]))
    archive = _archive(tmp_path)
    asked = []
    monkeypatch.setattr(archive, "archive_item", asked.append)
    archive.archive_collection("prelinger")
    expected = [item["identifier"] for page in pages for item in json.loads(page)["items"]]
    assert len(expected) == len(set(expected)) == 10604
    assert asked == expected


@pytest.mark.parametrize("second", [
    (503, b"<html>busy</html>"),
    (200, b'{"error": "the search failed"}'),
    (200, b'{"items": [], "total": 10604}'),
    "the first page again",
], ids=["503", "error", "short", "repeated"])
def test_a_failed_page_raises(monkeypatch, tmp_path, second):
    first = (200, _page(1))
    if second == "the first page again":
        second = first
    _serve(monkeypatch, lambda url: second if "cursor=" in url else first)
    archive = _archive(tmp_path)
    monkeypatch.setattr(archive, "archive_item", lambda item_id: None)
    with pytest.raises((RuntimeError, requests.HTTPError)):
        archive.archive_collection("prelinger")


def test_a_failed_first_request_raises(monkeypatch, tmp_path):
    _serve(monkeypatch, lambda url: (503, b'{"items": [], "total": 0}'))
    archive = _archive(tmp_path)
    with pytest.raises(requests.HTTPError):
        archive.archive("prelinger")


MEMBERS = [f"item{n:02}" for n in range(30)]


@pytest.fixture
def site(monkeypatch):
    """A local archive.org with a collection of 30 items on 3 search pages.

    Requests for any host reach it, and ``site.seen`` holds the host, the path
    and the login headers of each. ``site.redirects`` maps a name to the URL
    that it redirects to once. ``site.faults`` maps a path or a page to one failure: an HTTP status, or
    ``"cut"`` for a connection that closes without a reply. Items in
    ``site.gone`` answer ``{}``.
    """
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, status, data):
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            if status != 200 and server.retry_after:
                self.send_header("Retry-After", server.retry_after)
            self.end_headers()
            self.wfile.write(body)

        def fail(self, key):
            fault = server.faults.pop(key, None)
            if fault == "cut":
                self.close_connection = True
            elif fault:
                self.send(fault, {})
            return fault is not None

        def note(self):
            host, _, path = self.path.lstrip("/").partition("/")
            server.seen.append((host, path, self.headers["Authorization"], self.headers["Cookie"]))

        def do_POST(self):
            self.note()
            page = int(parse_qs(urlsplit(self.path).query).get("cursor", ["0"])[0])
            if self.fail(f"page{page + 1}"):
                return
            data = {"total": 30, "items": [{"identifier": i} for i in MEMBERS[page * 10:page * 10 + 10]]}
            if parse_qs(urlsplit(self.path).query)["q"] != ["collection:films"]:
                data = {"total": 0, "items": []}
            elif page < 2:
                data["cursor"] = str(page + 1)
            self.send(200, data)

        def do_GET(self):
            self.note()
            name = self.path.rsplit("/", 1)[1]
            if name in server.redirects:
                self.send_response(302)
                self.send_header("Location", server.redirects.pop(name))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.fail(name):
                return
            if name in server.broken:
                self.send(server.broken[name], {"error": "the metadata service failed"})
            elif name == "films":
                self.send(200, {"metadata": {"mediatype": "collection"}})
            elif name in server.gone:
                self.send(200, {})
            else:
                self.send(200, {"metadata": {"title": name, "collection": ["films"]},
                                "files": [{"name": "a.mp4", "format": "h.264"}]})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.retry_after = None
    server.faults, server.gone, server.redirects, server.seen = {}, set(), {}, []
    server.broken = {}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    send = requests.adapters.HTTPAdapter.send

    def forward(self, request, **kwargs):
        url = urlsplit(request.url)
        local = request.copy()
        local.url = f"http://127.0.0.1:{server.server_port}/{url.netloc}{url.path}"
        if url.query:
            local.url += "?" + url.query
        response = send(self, local, **kwargs)
        response.url, response.request = request.url, request
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", forward)
    yield server
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("faults", [
    {"page1": 503}, {"page2": 503}, {"item07": 503}, {"item07": "cut"},
], ids=["503 page 1", "503 page 2", "503 item", "cut item"])
def test_one_failed_request_is_retried(site, tmp_path, faults):
    site.faults.update(faults)
    archive = _archive(tmp_path)
    archive.archive("films")
    assert sorted(archive.db.keys()) == MEMBERS
    assert not site.faults


def test_an_item_without_metadata_does_not_stop_the_collection(site, monkeypatch, tmp_path):
    site.gone.add("item07")
    archive = _archive(tmp_path)
    errors = []
    monkeypatch.setattr(archive.log, "error", lambda message, *args: errors.append(message % args))
    archive.archive("films")
    assert sorted(archive.db.keys()) == [i for i in MEMBERS if i != "item07"]
    assert errors == ["1 items of films failed, no metadata: item07"]


@pytest.mark.parametrize("place", [".config/internetarchive/ia.ini", ".config/ia.ini", ".ia"])
def test_the_saved_keys_and_cookies_are_sent(site, home, tmp_path, place):
    _write_config(home / place)
    _archive(tmp_path).archive("films")
    assert len(site.seen) > 30
    for host, _, auth, cookie in site.seen:
        assert (host, auth) == ("archive.org", AUTH)
        assert "logged-in-user=dummy-user" in cookie and "logged-in-sig=dummy-sig" in cookie


def test_the_places_are_read_in_the_order_of_ia(site, home, monkeypatch, tmp_path):
    _write_config(home / ".ia", access="last")
    _write_config(home / ".config" / "ia.ini", access="third")
    _write_config(tmp_path / "xdg" / "internetarchive" / "ia.ini", access="second")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    _archive(tmp_path).archive_item("item00")
    _write_config(tmp_path / "named.ini", access="first")
    monkeypatch.setenv("IA_CONFIG_FILE", str(tmp_path / "named.ini"))
    _archive(tmp_path).archive_item("item01")
    monkeypatch.setenv("IA_ACCESS_KEY_ID", "env")
    monkeypatch.setenv("IA_SECRET_ACCESS_KEY", "env-secret")
    _archive(tmp_path).archive_item("item02")
    assert [auth for _, _, auth, _ in site.seen] == [
        "LOW second:dummy-secret", "LOW first:dummy-secret", "LOW env:env-secret"]


def test_no_key_no_header(site, tmp_path):
    _archive(tmp_path).archive_item("item00")
    assert [(auth, cookie) for _, _, auth, cookie in site.seen] == [(None, None)]


@pytest.mark.parametrize("target,sent", [
    ("https://ia800.us.archive.org/metadata/moved", True),
    ("https://archive.org.example.net/metadata/moved", False),
    ("https://example.net/metadata/moved", False),
    ("http://archive.org/metadata/moved", False),
])
def test_a_redirect_takes_the_keys_to_archive_org_over_https_only(
        site, home, tmp_path, target, sent):
    _write_config(home / ".ia")
    site.redirects["item00"] = target
    _archive(tmp_path).archive_item("item00")
    (_, _, first, _), (_, _, auth, cookie) = site.seen
    assert first == AUTH
    assert auth == (AUTH if sent else None)
    assert sent or cookie is None


@pytest.mark.parametrize("content", [
    "[s3]\naccess = dummy-access\nsecret = dummy\n -secret\n",
    "dummy-secret before any section\n",
])
def test_an_error_about_the_settings_does_not_quote_a_key(home, tmp_path, content):
    (home / ".ia").write_text(content)
    with pytest.raises(ValueError) as error:
        _archive(tmp_path).archive("films")
    assert "dummy" not in str(error.value)


def test_a_failed_request_does_not_name_the_keys(site, home, tmp_path):
    _write_config(home / ".ia")
    site.faults.update({"films": 403, "page1": 403})
    with pytest.raises(requests.HTTPError) as error:
        _archive(tmp_path).archive("films")
    assert "dummy" not in str(error.value)


def test_add_goes_on_after_a_url_that_fails(site, tmp_path, capsys):
    site.faults["broken"] = 403
    db = str(tmp_path / "add.json")
    assert main(["add", "--db-file", db, "--ia", "broken", "item00"]) == 1
    assert IAArchivist(db_path=db).video_urls == ["item00"]
    assert "1 of 2 URLs failed: broken" in capsys.readouterr().err


def test_a_stop_ends_the_collection(site, monkeypatch, tmp_path):
    archive = _archive(tmp_path)
    archive_item = archive.archive_item

    def stop_after_the_first(item_id):
        archive_item(item_id)
        archive.stop_event.set()

    monkeypatch.setattr(archive, "archive_item", stop_after_the_first)
    archive.archive("films")
    assert archive.video_urls == ["item00"]


def test_a_stop_ends_a_wait_between_tries(monkeypatch, tmp_path):
    tries = []

    class Busy(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            tries.append(1)
            self.send_response(503)
            self.send_header("Retry-After", "60")
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Busy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    send = requests.adapters.HTTPAdapter.send

    def forward(self, request, **kwargs):
        local = request.copy()
        local.url = f"http://127.0.0.1:{server.server_port}/"
        return send(self, local, **kwargs)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", forward)
    archive = _archive(tmp_path)
    threading.Timer(0.5, archive.stop_event.set).start()
    started = time.monotonic()
    archive.archive("films")
    assert time.monotonic() - started < 30
    assert len(tries) == 1
    server.shutdown()
    server.server_close()


def test_secure_false_still_uses_https_and_the_login(site, home, tmp_path):
    """``internetarchive`` reads the setting as the text "False", which is true."""
    _write_config(home / ".ia")
    (home / ".ia").write_text((home / ".ia").read_text() + "[general]\nsecure = false\n")
    archive = _archive(tmp_path)
    archive.archive_item("item00")
    assert [auth for _, _, auth, _ in site.seen] == [AUTH]
    assert archive.db["item00"]["streams"] == ["https://archive.org/download/item00/a.mp4"]


def test_a_host_outside_archive_org_gets_no_login_and_one_warning(
        site, home, monkeypatch, tmp_path):
    _write_config(home / ".ia")
    (home / ".ia").write_text(
        (home / ".ia").read_text() + "[general]\nhost = archive.org.example.net\n")
    warnings = []
    monkeypatch.setattr(ia.LOG, "warning", lambda message, *args: warnings.append(message % args))
    archive = _archive(tmp_path)
    archive.archive_item("item00")
    archive.archive_item("item01")
    assert [(auth, cookie) for _, _, auth, cookie in site.seen] == [(None, None)] * 2
    assert len(warnings) == 1 and "archive.org.example.net" in warnings[0]


def test_every_saved_cookie_is_sent(site, home, tmp_path):
    (home / ".ia").write_text("[cookies]\nother = dummy-other; path=/\n"
                              "elsewhere = dummy-away; domain=.example.net\n")
    _archive(tmp_path).archive_item("item00")
    assert [cookie for _, _, _, cookie in site.seen] == ["other=dummy-other"]


def test_a_latin_1_key_is_sent(site, home, tmp_path):
    (home / ".ia").write_text("[s3]\naccess = dumm\u00e9\nsecret = dummy\n", encoding="utf-8")
    _archive(tmp_path).archive_item("item00")
    assert [auth for _, _, auth, _ in site.seen] == ["LOW dumm\u00e9:dummy"]


def test_a_key_that_no_header_carries_names_the_setting(monkeypatch, tmp_path):
    monkeypatch.setenv("IA_ACCESS_KEY_ID", "dummy-\u20ac")
    monkeypatch.setenv("IA_SECRET_ACCESS_KEY", "dummy")
    with pytest.raises(ValueError) as error:
        _archive(tmp_path).archive("films")
    assert "IA_ACCESS_KEY_ID" in str(error.value) and "dummy" not in str(error.value)


@pytest.mark.parametrize("status", [200, 503])
def test_a_collection_is_read_when_its_metadata_reply_is_an_error(site, tmp_path, status):
    site.broken["films"] = status
    archive = _archive(tmp_path)
    archive.archive("films")
    assert sorted(archive.db.keys()) == MEMBERS


@pytest.mark.parametrize("status", [200, 503])
def test_an_error_reply_and_no_member_raises(site, tmp_path, status):
    site.broken["nothing"] = status
    with pytest.raises((requests.HTTPError, RuntimeError)):
        _archive(tmp_path).archive("nothing")


def test_the_first_lookup_waits_30_seconds(site, monkeypatch, tmp_path):
    send = requests.adapters.HTTPAdapter.send
    waits = []

    def record(self, request, **kwargs):
        waits.append((urlsplit(request.url).path, kwargs["timeout"],
                      request.headers.get("Connection")))
        return send(self, request, **kwargs)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", record)
    _archive(tmp_path).archive("films")
    assert waits[0] == ("/metadata/films", 30, "close")


def _with_logging(home, settings):
    _write_config(home / ".ia")
    (home / ".ia").write_text((home / ".ia").read_text() + "[logging]\n" + settings)


def test_the_log_file_of_the_ia_settings_is_written(site, home, tmp_path):
    log = tmp_path / "ia.log"
    _with_logging(home, f"level = DEBUG\nfile = {log}\n")
    _archive(tmp_path).archive_item("item00")
    _archive(tmp_path).archive_item("item01")
    text = log.read_text()
    assert text.count("Parsing video item01") == 1 and "/metadata/item00" in text
    assert "dummy" not in text


def test_the_log_file_has_the_default_name(site, home, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _with_logging(home, "level = INFO\n")
    _archive(tmp_path).archive_item("item00")
    assert "Parsing video item00" in (tmp_path / "internetarchive.log").read_text()


def test_the_log_goes_to_stdout_when_the_settings_say_so(site, home, tmp_path, capsys):
    _with_logging(home, "level = INFO\nlog_to_stdout = true\n")
    _archive(tmp_path).archive_item("item00")
    out = capsys.readouterr().out
    assert "media_archivist.ia - INFO - Parsing video item00" in out and "dummy" not in out


def test_a_collection_with_no_member_that_can_be_read_raises(site, tmp_path):
    site.gone.update(MEMBERS)
    with pytest.raises(RuntimeError, match="no member"):
        _archive(tmp_path).archive("films")
    db = str(tmp_path / "add.json")
    assert main(["add", "--db-file", db, "--ia", "films"]) == 1


def test_a_first_lookup_that_gets_no_answer_is_tried_once(site, tmp_path):
    site.faults["films"] = "cut"
    with pytest.raises(requests.ConnectionError):
        _archive(tmp_path).archive("films")
    assert len(site.seen) == 1


@pytest.mark.parametrize("name", ["films", "item00"])
def test_a_long_retry_after_raises_at_once_and_names_it(site, tmp_path, name):
    waits = []
    stop = threading.Event()
    stop.wait = lambda delay: bool(waits.append(delay))
    site.faults[name] = 429
    site.retry_after = "3600"
    archive = IAArchivist(db_path=str(tmp_path / "ia.json"), stop_event=stop)
    with pytest.raises(RuntimeError, match="Retry-After: 3600"):
        archive.archive("films")
    assert waits == []


@pytest.mark.parametrize("name", ["films", "item00"])
def test_a_retry_after_of_60_seconds_is_waited_for(site, tmp_path, name):
    waits = []
    stop = threading.Event()
    stop.wait = lambda delay: bool(waits.append(delay))
    site.faults[name] = 503
    site.retry_after = "60"
    archive = IAArchivist(db_path=str(tmp_path / "ia.json"), stop_event=stop)
    archive.archive("films")
    assert waits == [60] and "item00" in archive.db


def test_a_collection_already_in_the_db_requests_no_member(site, tmp_path):
    db = str(tmp_path / "add.json")
    assert main(["add", "--db-file", db, "--ia", "films"]) == 0
    site.seen.clear()
    site.gone.update(MEMBERS)
    assert main(["add", "--db-file", db, "--ia", "films"]) == 0
    assert [path for _, path, _, _ in site.seen if path.startswith("metadata/item")] == []

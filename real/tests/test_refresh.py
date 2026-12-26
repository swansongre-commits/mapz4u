"""외부 API 호출 없이 재시도·로그 보안·전체 성공 후 저장을 검증."""
import io
import json
from pathlib import Path
import subprocess
import sys
import urllib.error
import urllib.parse

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import collect_data4library as collector
import refresh
import collect_tourapi as tour

KEY = "test-secret-key+/="
ENCODED_KEY = urllib.parse.quote_plus(KEY)
PRIVATE_URL = "http://example.invalid?authKey=" + ENCODED_KEY
INVALID_JSON = [
    b"",
    f"<html>private-response {KEY} {PRIVATE_URL}</html>".encode(),
    ('{"response": {"private-response": "' + KEY + '", "docs": [').encode(),
]


def assert_redacted(text):
    for private in (KEY, ENCODED_KEY, PRIVATE_URL, "authKey", "private-response"):
        assert private not in text


@pytest.fixture(autouse=True)
def no_live_requests(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("Live API requests are forbidden in these tests")

    monkeypatch.setattr(collector.urllib.request, "urlopen", blocked)


def response():
    return io.BytesIO(json.dumps({"response": {"docs": [{"doc": {
        "bookname": "book", "loan_count": "1,000"}}]}}).encode())


def http_error(code):
    return urllib.error.HTTPError("http://example.invalid?authKey=" + KEY,
                                  code, KEY, {}, io.BytesIO(KEY.encode()))


def fetch():
    return collector.fetch_band(KEY, 8, 9, "2025-10-11", "2026-10-11")


@pytest.mark.parametrize("code", [408, 429, 500, 502, 503, 504])
def test_transient_http_recovers_without_leaking_key(monkeypatch, capsys, code):
    calls, waits = [], []

    def urlopen(req, timeout):
        calls.append(req)
        assert timeout == 90
        if len(calls) == 1:
            raise http_error(code)
        return response()

    monkeypatch.setattr(collector.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(collector.time, "sleep", waits.append)
    assert fetch()[0]["loan"] == 1000
    assert len(calls) == 2 and waits == [15]
    output = capsys.readouterr().err
    assert f"HTTP_{code}" in output and "attempt=2/4" in output and "status=OK" in output
    assert KEY not in output and "authKey" not in output


def test_retry_exhaustion_uses_backoff_and_no_final_sleep(monkeypatch, capsys):
    calls, waits = [], []

    def urlopen(*args, **kwargs):
        calls.append(1)
        raise http_error(504)

    monkeypatch.setattr(collector.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(collector.time, "sleep", waits.append)
    with pytest.raises(RuntimeError, match="HTTP_504") as error:
        fetch()
    assert len(calls) == 4 and waits == [15, 30, 60]
    assert KEY not in str(error.value)
    output = capsys.readouterr().err
    assert "attempt=4/4" in output and "retry_in=0s" in output
    assert KEY not in output and "authKey" not in output


@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_permanent_http_failure_does_not_retry(monkeypatch, capsys, code):
    calls, waits = [], []

    def urlopen(*args, **kwargs):
        calls.append(1)
        raise http_error(code)

    monkeypatch.setattr(collector.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(collector.time, "sleep", waits.append)
    with pytest.raises(RuntimeError, match=f"HTTP_{code}"):
        fetch()
    assert len(calls) == 1 and waits == []
    assert KEY not in capsys.readouterr().err


@pytest.mark.parametrize("error", [urllib.error.URLError(KEY), TimeoutError(KEY), ConnectionError(KEY)])
def test_network_failures_can_recover(monkeypatch, capsys, error):
    calls, waits = [], []

    def urlopen(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise error
        return response()

    monkeypatch.setattr(collector.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(collector.time, "sleep", waits.append)
    assert fetch()
    assert len(calls) == 2 and waits == [15]
    assert KEY not in capsys.readouterr().err


@pytest.mark.parametrize("payload", INVALID_JSON, ids=["empty", "html", "truncated"])
@pytest.mark.parametrize("failed_attempts", [1, 3])
def test_json_response_recovers_with_bounded_backoff(monkeypatch, capsys, payload, failed_attempts):
    calls, waits = [], []

    def urlopen(req, timeout):
        calls.append(req.full_url)
        assert timeout == 90
        return io.BytesIO(payload) if len(calls) <= failed_attempts else response()

    monkeypatch.setattr(collector.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(collector.time, "sleep", waits.append)
    assert fetch()[0]["loan"] == 1000
    assert len(calls) == failed_attempts + 1 and len(set(calls)) == 1
    assert waits == list(collector.RETRY_DELAYS[:failed_attempts])
    output = capsys.readouterr().err
    assert output.count("status=JSONDecodeError") == failed_attempts
    assert f"attempt={failed_attempts + 1}/4" in output and "status=OK" in output
    assert_redacted(output)


@pytest.mark.parametrize("payload", INVALID_JSON, ids=["empty", "html", "truncated"])
def test_json_retry_exhaustion_is_bounded_and_redacted(monkeypatch, capsys, payload):
    calls, waits = [], []

    def urlopen(*args, **kwargs):
        calls.append(1)
        return io.BytesIO(payload)

    monkeypatch.setattr(collector.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(collector.time, "sleep", waits.append)
    with pytest.raises(RuntimeError, match=r"JSONDecodeError.*4/4") as error:
        fetch()
    assert len(calls) == 4 and waits == [15, 30, 60]
    output = capsys.readouterr().err
    assert output.count("status=JSONDecodeError") == 4
    assert "attempt=4/4" in output and "retry_in=0s" in output
    assert error.value.__suppress_context__  # 원본 JSON·키가 traceback에 노출되지 않음.
    assert_redacted(str(error.value) + output)


@pytest.mark.parametrize("field", ["error", "errCode"])
def test_api_error_still_fails_fast_without_echoing_body(monkeypatch, capsys, field):
    payload = json.dumps({"response": {field: KEY, "private-response": PRIVATE_URL}}).encode()
    calls, waits = [], []

    def urlopen(*args, **kwargs):
        calls.append(1)
        return io.BytesIO(payload)

    monkeypatch.setattr(collector.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(collector.time, "sleep", waits.append)
    with pytest.raises(RuntimeError) as error:
        fetch()
    assert len(calls) == 1 and waits == []
    assert_redacted(str(error.value) + capsys.readouterr().err)


@pytest.mark.parametrize("payload", [b"[]", b'{"response": null}', b'\xff'])
def test_other_response_errors_are_not_broadly_retried(monkeypatch, payload):
    calls, waits = [], []

    def urlopen(*args, **kwargs):
        calls.append(1)
        return io.BytesIO(payload)

    monkeypatch.setattr(collector.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(collector.time, "sleep", waits.append)
    with pytest.raises(RuntimeError):
        fetch()
    assert len(calls) == 1 and waits == []


@pytest.fixture
def output_folder(tmp_path, monkeypatch):
    (tmp_path / "state").mkdir()
    (tmp_path / "state/data4library_result.txt").write_bytes(b"old-summary")
    folder = tmp_path / "data/raw/data4library_api"
    folder.mkdir(parents=True)
    for band in collector.BANDS:
        (folder / f"{band}.json").write_bytes(b"old-data")
    monkeypatch.setattr(collector, "rp", lambda *parts: str(tmp_path.joinpath(*parts)))
    monkeypatch.setattr(collector, "load_env", lambda: {"DATA4LIBRARY_KEY": KEY})
    monkeypatch.setattr(collector.time, "sleep", lambda _: None)
    return folder


@pytest.mark.parametrize("failure", ["http", "short"])
def test_failed_later_band_preserves_every_existing_file(output_folder, monkeypatch, failure):
    calls = []

    def fetch_band(*args):
        calls.append(1)
        if len(calls) == 2:
            if failure == "http":
                raise RuntimeError("HTTP_504")
            return [{}] * (collector.MIN_ROWS - 1)
        return [{}] * collector.MIN_ROWS

    monkeypatch.setattr(collector, "fetch_band", fetch_band)
    with pytest.raises(SystemExit) as error:
        collector.main()
    assert error.value.code == 2 and len(calls) == 2
    assert all(p.read_bytes() == b"old-data" for p in output_folder.glob("*.json"))


@pytest.mark.parametrize("failed_band", [1, 2, 3, 4])
def test_exhausted_json_band_preserves_all_files_and_summary(
        output_folder, tmp_path, monkeypatch, capsys, failed_band):
    calls, waits = [], []
    valid = json.dumps({"response": {"docs": [
        {"doc": {"bookname": "book"}}] * collector.MIN_ROWS}}).encode()

    def urlopen(*args, **kwargs):
        calls.append(1)
        payload = valid if len(calls) < failed_band else INVALID_JSON[1]
        return io.BytesIO(payload)

    monkeypatch.setattr(collector.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(collector.time, "sleep", waits.append)
    with pytest.raises(SystemExit) as error:
        collector.main()
    assert error.value.code == 2 and len(calls) == failed_band - 1 + 4
    assert waits == [1] * (failed_band - 1) + [15, 30, 60]
    assert all(p.read_bytes() == b"old-data" for p in output_folder.glob("*.json"))
    assert (tmp_path / "state/data4library_result.txt").read_bytes() == b"old-summary"
    output = capsys.readouterr()
    assert "JSONDecodeError" in output.err and "저장 안 함" in output.out
    assert_redacted(output.out + output.err)


def test_no_file_is_saved_until_all_bands_succeed(output_folder, monkeypatch):
    calls = []

    def fetch_band(*args):
        assert all(p.read_bytes() == b"old-data" for p in output_folder.glob("*.json"))
        calls.append(1)
        return [{}] * collector.MIN_ROWS

    monkeypatch.setattr(collector, "fetch_band", fetch_band)
    collector.main()
    assert len(calls) == 4
    for p in output_folder.glob("*.json"):
        assert len(json.loads(p.read_text(encoding="utf-8"))["rows"]) == collector.MIN_ROWS


@pytest.mark.parametrize("code", [0, 2])
@pytest.mark.parametrize("status", ["HTTP_504", "JSONDecodeError"])
def test_refresh_archives_retry_diagnostics_on_success_and_failure(
        tmp_path, monkeypatch, capsys, code, status):
    (tmp_path / "state").mkdir()
    diagnostic = f"[data4library] age=8-9 attempt=1/4 elapsed=90.0s status={status} retry_in=15s"
    monkeypatch.setattr(refresh, "rp", lambda *parts: str(tmp_path.joinpath(*parts)))
    monkeypatch.setattr(refresh, "STEPS", [("정보나루 API 수집", "unused.py")])
    monkeypatch.setattr(refresh.subprocess, "run", lambda *args, **kwargs:
                        subprocess.CompletedProcess([], code, "summary", diagnostic + "\n"))
    with pytest.raises(SystemExit) as error:
        refresh.main()
    assert error.value.code == (1 if code else 0)
    archived = (tmp_path / "state/refresh_log.md").read_text(encoding="utf-8")
    assert diagnostic in archived and diagnostic in capsys.readouterr().out


def tour_response(items, total, page=1, code="0000"):
    body = {"totalCount": total, "pageNo": page, "items": {"item": items} if items else ""}
    return io.BytesIO(json.dumps({"response": {
        "header": {"resultCode": code, "resultMsg": PRIVATE_URL}, "body": body}}).encode())


def tour_rows(start, count):
    return [{"contentid": str(i), "mapx": "127", "mapy": "37", "title": "행사"}
            for i in range(start, start + count)]


@pytest.fixture
def tour_files(monkeypatch, tmp_path):
    paths = [tmp_path / name for name in ("data/raw/tourapi_facilities.json",
                                         "data/raw/tourapi_festivals.json",
                                         "state/tourapi_result.txt")]
    for path in paths:
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b"last-good")
    monkeypatch.setattr(tour, "rp", lambda *parts: str(tmp_path.joinpath(*parts)))
    monkeypatch.setattr(tour, "env", {"DATA_GO_KR_KEY": KEY})
    monkeypatch.setattr(tour, "COMMON", "serviceKey=" + ENCODED_KEY)
    monkeypatch.setattr(tour.time, "sleep", lambda _: None)
    return paths


def requested_page(req):
    url = urllib.parse.urlsplit(req.full_url)
    return url.path.split("/")[-1], int(urllib.parse.parse_qs(url.query)["pageNo"][0])


@pytest.mark.parametrize("good_pages", [0, 14, 16])
def test_tour_timeout_never_saves_partial_facilities(
        tour_files, monkeypatch, capsys, good_pages):
    calls = []

    def urlopen(req, timeout):
        op, page = requested_page(req)
        calls.append((op, page))
        if op == "searchFestival2":  # 기존 코드는 1,598건이면 여기까지 와서 저장했다.
            return tour_response(tour_rows(0, 1), 1)
        if page > good_pages:
            raise TimeoutError(PRIVATE_URL)
        rows = tour_rows((page - 1) * 100, 100)
        if page == 1:
            rows[0]["mapx"] = rows[1]["mapx"] = ""
        return tour_response(rows, 2827, page)

    monkeypatch.setattr(tour.urllib.request, "urlopen", urlopen)
    with pytest.raises(SystemExit) as error:
        tour.main()
    assert error.value.code == 2
    assert all(p.read_bytes() == b"last-good" for p in tour_files)
    assert calls == [("areaBasedList2", p) for p in range(1, good_pages + 1)] + [
        ("areaBasedList2", good_pages + 1)] * 4
    out = capsys.readouterr()
    assert "attempt=4/4" in out.err and "retry_in=0s" in out.err
    assert f"page={good_pages + 1}" in out.err and "status=TimeoutError" in out.err
    assert f"received={good_pages * 100}" in out.err and "저장 안 함" in out.out
    assert_redacted(out.out + out.err)


@pytest.mark.parametrize("failure", ["empty", "timeout", "later_page", "too_few"])
def test_tour_guard_preserves_files(tour_files, monkeypatch, failure, capsys):
    def urlopen(req, timeout):
        op, page = requested_page(req)
        if op == "areaBasedList2":
            rows = tour_rows((page - 1) * 100, 100)
            if page == 1 and failure == "too_few":
                rows[0]["mapx"] = ""
            return tour_response(rows, 1500, page)
        if failure == "empty":
            return tour_response([], 0)
        if failure == "too_few":
            return tour_response(tour_rows(0, 1), 1)
        if failure == "later_page" and page == 1:
            return tour_response(tour_rows(0, 100), 101)
        raise TimeoutError(KEY)

    monkeypatch.setattr(tour.urllib.request, "urlopen", urlopen)
    with pytest.raises(SystemExit) as error:
        tour.main()
    assert error.value.code == 2
    assert all(p.read_bytes() == b"last-good" for p in tour_files)
    if failure == "empty":
        assert "status=EMPTY_RESULT" in capsys.readouterr().err


@pytest.mark.parametrize("status", ["HTTP_429", "HTTP_504", "INVALID_JSON", "EMPTY_PAGE",
                                    "SHORT_PAGE", "TimeoutError"])
def test_tour_retries_only_failed_page(monkeypatch, capsys, status):
    calls, waits = [], []

    def urlopen(req, timeout):
        assert req.full_url.startswith("https://")
        op, page = requested_page(req)
        calls.append(page)
        if page == 1:
            return tour_response(tour_rows(0, 2), "4")
        if len(calls) == 2:
            if status.startswith("HTTP_"):
                raise http_error(int(status[-3:]))
            if status == "INVALID_JSON":
                return io.BytesIO(INVALID_JSON[1])
            if status == "TimeoutError":
                raise TimeoutError(KEY)
            return tour_response(tour_rows(2, int(status == "SHORT_PAGE")), 4, 2)
        return tour_response(tour_rows(2, 2), 4, 2)

    monkeypatch.setattr(tour.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(tour.time, "sleep", waits.append)
    assert tour.fetch_paged("areaBasedList2", "x=1", rows=2) == tour_rows(0, 4)
    assert calls == [1, 2, 2] and waits == [0.3, 15]
    output = capsys.readouterr().err
    assert f"status={status}" in output and "attempt=2/4" in output
    assert_redacted(output)


@pytest.mark.parametrize("status", ["HTTP_403", "API_30", "API_ERROR", "BAD_TOTAL",
                                    "WRONG_PAGE", "PAGE_LIMIT"])
def test_tour_rejects_invalid_or_permanent_errors(monkeypatch, capsys, status):
    calls = []

    def urlopen(req, timeout):
        calls.append(1)
        if status == "HTTP_403":
            raise http_error(403)
        if status.startswith("API_"):
            return tour_response([], 0, code="30" if status == "API_30" else KEY)
        return tour_response(tour_rows(0, 1), None if status == "BAD_TOTAL" else 2,
                             2 if status == "WRONG_PAGE" else 1)

    monkeypatch.setattr(tour.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(tour.time, "sleep", lambda _: pytest.fail("unexpected retry"))
    with pytest.raises(tour.TourError, match=status) as error:
        tour.fetch_paged("searchFestival2", "x=1", max_pages=1, rows=1)
    assert calls == [1]
    assert_redacted(str(error.value) + capsys.readouterr().err)


def test_tour_recovers_on_fourth_attempt_and_filters_dates(
        tour_files, monkeypatch, capsys):
    import datetime
    monkeypatch.setattr(tour, "TODAY", datetime.date(2026, 12, 23))
    waits, calls = [], []

    def urlopen(req, timeout):
        op, page = requested_page(req)
        if op == "areaBasedList2":
            return tour_response(tour_rows((page - 1) * 100, 100), 1500, page)
        calls.append(page)
        assert "eventStartDate=20251223" in req.full_url
        if len(calls) < 4:
            raise TimeoutError(KEY)
        rows = tour_rows(0, 3)
        for row, day in zip(rows, ["20261222", "20261223", "20270101"]):
            row["eventenddate"] = day
        return tour_response(rows, 3, code="00")

    monkeypatch.setattr(tour.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(tour.time, "sleep", waits.append)
    tour.main()
    assert calls == [1] * 4 and waits == [0.3] * 14 + [15, 30, 60]
    assert len(json.loads(tour_files[0].read_text(encoding="utf-8"))) == 1500
    assert [x["contentid"] for x in json.loads(tour_files[1].read_text(encoding="utf-8"))] == ["1", "2"]
    assert tour_files[2].read_text() == "facilities=1500 festivals_live=2"
    assert_redacted(capsys.readouterr().err)


@pytest.mark.parametrize("code", [0, 2])
def test_refresh_archives_tour_diagnostics_once(tmp_path, monkeypatch, capsys, code):
    (tmp_path / "state").mkdir()
    diagnostic = "[tourapi] op=searchFestival2 page=1 attempt=1/4 status=TimeoutError"
    monkeypatch.setattr(refresh, "rp", lambda *parts: str(tmp_path.joinpath(*parts)))
    monkeypatch.setattr(refresh, "STEPS", [("TourAPI 수집", "scripts/collect_tourapi.py")])
    monkeypatch.setattr(refresh.subprocess, "run", lambda *args, **kwargs:
                        subprocess.CompletedProcess([], code, "summary", diagnostic + "\n" + PRIVATE_URL))
    with pytest.raises(SystemExit) as error:
        refresh.main()
    assert error.value.code == (1 if code else 0)
    archived = (tmp_path / "state/refresh_log.md").read_text(encoding="utf-8")
    output = capsys.readouterr().out
    assert archived.count(diagnostic) == output.count(diagnostic) == 1
    assert_redacted(archived + output)


def test_tour_stops_before_backoff_exceeds_budget(monkeypatch, capsys):
    calls = []

    def urlopen(req, timeout):
        calls.append(timeout)
        raise urllib.error.URLError(TimeoutError(PRIVATE_URL))

    monkeypatch.setattr(tour.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(tour.time, "sleep", lambda _: pytest.fail("unexpected sleep"))
    with pytest.raises(tour.TourError, match="TIME_BUDGET"):
        tour.fetch_paged("areaBasedList2", "x=1", deadline=tour.time.monotonic() + 10)
    assert len(calls) == 1 and 0 < calls[0] <= 10
    output = capsys.readouterr().err
    assert "status=TimeoutError" in output and "retry_in=0s" in output
    assert_redacted(output)


def test_tour_total_must_match_even_on_last_single_item_page(monkeypatch, capsys):
    calls = []

    def urlopen(req, timeout):
        _, page = requested_page(req)
        calls.append(page)
        if page == 1:
            return tour_response(tour_rows(0, 2), 3)
        return tour_response(tour_rows(2, 1)[0], 4 if len(calls) == 2 else 3, 2)

    monkeypatch.setattr(tour.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(tour.time, "sleep", lambda _: None)
    assert tour.fetch_paged("searchFestival2", "x=1", rows=2) == tour_rows(0, 3)
    assert calls == [1, 2, 2] and "TOTAL_CHANGED" in capsys.readouterr().err


@pytest.mark.parametrize("case", ["missing", "within_page", "across_pages"])
def test_tour_rejects_bad_or_duplicate_ids(tour_files, monkeypatch, capsys, case):
    def urlopen(req, timeout):
        _, page = requested_page(req)
        rows = tour_rows((page - 1) * 100, 100)
        if case == "missing" and page == 1:
            del rows[0]["contentid"]
        elif case == "within_page" and page == 1:
            rows[1]["contentid"] = int(rows[0]["contentid"])
        elif case == "across_pages" and page == 2:
            rows[0]["contentid"] = "0"
        return tour_response(rows, 1500, page)
    monkeypatch.setattr(tour.urllib.request, "urlopen", urlopen)
    with pytest.raises(SystemExit) as error:
        tour.main()
    assert error.value.code == 2
    assert all(p.read_bytes() == b"last-good" for p in tour_files)
    output = capsys.readouterr()
    assert ("BAD_CONTENT_ID" if case == "missing" else "DUPLICATE_CONTENT_ID") in output.err
    assert_redacted(output.out + output.err)


def test_tour_does_not_accept_response_after_deadline(monkeypatch, capsys):
    now = [100.0]
    monkeypatch.setattr(tour.time, "monotonic", lambda: now[0])
    def urlopen(req, timeout):
        assert timeout == 5
        now[0] += 6
        return tour_response(tour_rows(0, 1), 1)
    monkeypatch.setattr(tour.urllib.request, "urlopen", urlopen)
    with pytest.raises(tour.TourError, match="TIME_BUDGET"):
        tour.fetch_paged("areaBasedList2", "x=1", deadline=105.0)
    assert "TIME_BUDGET" in capsys.readouterr().err


def test_refresh_tour_process_timeout_archives_safe_log_and_stops(tmp_path, monkeypatch, capsys):
    (tmp_path / "state").mkdir()
    db = tmp_path / "db"
    db.write_bytes(b"last-good")
    monkeypatch.setattr(refresh, "rp", lambda *parts: str(tmp_path.joinpath(*parts)))
    monkeypatch.setattr(refresh, "STEPS", [
        ("TourAPI", "scripts/collect_tourapi.py"), ("DB", "unused.py")])
    diagnostic = "[tourapi] op=areaBasedList2 page=1 status=TimeoutError"
    calls = []
    def run(*args, **kwargs):
        calls.append(args[0])
        assert kwargs["timeout"] == refresh.TOUR_PROCESS_TIMEOUT
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"],
                                        output=PRIVATE_URL.encode(),
                                        stderr=(diagnostic + "\n" + PRIVATE_URL).encode())
    monkeypatch.setattr(refresh.subprocess, "run", run)
    with pytest.raises(SystemExit) as error:
        refresh.main()
    assert error.value.code == 1 and len(calls) == 1
    archived = (tmp_path / "state/refresh_log.md").read_text(encoding="utf-8")
    assert "TIME_BUDGET" in archived and diagnostic in archived
    assert db.read_bytes() == b"last-good"
    assert_redacted(archived + capsys.readouterr().out)

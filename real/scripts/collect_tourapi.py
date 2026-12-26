"""운영 트랙 - TourAPI(한국관광공사 국문관광정보 KorService2) 실데이터 수집.
승인된 DATA_GO_KR_KEY 사용. 주제 무관하게 원본 전량 수집 -> real/data/raw/tourapi_*.json.
- 문화시설(contentTypeId=14): 박물관·미술관·과학관·기념관 등 = 상설 체험
- 축제공연행사(contentTypeId=15): 축제 = 행사(기간 포함)
KorService1은 폐기(500) -> KorService2 사용.
"""
import sys, json, time, datetime, http.client, urllib.request, urllib.parse, urllib.error
sys.path.insert(0, ".")
from common import rp, write_json, load_env, in_kr, TODAY

env = load_env()
KEY = urllib.parse.quote(env.get("DATA_GO_KR_KEY", ""))
BASE = "https://apis.data.go.kr/B551011/KorService2"
COMMON = f"serviceKey={KEY}&MobileOS=ETC&MobileApp=MAPZ&_type=json"

RETRY_DELAYS = (15, 30, 60)
TRANSIENT_HTTP = {408, 429, 500, 502, 503, 504}
PAGE_TIMEOUT = 65
TOUR_BUDGET = 600  # 40분 작업 중 후속 정보나루 수집과 검토 시간 확보


class TourError(RuntimeError):
    """외부 응답 원문이나 요청 URL을 담지 않는 오류."""

    def __init__(self, status, retry=False):
        super().__init__(status)
        self.retry = retry


def _parse_page(data, page, rows, expected_total):
    if not isinstance(data, dict) or not isinstance(data.get("response"), dict):
        raise TourError("BAD_RESPONSE")
    response = data["response"]
    header = response.get("header")
    code = str(header.get("resultCode")) if isinstance(header, dict) else ""
    if code not in ("0000", "00"):
        # resultMsg, 임의 문자열 등은 인증키를 포함할 수 있다.
        numeric = code.isascii() and code.isdigit() and 2 <= len(code) <= 4
        raise TourError(f"API_{code}" if numeric else "API_ERROR")
    body = response.get("body")
    if not isinstance(body, dict):
        raise TourError("BAD_BODY")
    count = str(body.get("totalCount", ""))
    if not count.isascii() or not count.isdigit() or len(count) > 10:
        raise TourError("BAD_TOTAL")
    total = int(count)
    if str(body.get("pageNo", page)) != str(page):
        raise TourError("WRONG_PAGE")
    if expected_total is not None and total != expected_total:
        raise TourError("TOTAL_CHANGED", retry=True)
    container = body.get("items") or {}
    if not isinstance(container, dict):
        raise TourError("BAD_ITEMS")
    items = container.get("item") or []
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list) or not all(isinstance(it, dict) for it in items):
        raise TourError("BAD_ITEMS")
    # 두 API 모두 전량 조회한다. 정상 헤더여도 빈 응답은 재시도 후 차단한다.
    if not items:
        raise TourError("EMPTY_RESULT" if total == 0 else "EMPTY_PAGE", retry=True)
    expected = min(rows, total - (page - 1) * rows)
    if len(items) < expected:
        raise TourError("SHORT_PAGE", retry=True)
    if len(items) > expected:
        raise TourError("INCONSISTENT_COUNT")
    return items, total


def _get(op, extra, page, rows, expected_total, deadline):
    url = f"{BASE}/{op}?{COMMON}&{extra}&numOfRows={rows}&pageNo={page}"
    req = urllib.request.Request(url, headers={"User-Agent": "MAPZ/1.0"})
    attempts = len(RETRY_DELAYS) + 1
    for attempt in range(1, attempts + 1):
        started = time.monotonic()
        remaining = deadline - started
        if remaining <= 0:
            raise TourError("TIME_BUDGET")
        try:
            with urllib.request.urlopen(req, timeout=min(PAGE_TIMEOUT, remaining)) as r:
                data = json.loads(r.read().decode("utf-8-sig"))
            result = _parse_page(data, page, rows, expected_total)
            if time.monotonic() >= deadline:
                raise TourError("TIME_BUDGET")
        except urllib.error.HTTPError as ex:
            ex.close()
            error = TourError(f"HTTP_{ex.code}", ex.code in TRANSIENT_HTTP)
        except (json.JSONDecodeError, UnicodeDecodeError):
            error = TourError("INVALID_JSON", retry=True)
        except urllib.error.URLError as ex:
            status = "TimeoutError" if isinstance(ex.reason, TimeoutError) else "URLError"
            error = TourError(status, retry=True)
        except (OSError, http.client.HTTPException) as ex:
            error = TourError(type(ex).__name__, retry=True)
        except TourError as ex:
            error = ex
        else:
            if attempt > 1:
                print(f"[tourapi] op={op} page={page} attempt={attempt}/{attempts} "
                      f"status=OK rows={len(result[0])}", file=sys.stderr, flush=True)
            return result
        now = time.monotonic()
        delay = RETRY_DELAYS[attempt - 1] if error.retry and attempt < attempts else 0
        out_of_time = bool(delay and now + delay >= deadline)
        if out_of_time:
            delay = 0
        print(f"[tourapi] op={op} page={page} attempt={attempt}/{attempts} "
              f"elapsed={now-started:.1f}s status={error} retry_in={delay}s",
              file=sys.stderr, flush=True)
        if out_of_time:
            raise TourError("TIME_BUDGET") from None
        if not delay:
            raise error from None
        time.sleep(delay)


def fetch_paged(op, extra, max_pages=60, rows=100, *, deadline=None):
    if deadline is None:
        deadline = time.monotonic() + TOUR_BUDGET
    out, total = [], None
    seen = set()
    for page in range(1, max_pages + 1):
        try:
            items, total = _get(op, extra, page, rows, total, deadline)
            if total > max_pages * rows:
                raise TourError("PAGE_LIMIT")
            page_ids = set()
            for item in items:
                cid = item.get("contentid")
                # Provider IDs are numeric. Normalize int and string forms to one key.
                if isinstance(cid, bool) or not isinstance(cid, (str, int)):
                    raise TourError("BAD_CONTENT_ID")
                cid = str(cid)
                if not cid.isascii() or not cid.isdigit():
                    raise TourError("BAD_CONTENT_ID")
                cid = int(cid)
                if cid in seen or cid in page_ids:
                    raise TourError("DUPLICATE_CONTENT_ID")
                page_ids.add(cid)
            seen.update(page_ids)
        except TourError as ex:
            print(f"[tourapi] op={op} page={page} received={len(out)} "
                  f"total={total} status={ex} aborted=1", file=sys.stderr, flush=True)
            raise
        out.extend(items)
        if len(out) == total:
            print(f"[tourapi] op={op} pages={page} received={len(out)} "
                  f"total={total} status=OK", file=sys.stderr, flush=True)
            return out
        time.sleep(0.3)
    raise TourError("PAGE_LIMIT")


def norm_facility(it):
    lat, lng = it.get("mapy"), it.get("mapx")  # TourAPI: mapy=위도, mapx=경도
    if not in_kr(lat, lng):
        return None
    return {"contentid": it.get("contentid"), "name": (it.get("title") or "").strip(),
            "addr": (it.get("addr1") or "").strip(), "lat": float(lat), "lng": float(lng),
            "tel": it.get("tel", ""), "homepage": "", "image": it.get("firstimage", ""),
            "cat": it.get("cat3", ""), "areacode": it.get("areacode", ""),
            "contenttypeid": it.get("contenttypeid", "")}

def norm_festival(it):
    lat, lng = it.get("mapy"), it.get("mapx")
    return {"contentid": it.get("contentid"), "name": (it.get("title") or "").strip(),
            "addr": (it.get("addr1") or "").strip(),
            "lat": float(lat) if in_kr(lat, lng) else None,
            "lng": float(lng) if in_kr(lat, lng) else None,
            "eventstartdate": it.get("eventstartdate", ""), "eventenddate": it.get("eventenddate", ""),
            "tel": it.get("tel", ""), "image": it.get("firstimage", ""),
            "contenttypeid": it.get("contenttypeid", "")}

def main():
    if not env.get("DATA_GO_KR_KEY"):
        print("DATA_GO_KR_KEY 없음"); sys.exit(2)
    print("=== TourAPI KorService2 실데이터 수집 ===")
    deadline = time.monotonic() + TOUR_BUDGET
    try:
        collect(deadline)
    except TourError as ex:
        print(f"TourAPI 수집 실패({ex}) -> 저장 안 함")
        sys.exit(2)


def collect(deadline):
    # 1) 문화시설 전국 (contentTypeId=14)
    fac_raw = fetch_paged("areaBasedList2", "contentTypeId=14&arrange=C", deadline=deadline)
    facilities = [f for f in (norm_facility(x) for x in fac_raw) if f]
    print(f"문화시설(14): 원본 {len(fac_raw)} -> 좌표유효 {len(facilities)}건")
    print(f"[tourapi] facilities_valid={len(facilities)}", file=sys.stderr, flush=True)
    # 2) 축제 (contentTypeId=15). 장기 진행 행사를 놓치지 않도록 1년 전 시작분부터 조회
    start = (TODAY - datetime.timedelta(days=365)).strftime("%Y%m%d")
    fes_raw = fetch_paged("searchFestival2", f"eventStartDate={start}&arrange=C", deadline=deadline)
    festivals = [norm_festival(x) for x in fes_raw]
    # 진행/예정만 (종료일 >= 오늘) — 신선도
    today = TODAY.strftime("%Y%m%d")
    live_fes = [f for f in festivals if (f["eventenddate"] or "99999999") >= today]
    print(f"축제(15): 원본 {len(fes_raw)} -> 진행/예정 {len(live_fes)}건 (종료 {len(festivals)-len(live_fes)} 제외)")
    print(f"[tourapi] festivals_raw={len(fes_raw)} "
          f"festivals_live={len(live_fes)}", file=sys.stderr, flush=True)
    # API 장애로 결과가 비정상적으로 적으면 기존 파일을 덮어쓰지 않고 중단 (기존 데이터로 서비스 유지)
    if len(facilities) < 1500 or len(fes_raw) == 0:
        print(f"수집량 비정상(문화시설 {len(facilities)}, 축제 {len(fes_raw)}) -> 저장 안 함"); sys.exit(2)
    write_json(rp("data", "raw", "tourapi_facilities.json"), facilities)
    write_json(rp("data", "raw", "tourapi_festivals.json"), live_fes)
    with open(rp("state", "tourapi_result.txt"), "w", encoding="utf-8") as f:
        f.write(f"facilities={len(facilities)} festivals_live={len(live_fes)}")
    print("저장: real/data/raw/tourapi_facilities.json, tourapi_festivals.json")

if __name__ == "__main__":
    main()

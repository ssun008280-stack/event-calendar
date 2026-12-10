"""매일 행사 데이터를 모아 events.json으로 저장하는 스크립트.

- 축제·행사: 한국관광공사 국문 관광정보 서비스 (searchFestival2 + detailIntro2)
- 전시 + 문화행사: 한국문화정보원 한눈에보는문화정보조회서비스 (기간별 목록)
- 팝업: 구글 시트(웹에 게시한 CSV) – 선택 사항

필요한 환경 변수
  DATA_GO_KR_KEY    공공데이터포털 일반 인증키(Decoding)
  POPUP_SHEET_CSV   (선택) 팝업 구글 시트를 CSV로 게시한 주소
"""
import csv
import datetime as dt
import html
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

KEY = os.environ.get("DATA_GO_KR_KEY", "").strip()
SHEET = os.environ.get("POPUP_SHEET_CSV", "").strip()
KST = dt.timezone(dt.timedelta(hours=9))
TODAY = dt.datetime.now(KST).date()
FROM = TODAY - dt.timedelta(days=31)   # 지난달도 조금 보이게
TO = TODAY + dt.timedelta(days=120)    # 4달 뒤까지
MAX_DETAIL = 400                       # 예약 정보 상세 조회 최대 횟수 (하루 호출 한도 보호)

REGIONS = [
    ("서울", "서울"), ("부산", "부산"), ("대구", "대구"), ("인천", "인천"), ("광주", "광주"),
    ("대전", "대전"), ("울산", "울산"), ("세종", "세종"), ("경기", "경기"), ("강원", "강원"),
    ("충청북", "충북"), ("충북", "충북"), ("충청남", "충남"), ("충남", "충남"),
    ("전라북", "전북"), ("전북", "전북"), ("전라남", "전남"), ("전남", "전남"),
    ("경상북", "경북"), ("경북", "경북"), ("경상남", "경남"), ("경남", "경남"), ("제주", "제주"),
]
URL_RE = re.compile(r"https?://[^\s\"'<>]+")


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def region_of(*texts):
    for t in texts:
        t = (t or "").strip()
        for prefix, name in REGIONS:
            if t.startswith(prefix):
                return name
    for t in texts:
        for prefix, name in REGIONS:
            if prefix in (t or ""):
                return name
    return "기타"


def ymd(s):
    s = re.sub(r"\D", "", str(s or ""))[:8]
    if len(s) != 8:
        return ""
    try:
        return dt.date(int(s[:4]), int(s[4:6]), int(s[6:])).isoformat()
    except ValueError:
        return ""


def clean(s, n=60):
    s = re.sub(r"<[^>]+>", " ", html.unescape(str(s or "")))
    s = re.sub(r"\s+", " ", s).strip()
    return s[:n]


def first_url(s):
    m = URL_RE.search(html.unescape(str(s or "")))
    return m.group(0).rstrip(".,)") if m else ""


def get(url, params, tries=3):
    q = urllib.parse.urlencode(params)
    req = urllib.request.Request(url + "?" + q, headers={"User-Agent": "event-calendar/1.0"})
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:  # 네트워크 오류는 잠깐 쉬고 다시
            log(f"  요청 실패 ({i + 1}/{tries}): {e}")
            time.sleep(2 + i * 3)
    return ""


def parse_items(text):
    """JSON 또는 XML 응답에서 item 목록과 전체 개수를 꺼낸다."""
    text = (text or "").strip()
    if not text:
        return [], 0, "빈 응답"
    if text.startswith("{"):
        try:
            j = json.loads(text)
        except ValueError:
            return [], 0, text[:200]
        body = (j.get("response") or {}).get("body") or {}
        head = (j.get("response") or {}).get("header") or {}
        items = (body.get("items") or {})
        items = items.get("item", []) if isinstance(items, dict) else []
        if isinstance(items, dict):
            items = [items]
        total = int(body.get("totalCount") or 0)
        msg = head.get("resultMsg", "")
        return items, total, msg
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return [], 0, text[:200]
    items = [{c.tag: (c.text or "") for c in it} for it in root.iter("item")]
    total = root.findtext(".//totalCount") or "0"
    msg = root.findtext(".//resultMsg") or root.findtext(".//returnAuthMsg") or ""
    return items, int(re.sub(r"\D", "", total) or 0), msg


# ---------------------------------------------------------------- 관광공사
TOUR = "https://apis.data.go.kr/B551011/KorService2"
TOUR_BASE = {"serviceKey": KEY, "MobileOS": "ETC", "MobileApp": "EventCalendar", "_type": "json"}


def fetch_festivals():
    out, page = [], 1
    while True:
        text = get(TOUR + "/searchFestival2", {**TOUR_BASE, "eventStartDate": FROM.strftime("%Y%m%d"),
                                                "numOfRows": 200, "pageNo": page, "arrange": "A"})
        items, total, msg = parse_items(text)
        if page == 1:
            log(f"[축제] 전체 {total}개 ({msg})")
        out += items
        if not items or len(out) >= total or page >= 20:
            break
        page += 1
    events = []
    for it in out:
        start, end = ymd(it.get("eventstartdate")), ymd(it.get("eventenddate"))
        if not start or not end or end < FROM.isoformat() or start > TO.isoformat():
            continue
        addr = clean(it.get("addr1"), 80)
        events.append({
            "id": "t" + str(it.get("contentid", "")), "cat": "fes", "name": clean(it.get("title"), 80),
            "region": region_of(addr), "venue": addr or "장소 정보 없음", "start": start, "end": end,
            "price": "", "entry": "", "book": "", "link": "", "src": "한국관광공사 TourAPI",
            "_cid": str(it.get("contentid", "")),
        })
    # 앞으로 열리는(또는 진행 중인) 행사부터 상세 정보로 예약 링크·요금을 채운다
    events.sort(key=lambda e: (e["end"] < TODAY.isoformat(), e["start"]))
    for e in events[:MAX_DETAIL]:
        text = get(TOUR + "/detailIntro2", {**TOUR_BASE, "contentId": e["_cid"], "contentTypeId": 15})
        items, _, _ = parse_items(text)
        if not items:
            continue
        d = items[0]
        booking = d.get("bookingplace", "")
        fee = clean(d.get("usetimefestival"), 40)
        homepage = first_url(d.get("eventhomepage"))
        if fee:
            e["price"] = fee
        if homepage:
            e["link"] = homepage
        if clean(booking):
            url = first_url(booking)
            if "현장" in booking and not url:
                e["entry"] = "현장 웨이팅"
            else:
                e["entry"] = "예약"
                e["book"] = url or homepage
        time.sleep(0.05)
    for e in events:
        e.pop("_cid", None)
    log(f"[축제] 달력에 넣은 행사 {len(events)}개")
    return events


# ---------------------------------------------------------------- 문화정보원
CULTURE = "https://apis.data.go.kr/B553457/cultureinfo"


def fetch_culture(service_tp, cat, label):
    out = []
    for path in ("/period2", "/period"):
        page, got = 1, []
        while True:
            text = get(CULTURE + path, {"serviceKey": KEY, "PageNo": page, "numOfrows": 200,
                                        "serviceTp": service_tp, "from": FROM.strftime("%Y%m%d"),
                                        "to": TO.strftime("%Y%m%d")})
            items, total, msg = parse_items(text)
            if page == 1:
                log(f"[{label}] {path} 전체 {total}개 ({msg or text[:120]!r})")
            got += items
            if not items or len(got) >= total or page >= 30:
                break
            page += 1
        if got:
            out = got
            break
    events = []
    for it in out:
        g = {k.lower(): v for k, v in it.items()}
        start, end = ymd(g.get("startdate")), ymd(g.get("enddate"))
        if not start or not end or end < FROM.isoformat() or start > TO.isoformat():
            continue
        realm = g.get("realmname", "")
        if cat == "exh" and realm and "전시" not in realm and "미술" not in realm:
            continue  # 공연은 빼고 전시만
        place = clean(g.get("place"), 60)
        events.append({
            "id": "c" + str(g.get("seq", "")), "cat": cat, "name": clean(g.get("title"), 80),
            "region": region_of(g.get("area"), place), "venue": place or "장소 정보 없음",
            "start": start, "end": end, "price": "", "entry": "", "book": "",
            "link": first_url(g.get("url")), "src": "한국문화정보원 문화정보 API",
        })
    log(f"[{label}] 달력에 넣은 행사 {len(events)}개")
    return events


# ---------------------------------------------------------------- 팝업 시트
def fetch_popups():
    if not SHEET:
        log("[팝업] 구글 시트 주소가 없어서 건너뜀")
        return []
    text = get(SHEET, {})
    rows = list(csv.DictReader(io.StringIO(text)))
    events = []
    for i, r in enumerate(rows):
        r = {(k or "").strip(): (v or "").strip() for k, v in r.items()}
        start, end = ymd(r.get("시작일")), ymd(r.get("종료일") or r.get("시작일"))
        if not r.get("이름") or not start or not end:
            continue
        entry = r.get("입장", "")
        entry = "예약" if "예약" in entry else ("현장 웨이팅" if "웨이팅" in entry else "")
        events.append({
            "id": f"p{i}", "cat": "pop", "name": r["이름"][:80],
            "region": r.get("지역") or region_of(r.get("장소")), "venue": r.get("장소", "")[:60],
            "start": start, "end": end, "price": r.get("요금", "")[:40], "entry": entry,
            "book": first_url(r.get("예약링크")), "link": first_url(r.get("공식링크")),
            "memo": r.get("메모", "")[:200], "src": "팝업 시트",
        })
    log(f"[팝업] 시트에서 {len(events)}개")
    return events


def main():
    if not KEY:
        sys.exit("DATA_GO_KR_KEY가 비어 있어요. GitHub Secrets에 인증키를 넣었는지 확인해 주세요.")
    events = []
    for name, fn in (("축제", fetch_festivals),
                     ("전시", lambda: fetch_culture("A", "exh", "전시")),
                     ("문화행사", lambda: fetch_culture("B", "fes", "문화행사")),
                     ("팝업", fetch_popups)):
        try:
            events += fn()
        except Exception as e:  # 한 곳이 실패해도 나머지는 저장
            log(f"[{name}] 실패: {e!r}")
    # 같은 이름·시작일 중복 제거
    seen, uniq = set(), []
    for e in events:
        k = (e["name"].replace(" ", ""), e["start"])
        if e["name"] and k not in seen:
            seen.add(k)
            uniq.append(e)
    if not uniq:
        sys.exit("가져온 행사가 하나도 없어요. 위 로그에서 오류 메시지를 확인해 주세요. (기존 events.json은 그대로 둡니다)")
    data = {"updated": dt.datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "events": uniq}
    with open("events.json", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    log(f"저장 완료: 행사 {len(uniq)}개")


if __name__ == "__main__":
    main()

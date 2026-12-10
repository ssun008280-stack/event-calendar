"""매일 행사 데이터를 모아 events.json으로 저장하는 스크립트.

- 축제·행사: 한국관광공사 국문 관광정보 서비스 (searchFestival2 + detailIntro2)
- 전시 + 문화행사: 한국문화정보원 한눈에보는문화정보조회서비스 (기간별 목록)
- 팝업: Claude API 웹 검색으로 뉴스에서 자동 수집 + 구글 시트(선택)

필요한 환경 변수
  DATA_GO_KR_KEY    공공데이터포털 일반 인증키(Decoding)
  ANTHROPIC_API_KEY (선택) 팝업 자동 수집용 Claude API 키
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
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

KEY = os.environ.get("DATA_GO_KR_KEY", "").strip()
SHEET = os.environ.get("POPUP_SHEET_CSV", "").strip()
AI_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
AI_MODEL = os.environ.get("AI_MODEL", "claude-haiku-5-5").strip()
AI_SEARCHES = int(os.environ.get("AI_SEARCHES", "5"))  # 한 번 실행할 때 검색 횟수 (1회 약 $0.01)
AI_WEEKDAYS = {int(x) for x in os.environ.get("AI_WEEKDAYS", "0,3").split(",") if x.strip().isdigit()}  # 0=월 … 6=일
FORCE_AI = os.environ.get("FORCE_AI", "").lower() == "true"  # Actions에서 직접 실행하면 요일과 상관없이 검색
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


# ---------------------------------------------------------------- 팝업 AI 수집
AI_PROMPT = """오늘은 {today}이에요. 한국에서 지금 열려 있거나 앞으로 30일 안에 여는 브랜드 팝업스토어를 웹 검색으로 최대한 많이 찾아주세요.
뉴스 기사, 보도자료, 백화점·쇼핑몰 공지를 우선으로 보고, 성수·홍대·한남·더현대 서울·롯데월드몰·신세계·스타필드와 부산·대구 같은 지역 팝업도 찾아주세요.
기간(시작일, 종료일)과 장소가 확인되는 팝업만 넣고, 추측한 값은 넣지 마세요.
예약 링크는 출처에 실제로 나온 주소(네이버 예약, 캐치테이블, 브랜드 사이트 등)만 넣고, 없으면 빈 문자열로 두세요.

마지막 답변은 아래 형식의 JSON 배열 하나만, ```json 코드 블록 안에 써주세요. 다른 설명은 쓰지 마세요.
[{{"name":"브랜드명 + 팝업 이름","region":"서울|경기|부산|대구|인천|광주|대전|울산|세종|강원|충북|충남|전북|전남|경북|경남|제주",
"venue":"장소(건물·층·동네)","start":"YYYY-MM-DD","end":"YYYY-MM-DD",
"entry":"예약|현장 웨이팅|자유","book":"예약 링크 또는 빈 문자열","link":"출처 기사나 공식 페이지 주소","price":"무료 또는 요금"}}]"""


def ai_post(payload):
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=json.dumps(payload).encode(), headers={
        "content-type": "application/json", "x-api-key": AI_KEY, "anthropic-version": "2023-06-01"})
    for i in range(3):
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.loads(r.read().decode("utf-8")), ""
        except urllib.error.HTTPError as e:
            err = e.read().decode("utf-8", "replace")[:400]
            if e.code in (429, 500, 502, 503, 529) and i < 2:  # 잠깐 바쁜 경우는 쉬었다가 다시
                log(f"[팝업 AI] API 잠시 바쁨({e.code}), 다시 시도")
                time.sleep(20 * (i + 1))
                continue
            return None, f"{e.code}: {err}"
        except Exception as e:
            if i < 2:
                time.sleep(10)
                continue
            return None, repr(e)
    return None, "알 수 없는 오류"


def ai_call(messages, tool_choice=None, tools=True):
    payload = {"model": AI_MODEL, "max_tokens": 16000, "messages": messages,
               "thinking": {"type": "disabled"}}  # 생각하는 데 글자 한도를 쓰지 않게
    if tools:
        payload["tools"] = [{"type": "web_search_20250305", "name": "web_search", "max_uses": AI_SEARCHES,
                             "user_location": {"type": "approximate", "city": "Seoul", "country": "KR",
                                               "timezone": "Asia/Seoul"}}]
    if tool_choice:
        payload["tool_choice"] = tool_choice
    res, err = ai_post(payload)
    # 모델이 받아주지 않는 옵션이 있으면 그 옵션만 빼고 한 번 더
    for opt in ("thinking", "tool_choice"):
        if res is None and err.startswith("400") and opt in err and opt in payload:
            log(f"[팝업 AI] '{opt}' 옵션을 빼고 다시 요청")
            payload.pop(opt)
            res, err = ai_post(payload)
    if res is None:
        log(f"[팝업 AI] API 오류 {err}")
    return res


def text_of(res):
    return "".join(b.get("text", "") for b in (res or {}).get("content", []) if b.get("type") == "text")


def parse_list(text):
    """AI 답변에서 팝업 목록(JSON 배열)을 최대한 너그럽게 꺼낸다."""
    m = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.S) or re.search(r"(\[\s*(?:\{.*\}\s*,?)?\s*\])", text, re.S)
    if not m:
        return None
    raw = m.group(1)
    for cand in (raw, re.sub(r",\s*([\]}])", r"\1", raw)):  # 끝에 붙은 쉼표 허용
        try:
            v = json.loads(cand)
            return v if isinstance(v, list) else None
        except ValueError:
            pass
    rows = []  # 그래도 안 되면 { … } 하나씩 따로 읽기
    for obj in re.findall(r"\{[^{}]*\}", raw, re.S):
        try:
            rows.append(json.loads(re.sub(r",\s*}", "}", obj)))
        except ValueError:
            pass
    return rows


def kdate(s):
    """'2026-12-05', '2026.12.5', '12월 5일' 같은 날짜를 YYYY-MM-DD로."""
    s = str(s or "").strip()
    m = re.search(r"(20\d\d)\D{1,3}(\d{1,2})\D{1,3}(\d{1,2})", s)
    if m:
        y, mo, d = map(int, m.groups())
    else:
        m = re.search(r"(\d{1,2})\s*월\s*(\d{1,2})\s*일", s)
        if not m:
            return ""
        mo, d = map(int, m.groups())
        y = TODAY.year + (1 if mo < TODAY.month - 6 else 0) - (1 if mo > TODAY.month + 6 else 0)
    try:
        return dt.date(y, mo, d).isoformat()
    except ValueError:
        return ""


def search_digest(messages):
    """검색 결과의 제목·주소만 글로 모은다 (마지막 수단용)."""
    lines = []
    for msg in messages:
        if msg["role"] != "assistant" or not isinstance(msg["content"], list):
            continue
        for b in msg["content"]:
            if b.get("type") == "web_search_tool_result" and isinstance(b.get("content"), list):
                for r in b["content"]:
                    if r.get("type") == "web_search_result":
                        lines.append(f"- {r.get('title', '')} ({r.get('page_age') or '날짜 없음'}) {r.get('url', '')}")
            elif b.get("type") == "text" and b.get("text", "").strip():
                lines.append(b["text"].strip())
    return "\n".join(lines)[:30000]


FOLLOW_UP = ("더 검색하지 말고, 지금까지 검색한 결과만으로 위에서 말한 형식의 JSON 배열을 ```json 코드 블록 하나로만 써주세요. "
             "확인된 팝업이 없으면 [] 를 써주세요.")


def fetch_popups_ai():
    if not AI_KEY:
        log("[팝업 AI] ANTHROPIC_API_KEY가 없어서 건너뜀")
        return []
    if TODAY.weekday() not in AI_WEEKDAYS and not FORCE_AI:
        log("[팝업 AI] 오늘은 검색하는 요일이 아니라 건너뜀 (월·목만 검색, 비용 절약)")
        return []
    prompt = AI_PROMPT.format(today=TODAY.isoformat())
    messages = [{"role": "user", "content": prompt}]
    searches, res = 0, None
    for _ in range(4):  # 검색이 길어지면 pause_turn으로 끊겨서 이어서 요청
        res = ai_call(messages)
        if not res:
            return []
        searches += ((res.get("usage") or {}).get("server_tool_use") or {}).get("web_search_requests", 0)
        kept = [b for b in res.get("content", []) if b.get("type") not in ("thinking", "redacted_thinking")]
        if kept:
            messages = messages + [{"role": "assistant", "content": kept}]
        if res.get("stop_reason") != "pause_turn":
            break
    log(f"[팝업 AI] 웹 검색 {searches}회 (끝난 이유: {res.get('stop_reason')}, "
        f"블록: {', '.join(sorted({b.get('type', '?') for b in res.get('content', [])}))})")
    rows = parse_list(text_of(res))
    # 2단계: 검색만 하고 정리를 못 했으면, 검색 없이 지금까지 찾은 걸로 목록만 써달라고 요청
    if rows is None and messages[-1]["role"] == "assistant":
        log("[팝업 AI] 정리된 목록이 없어서 한 번 더 요청 (검색 없이)")
        res2 = ai_call(messages + [{"role": "user", "content": FOLLOW_UP}], tool_choice={"type": "none"})
        rows = parse_list(text_of(res2))
    # 3단계: 그래도 안 되면 검색 결과 제목들만 글로 넘겨서 정리 (도구 없이, 아주 저렴)
    if rows is None:
        digest = search_digest(messages)
        if digest:
            log("[팝업 AI] 검색 결과 제목으로 정리 요청 (마지막 수단)")
            res3 = ai_call([{"role": "user", "content": prompt + "\n\n아래는 이미 검색해 둔 결과예요. 새로 검색하지 말고 이것만 보고 답해 주세요.\n" + digest}], tools=False)
            rows = parse_list(text_of(res3))
    if rows is None:
        log("[팝업 AI] 결과에서 목록을 찾지 못함: " + text_of(res)[:300].replace("\n", " "))
        return []
    names = {n for _, n in REGIONS}
    events = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        name, start, end = clean(r.get("name"), 80), kdate(r.get("start")), kdate(r.get("end") or r.get("start"))
        if not name or not start or not end or end < start or end < TODAY.isoformat():
            continue
        entry = str(r.get("entry", ""))
        entry = "예약" if ("예약" in entry or "예매" in entry) else ("현장 웨이팅" if "웨이팅" in entry or "현장" in entry else "")
        venue = clean(r.get("venue"), 60)
        region = clean(r.get("region"), 10)
        region = region if region in names else region_of(region, venue)
        events.append({
            "id": "a" + re.sub(r"\W", "", name)[:24] + start.replace("-", ""), "cat": "pop", "name": name,
            "region": region, "venue": venue or "장소 정보 없음", "start": start, "end": end,
            "price": clean(r.get("price"), 30), "entry": entry,
            "book": first_url(r.get("book")) if entry == "예약" else "", "link": first_url(r.get("link")),
            "src": "뉴스 자동 수집 (Claude 웹 검색)",
        })
    log(f"[팝업 AI] 찾은 팝업 {len(events)}개")
    return events


def previous_ai_popups():
    """어제까지 찾아둔 팝업 중 아직 안 끝난 것은 유지 (오늘 검색에서 빠져도 사라지지 않게)."""
    try:
        with open("events.json", encoding="utf-8") as f:
            old = json.load(f).get("events", [])
    except Exception:
        return []
    keep = [e for e in old if str(e.get("src", "")).startswith("뉴스 자동 수집") and e.get("end", "") >= TODAY.isoformat()]
    log(f"[팝업 AI] 이전에 찾아둔 팝업 {len(keep)}개 유지")
    return keep


def main():
    if not KEY:
        sys.exit("DATA_GO_KR_KEY가 비어 있어요. GitHub Secrets에 인증키를 넣었는지 확인해 주세요.")
    events = []
    for name, fn in (("축제", fetch_festivals),
                     ("전시", lambda: fetch_culture("A", "exh", "전시")),
                     ("문화행사", lambda: fetch_culture("B", "fes", "문화행사")),
                     ("팝업", fetch_popups),
                     ("팝업 AI", fetch_popups_ai),
                     ("이전 팝업", previous_ai_popups)):
        try:
            events += fn()
        except Exception as e:  # 한 곳이 실패해도 나머지는 저장
            log(f"[{name}] 실패: {e!r}")
    # 같은 이름·시작일 중복 제거
    seen, uniq = set(), []
    for e in events:
        n = re.sub(r"\W", "", e["name"]).lower()
        k = ("pop", n) if e["cat"] == "pop" else (n, e["start"])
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

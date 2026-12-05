"""B 워크플로 (GitHub Actions 버전)
우버서제스트 CSV(Drive 폴더) → S4 판정 → S5 경쟁 검색(SerpApi) → 키워드-창고 기록.

환경변수
  TOPIC                소재명 (예: 베트남 오토바이 면허)
  CSV_FOLDER_ID        CSV가 들어 있는 Drive 폴더 ID
  CSV_HOURS            최근 N시간 안에 올린 CSV만 사용 (기본 24, 0이면 제한 없음)
  FILE_NAMES           (선택) 파일명에 이 글자가 들어간 CSV만 사용, 쉼표 구분
  CSV_DIR              (테스트용) 로컬 폴더. 지정하면 Drive 대신 사용
  MAIN_OVERRIDE        (선택) 메인 키워드를 직접 지정
  MUST_WORDS           (선택) 메인 후보가 포함해야 할 단어, 쉼표 구분
  DRY_RUN              '1'이면 시트에 쓰지 않고 출력만
  SERPAPI_KEY, GOOGLE_CREDENTIALS
  WAREHOUSE_SHEET_ID   키워드-창고
  S5_LOG_SHEET_ID      소재-검색결과-로그
"""
import csv
import io
import json
import math
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests

MAIN_MIN_VOL = 100
SUB_MIN_VOL = 30
MAX_DIFF = 40
RECHECK_DAYS = 30
TZ = ZoneInfo("Asia/Ho_Chi_Minh")

# ---------- CSV 읽기 ----------

KEY_COLS = ("keyword", "키워드")
VOL_COLS = ("volume", "검색량", "search volume")
DIFF_COLS = ("seo difficulty", "seo 난이도", "seo난이도", "난이도")


def pick(header, names):
    low = {h.strip().lower(): h for h in header}
    for n in names:
        if n in low:
            return low[n]
    return None


def to_int(v):
    try:
        return int(float(str(v).replace(",", "").strip()))
    except (ValueError, TypeError):
        return 0


def decode(data):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    for enc in ("utf-8-sig", "cp949"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def parse_csv(text, source):
    text = text.lstrip("\ufeff")
    first = text.split("\n", 1)[0]
    delim = "\t" if first.count("\t") > first.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delim)
    header = reader.fieldnames or []
    k, v, d = pick(header, KEY_COLS), pick(header, VOL_COLS), pick(header, DIFF_COLS)
    if not (k and v and d):
        raise ValueError(f"{source}: 열 이름을 알 수 없음 {header}")
    out = []
    for row in reader:
        kw = (row.get(k) or "").strip()
        if kw:
            out.append((kw, to_int(row.get(v)), to_int(row.get(d))))
    return out


def load_local(csv_dir):
    items = []
    for name in sorted(os.listdir(csv_dir)):
        if name.lower().endswith(".csv"):
            with open(os.path.join(csv_dir, name), "rb") as f:
                items += parse_csv(decode(f.read()), name)
            print(f"CSV 읽음: {name}")
    return items, [], []


def drive_service(creds_info):
    from google.oauth2.service_account import Credentials
    from googleapiclient.discovery import build
    creds = Credentials.from_service_account_info(
        creds_info, scopes=["https://www.googleapis.com/auth/drive"])
    return build("drive", "v3", credentials=creds, cache_discovery=False)


GSHEET = "application/vnd.google-apps.spreadsheet"
FOLDER = "application/vnd.google-apps.folder"


def load_drive(svc, folder_id, hours, name_filters, topic, must_words):
    """폴더 바로 아래 CSV만 읽는다(하위 폴더 제외). 반환: (items, used, notes)."""
    q = f"'{folder_id}' in parents and trashed = false and mimeType != '{FOLDER}'"
    if hours > 0:
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        q += f" and modifiedTime > '{since}'"
    res = svc.files().list(q=q, fields="files(id,name,mimeType,modifiedTime,size)",
                           supportsAllDrives=True, includeItemsFromAllDrives=True,
                           orderBy="modifiedTime", pageSize=100).execute()
    files = res.get("files", [])
    items, used, notes = [], [], []
    for f in files:
        name = f["name"]
        is_csv = f["mimeType"] == "text/csv" or name.lower().endswith(".csv") or f["mimeType"] == GSHEET
        if not is_csv:
            continue
        if name_filters and not any(n in name for n in name_filters):
            print(f"건너뜀(파일명 불일치): {name}")
            continue
        if f["mimeType"] == GSHEET:
            data = svc.files().export_media(fileId=f["id"], mimeType="text/csv").execute()
        else:
            if f.get("size") == "0":
                print(f"건너뜀(빈 파일, 업로드 중일 수 있음): {name}")
                notes.append(f"빈 파일 건너뜀 {name}")
                continue
            data = svc.files().get_media(fileId=f["id"], supportsAllDrives=True).execute()
        try:
            rows = parse_csv(decode(data), name)
        except ValueError as e:
            print(f"건너뜀(형식 오류): {e}")
            notes.append(f"형식 오류 건너뜀 {name}")
            continue
        rel = sum(1 for kw, _, _ in rows if relevant(kw, topic, must_words))
        top = max(rows, key=lambda x: x[1])[0] if rows else ""
        print(f"CSV 확인: {name} | 키워드 {len(rows)}개 | 소재 관련 {rel}개 | 검색량 최고 '{top}' | {f['modifiedTime']}")
        if not rows or rel == 0:
            print(f"  → 소재와 무관해 보여 건너뜀: {name}")
            notes.append(f"무관 건너뜀 {name}")
            continue
        items += rows
        used.append((f["id"], name, len(rows)))
    if not used:
        raise RuntimeError("사용할 CSV가 없음 (폴더에 없거나, 시간 범위·파일명·소재와 맞지 않음). "
                           + ("; ".join(notes) if notes else ""))
    return items, used, notes


def archive_files(svc, folder_id, used):
    """처리한 CSV만 '처리완료' 하위 폴더로 옮긴다. 실패해도 기록은 이미 끝난 상태."""
    q = (f"'{folder_id}' in parents and trashed = false and mimeType = '{FOLDER}' "
         "and name = '처리완료'")
    r = svc.files().list(q=q, fields="files(id)", supportsAllDrives=True,
                         includeItemsFromAllDrives=True).execute().get("files", [])
    if r:
        dest = r[0]["id"]
    else:
        dest = svc.files().create(body={"name": "처리완료", "mimeType": FOLDER, "parents": [folder_id]},
                                  fields="id", supportsAllDrives=True).execute()["id"]
    for fid, name, _ in used:
        svc.files().update(fileId=fid, addParents=dest, removeParents=folder_id,
                           fields="id", supportsAllDrives=True).execute()
        print(f"처리완료로 이동: {name}")


def merge(items):
    """같은 키워드(띄어쓰기까지 같은 것)는 검색량이 큰 쪽을 남긴다."""
    best = {}
    for kw, vol, diff in items:
        key = re.sub(r"\s+", " ", kw).strip().lower()  # 띄어쓰기가 다른 표현은 서로 다른 키워드로 둔다
        if key not in best or vol > best[key][1]:
            best[key] = (kw, vol, diff)
    return list(best.values())


# ---------- S4 판정 ----------

def relevant(kw, topic, must_words):
    k = re.sub(r"\s+", "", kw)
    if must_words:
        return any(re.sub(r"\s+", "", w) in k for w in must_words)
    tokens = [t for t in topic.split() if t]
    if not tokens:
        return True
    need = max(1, math.ceil(len(tokens) / 2))
    hit = sum(1 for t in tokens if t in k)
    return hit >= need


def judge(items, topic, must_words, override):
    """반환: (main, subs, all_sorted). main은 (kw, vol, diff) 또는 None."""
    allk = sorted(items, key=lambda x: (-x[1], x[2]))
    if override:
        o = re.sub(r"\s+", "", override)
        hit = [x for x in allk if re.sub(r"\s+", "", x[0]) == o]
        main = hit[0] if hit else (override, 0, 0)
    else:
        cands = [x for x in allk
                 if x[1] >= MAIN_MIN_VOL and x[2] <= MAX_DIFF and relevant(x[0], topic, must_words)]
        main = cands[0] if cands else None
    if main is None:
        return None, [], allk
    subs = [x for x in allk
            if x[0] != main[0] and x[1] >= SUB_MIN_VOL and x[2] <= MAX_DIFF
            and relevant(x[0], topic, must_words)]
    return main, subs, allk


def fmt(x):
    return f"{x[0]}({x[1]}/{x[2]})"


# ---------- S5 ----------

CATS = [
    ("유튜브", ("youtube.com", "youtu.be")),
    ("블로그", ("blog.naver.com", "tistory.com", "brunch.co.kr", "velog.io", "blog.me",
              "medium.com", "blogspot.com", "wordpress.com")),
    ("커뮤니티", ("reddit.com", "cafe.naver.com", "cafe.daum.net", "dcinside.com", "teamblind.com",
               "clien.net", "ppomppu.co.kr", "fmkorea.com", "theqoo.net", "kin.naver.com", "quora.com",
               "tripadvisor.co.kr/showtopic", "ruliweb.com", "mlbpark.donga.com")),
    ("SNS", ("instagram.com", "facebook.com", "twitter.com", "x.com", "tiktok.com", "threads.net")),
    ("백과", ("namu.wiki", "wikipedia.org", "doopedia.co.kr", "terms.naver.com", "encykorea.aks.ac.kr")),
    ("공식기관", (".go.kr", ".gov.vn", ".gov", "koroad.or.kr", "vietnam.travel", "unesco.org")),
    ("언론", ("news.naver.com", "chosun.com", "joongang.co.kr", "donga.com", "hani.co.kr", "khan.co.kr",
            "yna.co.kr", "mk.co.kr", "hankyung.com", "sedaily.com", "newsis.com", "nocutnews.co.kr",
            "ytn.co.kr", "kbs.co.kr", "imbc.com", "sbs.co.kr", "vietnamkoreatimes.com", "insidevina.com",
            "laodong.vn", "chaovietnam.co.kr", "viethantimes.com", "goodmorningvietnam.co.kr",
            "vnexpress.net", "tuoitre.vn", "thanhnien.vn", "vietnamnet.vn", "vietnam.vn")),
]


def classify(link):
    host = (urlparse(link).netloc or "").lower()
    path = link.lower()
    for name, keys in CATS:
        for k in keys:
            if k.startswith("."):
                if host.endswith(k):
                    return name
            elif k in host or k in path:
                return name
    return "기타"


def composition(results):
    counts = {}
    for r in results:
        c = classify(r.get("link", ""))
        counts[c] = counts.get(c, 0) + 1
    order = sorted((c for c in counts if c != "기타"), key=lambda c: -counts[c])
    if "기타" in counts:
        order.append("기타")
    return "·".join(f"{c}{counts[c]}" for c in order)


def serp_search(query, api_key):
    r = requests.get("https://serpapi.com/search.json", params={
        "engine": "google", "q": query, "gl": "kr", "hl": "ko",
        "google_domain": "google.co.kr", "location": "South Korea",
        "num": 10, "api_key": api_key}, timeout=60)
    data = r.json() if r.content else {}
    if r.status_code != 200 or data.get("error"):
        err = str(data.get("error", r.text[:200])).replace(api_key, "***")
        raise RuntimeError(f"SerpApi 오류 {r.status_code}: {err}")
    return data.get("organic_results", [])[:10]


# ---------- 시트 ----------

def next_run_serial(ws):
    col = ws.col_values(3)
    nums = []
    for c in col:
        m = re.match(r"RUN-\d{8}-\d{6}-(\d+)$", c.strip())
        if m:
            nums.append(int(m.group(1)))
    return (max(nums) + 1) if nums else 1


def main():
    topic = os.environ.get("TOPIC", "").strip()
    if not topic:
        sys.exit("TOPIC이 비어 있음")
    dry = os.environ.get("DRY_RUN") == "1"
    api_key = os.environ.get("SERPAPI_KEY", "")
    override = os.environ.get("MAIN_OVERRIDE", "").strip()
    must_words = [w.strip() for w in os.environ.get("MUST_WORDS", "").split(",") if w.strip()]
    hours = int(os.environ.get("CSV_HOURS") or 24)
    name_filters = [w.strip() for w in os.environ.get("FILE_NAMES", "").split(",") if w.strip()]
    creds_raw = os.environ.get("GOOGLE_CREDENTIALS", "")
    creds_info = json.loads(creds_raw) if creds_raw else None

    # 1) CSV
    svc, folder = None, os.environ.get("CSV_FOLDER_ID", "")
    if os.environ.get("CSV_DIR"):
        items, used, notes = load_local(os.environ["CSV_DIR"])
    else:
        if not (folder and creds_info):
            sys.exit("CSV_FOLDER_ID 또는 GOOGLE_CREDENTIALS가 없음")
        svc = drive_service(creds_info)
        items, used, notes = load_drive(svc, folder, hours, name_filters, topic, must_words)
    csv_note = "사용 CSV: " + ", ".join(f"{n}({c})" for _, n, c in used) if used else ""
    if notes:
        csv_note += " / " + "; ".join(notes)
    items = merge(items)
    print(f"키워드 {len(items)}개")

    # 2) S4
    main_kw, subs, allk = judge(items, topic, must_words, override)
    now = datetime.now(TZ)
    today = now.strftime("%Y-%m-%d")
    recheck = (now + timedelta(days=RECHECK_DAYS)).strftime("%Y-%m-%d")
    run_prefix = "RUN-" + now.strftime("%Y%m%d-%H%M%S")

    if main_kw is None:
        memo = ("메인 100 이상 / 서브 30 이상 / 난이도 40 이하 미달. 조회: "
                + ", ".join(f"{x[0]} {x[1]}/{x[2]}" for x in allk))
        if csv_note:
            memo += " [" + csv_note + "]"
        row = [today, topic, None, "메인없음", "", "", "", "", "", "", recheck, "", "", memo]
        s5_rows, comp = [], ""
    else:
        s5_rows, comp = [], ""
        if not api_key:
            sys.exit("SERPAPI_KEY가 없음")
        results = serp_search(main_kw[0], api_key)
        if not results:
            sys.exit("S5 검색 결과가 비어 있음")
        comp = composition(results)
        tokens = [t for t in topic.split() if t]
        blob = " ".join((r.get("title", "") + " " + r.get("snippet", "")) for r in results)
        warn = "" if any(t in blob for t in tokens) else " [경고: S5 결과가 주제와 무관해 보임 - 확인 필요]"
        for i, r in enumerate(results, 1):
            s5_rows.append([today, topic, i, r.get("title", ""),
                            r.get("displayed_link", ""), r.get("link", ""), r.get("snippet", "")])
        memo = ""
        if not subs:
            memo = "서브 30 이상 없음. 조회: " + ", ".join(
                f"{x[0]} {x[1]}/{x[2]}" for x in allk if x[0] != main_kw[0])
        memo += warn
        if csv_note:
            memo += " [" + csv_note + "]"
        row = [today, topic, None, "조사완료", main_kw[0], main_kw[1], main_kw[2],
               ", ".join(fmt(x) for x in subs), main_kw[0], comp, recheck, "", "", memo.strip()]

    print("---- 판정 ----")
    print("상태:", row[3])
    if main_kw:
        print("메인:", fmt(main_kw))
        print("서브:", ", ".join(fmt(x) for x in subs) or "(없음)")
        print("상위결과구성:", comp)
        for r in s5_rows:
            print(f"  S5 {r[2]:>2}. [{classify(r[5])}] {r[3][:40]} | {r[4]}")
    else:
        print(row[-1][:300])
    if row[-1]:
        print("메모:", row[-1][:300])

    if dry:
        print("DRY_RUN: 시트에 쓰지 않음")
        return
    if not creds_info:
        sys.exit("GOOGLE_CREDENTIALS가 없음")

    import gspread
    gc = gspread.service_account_from_dict(creds_info)
    wh = gc.open_by_key(os.environ["WAREHOUSE_SHEET_ID"]).sheet1
    serial = next_run_serial(wh)
    row[2] = f"{run_prefix}-{serial:03d}"
    if s5_rows:
        s5 = gc.open_by_key(os.environ["S5_LOG_SHEET_ID"]).worksheet("시트1")
        s5.append_rows(s5_rows, value_input_option="RAW")
        print(f"S5 로그 {len(s5_rows)}행 기록")
    wh.append_rows([row], value_input_option="RAW")
    print("키워드-창고 기록:", row[2])
    if svc and used:
        try:
            archive_files(svc, folder, used)
        except Exception as e:  # 기록은 끝났으므로 실패해도 중단하지 않음
            print(f"경고: CSV를 처리완료로 옮기지 못함 - 다음 실행 전에 폴더에서 직접 옮기세요 ({e})")


if __name__ == "__main__":
    main()

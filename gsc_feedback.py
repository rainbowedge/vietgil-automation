#!/usr/bin/env python3
"""D 워크플로 (GSC 실적 → 키워드 창고 대조) - GitHub Actions 버전.

발행 후 구글이 실제로 보여 준 검색어(GSC 검색어×페이지)를 키워드-창고와 맞춰 보고
결과 시트(GSC-실적대조)의 탭 3개에 행을 추가한다. 창고 시트에는 쓰지 않는다.

  키워드대조  창고 키워드별 실제 노출·클릭·평균순위
  새검색어    창고에 없는데 90일 노출 2 이상인 검색어 (다음 소재 후보)
  제목점검    90일 노출 >= TITLE_MIN_IMPR, 평균순위 <= 20, 클릭 0인 페이지

저장소가 공개라 Actions 로그와 실행 요약에는 개수만 쓴다(검색어·페이지 주소 안 씀).

환경변수
  GOOGLE_CREDENTIALS   서비스 계정 JSON 전체 (GitHub Secret)
  GSC_SITE_URL         GSC 속성 (기본 https://vietgil.com/, 없으면 sc-domain:vietgil.com 도 확인)
  WAREHOUSE_SHEET_ID   키워드-창고 (읽기 전용)
  RESULT_SHEET_ID      GSC-실적대조 결과 시트
  TITLE_MIN_IMPR       제목점검 최소 90일 노출 (기본 5)
  DRY_RUN              1이면 시트에 쓰지 않고 개수만 출력
"""
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from html import unescape
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo("Asia/Ho_Chi_Minh")
GSC_SCOPES = ["https://www.googleapis.com/auth/webmasters.readonly"]
ROW_LIMIT = 25000
NEW_QUERY_MIN_IMPR = 2
TITLE_MAX_POS = 20
TITLE_MAX_PAGES = 50
DATA_LAG_DAYS = 3
# '비슷한 창고 소재' 판단에서 뺄 흔한 단어 (거의 모든 소재에 들어가 구분이 안 됨)
COMMON_TOKENS = {"베트남", "여행", "vietnam", "travel"}

TABS = {
    "키워드대조": ["실행일", "기간", "창고 실행ID", "소재", "구분", "창고 키워드", "우버 검색량",
               "우버 난이도", "일치 방식", "노출(90일)", "클릭(90일)", "평균순위(90일)",
               "노출(28일)", "노출 페이지"],
    "새검색어": ["실행일", "기간", "검색어", "노출", "클릭", "평균순위", "페이지", "비슷한 창고 소재"],
    "제목점검": ["실행일", "기간", "페이지", "현재 title", "상위 검색어(노출순)",
             "1위 검색어 title 포함", "노출", "클릭", "평균순위"],
}

SUB_RE = re.compile(r"\s*([^,()]+?)\((\d+)/(\d+)\)")


def norm(s):
    return re.sub(r"\s+", "", (s or "")).lower()


def to_int(v):
    try:
        return int(float(str(v).replace(",", "").strip()))
    except (ValueError, TypeError):
        return ""


# ---------- 0. 권한 확인 ----------

def gsc_service(creds_info):
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    creds = service_account.Credentials.from_service_account_info(creds_info, scopes=GSC_SCOPES)
    return build("searchconsole", "v1", credentials=creds, cache_discovery=False)


def pick_site(svc, wanted, client_email):
    sites = [s.get("siteUrl", "") for s in svc.sites().list().execute().get("siteEntry", [])]
    host = re.sub(r"^https?://|/$", "", wanted).removeprefix("www.")
    for cand in (wanted, f"sc-domain:{host}", f"https://{host}/", f"https://www.{host}/"):
        if cand in sites:
            return cand
    print("❌ 서비스 계정이 이 사이트의 GSC 속성에 권한이 없습니다.")
    print(f"   서비스 계정: {client_email}")
    print(f"   서비스 계정이 볼 수 있는 속성 수: {len(sites)}")
    print("   조치: Search Console → 설정 → 사용자 및 권한 → 사용자 추가 →")
    print("         위 서비스 계정 이메일을 '제한됨' 권한으로 추가한 뒤 다시 실행하세요.")
    summary(["## D 워크플로: 0단계 실패",
             f"서비스 계정 `{client_email}`이 GSC 속성에 권한이 없습니다. "
             "Search Console → 설정 → 사용자 및 권한에서 '제한됨'으로 추가한 뒤 다시 실행하세요."])
    sys.exit(2)


# ---------- 1. GSC 조회 ----------

def fetch_rows(svc, site, start, end):
    rows, start_row = [], 0
    while True:
        resp = svc.searchanalytics().query(siteUrl=site, body={
            "startDate": start, "endDate": end, "dimensions": ["query", "page"],
            "type": "web", "rowLimit": ROW_LIMIT, "startRow": start_row,
        }).execute()
        got = resp.get("rows", [])
        for r in got:
            q, p = r["keys"]
            rows.append({"query": q, "page": p, "clicks": int(r.get("clicks", 0)),
                         "impr": int(r.get("impressions", 0)), "pos": float(r.get("position", 0))})
        if len(got) < ROW_LIMIT:
            return rows
        start_row += ROW_LIMIT


# ---------- 2. 창고 읽기 ----------

def parse_warehouse(values):
    """상태 '조사완료' 행의 메인+서브. 같은 키워드는 아래쪽(최근) 행 기준."""
    out = {}
    for row in values[1:]:
        row = list(row) + [""] * (14 - len(row))
        if row[3].strip() != "조사완료":
            continue
        run_id, topic = row[2], row[1]
        main = row[4].strip()
        if main:
            out[norm(main)] = {"kw": main, "vol": to_int(row[5]), "diff": to_int(row[6]),
                               "kind": "메인", "topic": topic, "run": run_id}
        for m in SUB_RE.finditer(row[7] or ""):
            kw = m.group(1).strip()
            if kw:
                out[norm(kw)] = {"kw": kw, "vol": int(m.group(2)), "diff": int(m.group(3)),
                                 "kind": "서브", "topic": topic, "run": run_id}
    return list(out.values())


# ---------- 3. 대조 ----------

def agg(rows):
    impr = sum(r["impr"] for r in rows)
    clicks = sum(r["clicks"] for r in rows)
    pos = round(sum(r["pos"] * r["impr"] for r in rows) / impr, 1) if impr else ""
    return impr, clicks, pos


def top_pages(rows, n=3):
    by = defaultdict(int)
    for r in rows:
        by[r["page"]] += r["impr"]
    return [p for p, _ in sorted(by.items(), key=lambda x: -x[1])[:n]]


def match(warehouse, rows90, rows28):
    """창고 키워드별 결과 행 + 창고와 일치한 검색어(정규화) 집합."""
    matched_q, results = set(), []
    for w in warehouse:
        k = w["kw_n"] = norm(w["kw"])
        how = "완전"
        hit = [r for r in rows90 if norm(r["query"]) == k]
        hit28 = [r for r in rows28 if norm(r["query"]) == k]
        if not hit:
            how = "포함"
            hit = [r for r in rows90 if k and k in norm(r["query"])]
            hit28 = [r for r in rows28 if k and k in norm(r["query"])]
        if not hit:
            how = "없음"
        matched_q.update(norm(r["query"]) for r in hit)
        impr, clicks, pos = agg(hit)
        results.append({"w": w, "how": how, "impr": impr, "clicks": clicks, "pos": pos,
                        "impr28": agg(hit28)[0], "pages": top_pages(hit)})
    return results, matched_q


def new_queries(rows90, matched_q, warehouse):
    by = defaultdict(list)
    for r in rows90:
        if norm(r["query"]) not in matched_q:
            by[r["query"]].append(r)
    out = []
    for q, rs in by.items():
        impr, clicks, pos = agg(rs)
        if impr < NEW_QUERY_MIN_IMPR:
            continue
        tokens = [norm(t) for t in q.split() if len(norm(t)) >= 2 and norm(t) not in COMMON_TOKENS]
        similar = sorted({w["topic"] for w in warehouse
                          if w["topic"] and any(t in norm(w["kw"]) or t in norm(w["topic"]) for t in tokens)})
        out.append({"q": q, "impr": impr, "clicks": clicks, "pos": pos,
                    "page": top_pages(rs, 1)[0], "similar": ", ".join(similar)})
    return sorted(out, key=lambda x: -x["impr"])


def title_candidates(rows90, min_impr):
    by = defaultdict(list)
    for r in rows90:
        by[r["page"]].append(r)
    out = []
    for page, rs in by.items():
        impr, clicks, pos = agg(rs)
        if impr >= min_impr and pos != "" and pos <= TITLE_MAX_POS and clicks == 0:
            qs = defaultdict(int)
            for r in rs:
                qs[r["query"]] += r["impr"]
            top = [q for q, _ in sorted(qs.items(), key=lambda x: -x[1])[:3]]
            out.append({"page": page, "impr": impr, "clicks": clicks, "pos": pos, "top": top})
    return sorted(out, key=lambda x: -x["impr"])[:TITLE_MAX_PAGES]


def page_title(url):
    try:
        resp = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0 (vietgil-d-workflow)"})
        m = re.search(r"<title[^>]*>(.*?)</title>", resp.text, re.S | re.I)
        return unescape(m.group(1)).strip() if m else "(title 없음)"
    except requests.RequestException:
        return "(가져오기 실패)"


# ---------- 5. 기록 ----------

def summary(lines):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def bucket(vol):
    if vol == "" or vol == 0:
        return "0"
    if vol < 30:
        return "1~29"
    if vol < 100:
        return "30~99"
    return "100 이상"


def build_summary(results, n_new, n_title, period, dry):
    order = ["0", "1~29", "30~99", "100 이상"]
    stat = {b: {"n": 0, "hit": 0, "pos": []} for b in order}
    for r in results:
        s = stat[bucket(r["w"]["vol"])]
        s["n"] += 1
        if r["impr"]:
            s["hit"] += 1
            s["pos"].append(r["pos"])
    lines = [f"## D 워크플로 결과 ({period}){' — DRY_RUN, 시트 기록 안 함' if dry else ''}", "",
             "| 우버 검색량 | 창고 키워드 | 노출 잡힘 | 평균순위 |", "|---|---|---|---|"]
    for b in order:
        s = stat[b]
        avg = round(sum(s["pos"]) / len(s["pos"]), 1) if s["pos"] else "-"
        lines.append(f"| {b} | {s['n']} | {s['hit']} | {avg} |")
    lines += ["", f"- 새 검색어 후보: {n_new}개", f"- 제목 점검 후보: {n_title}개",
              "- 검색어·페이지 목록은 결과 시트에만 기록합니다(공개 저장소라 로그에 쓰지 않음)."]
    return lines


def ensure_tab(sh, name):
    import gspread
    try:
        return sh.worksheet(name)
    except gspread.exceptions.WorksheetNotFound:
        ws = sh.add_worksheet(title=name, rows=1000, cols=len(TABS[name]))
        ws.append_row(TABS[name], value_input_option="RAW")
        return ws


def main():
    creds_raw = os.environ.get("GOOGLE_CREDENTIALS", "")
    if not creds_raw:
        sys.exit("GOOGLE_CREDENTIALS가 없음")
    creds_info = json.loads(creds_raw)
    dry = os.environ.get("DRY_RUN") == "1"
    result_id = os.environ.get("RESULT_SHEET_ID", "").strip()
    if not dry and not result_id:
        sys.exit("RESULT_SHEET_ID가 비어 있음 - keyword_d.yml에 결과 시트 ID를 넣은 뒤 실행하세요")
    min_impr = to_int(os.environ.get("TITLE_MIN_IMPR") or 5) or 5

    # 0
    svc = gsc_service(creds_info)
    site = pick_site(svc, os.environ.get("GSC_SITE_URL") or "https://vietgil.com/",
                     creds_info.get("client_email", "?"))
    print(f"0단계 통과: GSC 속성 권한 확인 ({site})")

    # 1
    today = datetime.now(TZ).date()
    end = today - timedelta(days=DATA_LAG_DAYS)
    s90, s28 = end - timedelta(days=89), end - timedelta(days=27)
    rows90 = fetch_rows(svc, site, s90.isoformat(), end.isoformat())
    rows28 = fetch_rows(svc, site, s28.isoformat(), end.isoformat())
    period = f"{s90.isoformat()}~{end.isoformat()}"
    print(f"GSC 행 수: 90일 {len(rows90)} / 28일 {len(rows28)}")

    # 2
    import gspread
    gc = gspread.service_account_from_dict(creds_info)
    wh_values = gc.open_by_key(os.environ["WAREHOUSE_SHEET_ID"]).sheet1.get_all_values()
    warehouse = parse_warehouse(wh_values)
    print(f"창고 키워드(조사완료): {len(warehouse)}개")

    # 3
    results, matched_q = match(warehouse, rows90, rows28)
    news = new_queries(rows90, matched_q, warehouse)
    titles = title_candidates(rows90, min_impr)

    # 4
    for t in titles:
        t["title"] = page_title(t["page"])
        t["has"] = "예" if t["top"] and norm(t["top"][0]) in norm(t["title"]) else "아니오"

    run_day = today.isoformat()
    print(f"노출 잡힌 창고 키워드 {sum(1 for r in results if r['impr'])}개 / "
          f"새 검색어 {len(news)}개 / 제목 점검 {len(titles)}개 "
          f"(그중 1위 검색어가 title에 없음 {sum(1 for t in titles if t['has'] == '아니오')}개)")
    summary(build_summary(results, len(news), len(titles), period, dry))

    if dry:
        print("DRY_RUN: 시트에 쓰지 않음")
        return

    # 5
    sh = gc.open_by_key(result_id)
    data = {
        "키워드대조": [[run_day, period, r["w"]["run"], r["w"]["topic"], r["w"]["kind"], r["w"]["kw"],
                    r["w"]["vol"], r["w"]["diff"], r["how"], r["impr"], r["clicks"], r["pos"],
                    r["impr28"], "\n".join(r["pages"])] for r in results],
        "새검색어": [[run_day, period, n["q"], n["impr"], n["clicks"], n["pos"], n["page"], n["similar"]]
                 for n in news],
        "제목점검": [[run_day, period, t["page"], t["title"], " / ".join(t["top"]), t["has"],
                  t["impr"], t["clicks"], t["pos"]] for t in titles],
    }
    for name, rows in data.items():
        ws = ensure_tab(sh, name)
        if rows:
            ws.append_rows(rows, value_input_option="RAW")
        print(f"{name}: {len(rows)}행 기록")


if __name__ == "__main__":
    main()

import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import gspread
from google.oauth2 import service_account
from googleapiclient.discovery import build

ENV_PATH = Path.home() / ".vietgil.env"

PERIOD_DAYS = 28        # 조회 기간(일)
DATA_LAG_DAYS = 3       # GSC 데이터가 늦게 들어오므로 3일 전까지만 조회
TOP_N = 20              # 노출 많은 순으로 기록할 검색어 수
ROW_LIMIT = 25000       # API 1회 최대 행 수
TIMEZONE = ZoneInfo("Asia/Ho_Chi_Minh")  # 체크시간 표기 기준 (베트남 시간)
GSC_SCOPES = ["https://www.googleapis.com/auth/webmasters.readonly"]


def load_env():
    if not ENV_PATH.exists():
        return
    with open(ENV_PATH) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                os.environ.setdefault(key.strip(), value.strip())


def build_gsc_service(creds_path):
    creds = service_account.Credentials.from_service_account_file(
        creds_path, scopes=GSC_SCOPES
    )
    return build("webmasters", "v3", credentials=creds, cache_discovery=False)


def fetch_top_queries(service, site_url, start_date, end_date):
    """노출이 많은 검색어 TOP_N개 조회. API 오류는 그대로 넘김"""
    rows, start_row = [], 0
    while True:
        resp = service.searchanalytics().query(
            siteUrl=site_url,
            body={
                "startDate": start_date,
                "endDate": end_date,
                "dimensions": ["query"],
                "rowLimit": ROW_LIMIT,
                "startRow": start_row,
            },
        ).execute()
        got = resp.get("rows", [])
        rows.extend(got)
        if len(got) < ROW_LIMIT:
            break
        start_row += ROW_LIMIT

    # API는 클릭 순으로 주므로 노출 순으로 다시 정렬
    rows.sort(key=lambda r: (-r.get("impressions", 0), -r.get("clicks", 0), r["keys"][0]))
    return [
        {
            "keyword": r["keys"][0],
            "clicks": int(r.get("clicks", 0)),
            "impressions": int(r.get("impressions", 0)),
            "ctr": round(r.get("ctr", 0.0) * 100, 2),   # % 변환
            "position": round(r.get("position", 0.0), 1),
        }
        for r in rows[:TOP_N]
    ]


def log_to_sheets(rows):
    """'구글순위' 시트에 기록. 성공하면 True, 못 했으면 False"""
    sheets_id = os.environ.get("SHEETS_ID")
    creds_path = os.environ.get("GOOGLE_CREDENTIALS_PATH")

    if not sheets_id or not creds_path:
        print("  ⚠ SHEETS_ID 또는 GOOGLE_CREDENTIALS_PATH가 설정되지 않아 Sheets 기록을 건너뜁니다.")
        return False

    if not Path(creds_path).exists():
        print(f"  ⚠ 인증 파일을 찾을 수 없습니다: {creds_path}")
        return False

    try:
        gc = gspread.service_account(filename=creds_path)
        sh = gc.open_by_key(sheets_id)

        try:
            ws = sh.worksheet("구글순위")
        except gspread.exceptions.WorksheetNotFound:
            ws = sh.add_worksheet(title="구글순위", rows=1000, cols=6)
            ws.append_row(["체크시간", "키워드", "평균순위", "클릭수", "노출수", "CTR(%)"])

        ws.append_rows(rows)
        print("  📊 Google Sheets 기록 완료")
        return True

    except Exception as e:
        print(f"  ⚠ Sheets 기록 실패: {e}")
        return False


def run():
    load_env()

    creds_path = os.environ.get("GOOGLE_CREDENTIALS_PATH")
    site_url = os.environ.get("GSC_SITE_URL", "https://vietgil.com/")

    if not creds_path or not Path(creds_path).exists():
        print(f"❌ GOOGLE_CREDENTIALS_PATH가 없거나 파일이 존재하지 않습니다: {creds_path}")
        sys.exit(1)

    now_dt = datetime.now(TIMEZONE)
    end_date = now_dt.date() - timedelta(days=DATA_LAG_DAYS)
    start_date = end_date - timedelta(days=PERIOD_DAYS - 1)
    start_str = start_date.isoformat()
    end_str = end_date.isoformat()

    now = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    print(f"\n[{now}] GSC 검색 순위 확인 — {site_url} ({start_str} ~ {end_str})\n")

    try:
        service = build_gsc_service(creds_path)
        queries = fetch_top_queries(service, site_url, start_str, end_str)
    except Exception as e:
        print(f"❌ GSC 조회 실패: {e}")
        sys.exit(1)

    if not queries:
        print("  해당 기간에 노출된 검색어가 없습니다.")
        return

    sheet_rows = []
    for q in queries:
        print(
            f"  [{q['keyword']}] → 평균 {q['position']}위 "
            f"(클릭 {q['clicks']}, 노출 {q['impressions']}, CTR {q['ctr']}%)"
        )
        sheet_rows.append([
            now,
            q["keyword"],
            q["position"],
            q["clicks"],
            q["impressions"],
            q["ctr"],
        ])

    print()
    if not log_to_sheets(sheet_rows):
        sys.exit(1)


if __name__ == "__main__":
    run()

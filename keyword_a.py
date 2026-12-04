#!/usr/bin/env python3
"""A 워크플로 (소재 자동완성 후보 수집) - GitHub Actions 버전.

소재(쉼표/줄바꿈 구분, 최대 10개)마다
  - 구글 한국 자동완성 (SerpApi google_autocomplete, gl=kr, hl=ko)
  - 네이버 자동완성 (ac.search.naver.com)
을 모아 구글 시트 `소재-자동완성-로그`(시트1)에 한 행씩 추가한다.

시트 열: 날짜 | 소재 | 표현 | relevance | 출처 | _naverStatus
출처 값: google_autocomplete / naver_autocomplete / google+naver

환경변수
  TOPICS               소재 목록 (쉼표 또는 줄바꿈 구분)
  SERPAPI_KEY          SerpApi 키 (GitHub Secret)
  GOOGLE_CREDENTIALS   서비스 계정 JSON 전체 (GitHub Secret)
  KEYWORD_LOG_SHEET_ID 기록할 구글 시트 ID
  DRY_RUN              1이면 시트에 쓰지 않고 결과만 출력
"""
import json
import os
import re
import sys
import urllib.parse
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

MAX_TOPICS = 10
SHEET_TAB = "시트1"
SERPAPI_URL = "https://serpapi.com/search.json"
NAVER_URL = "https://ac.search.naver.com/nx/ac"
TIMEOUT = 30


def split_topics(raw: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"[,\n]+", raw or "")]
    seen, topics = set(), []
    for p in parts:
        if p and p not in seen:
            seen.add(p)
            topics.append(p)
    return topics[:MAX_TOPICS]


def google_autocomplete(topic: str, api_key: str) -> list[tuple[str, int | None]]:
    """(표현, relevance) 목록. 실패하면 예외."""
    r = requests.get(
        SERPAPI_URL,
        params={
            "engine": "google_autocomplete",
            "q": topic,
            "gl": "kr",
            "hl": "ko",
            "api_key": api_key,
        },
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    data = r.json()
    if data.get("error"):
        raise RuntimeError(f"SerpApi 오류: {data['error']}")
    out = []
    for s in data.get("suggestions", []) or []:
        value = (s.get("value") or "").strip()
        if value:
            out.append((value, s.get("relevance")))
    return out


def naver_autocomplete(topic: str) -> list[str]:
    r = requests.get(
        NAVER_URL,
        params={
            "q": topic,
            "con": "1",
            "frm": "nx",
            "ans": "2",
            "r_format": "json",
            "r_enc": "UTF-8",
            "st": "100",
        },
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=TIMEOUT,
    )
    r.raise_for_status()
    data = r.json()
    out = []
    for group in data.get("items", []) or []:
        for item in group or []:
            text = item[0] if isinstance(item, list) and item else item
            if isinstance(text, str) and text.strip():
                out.append(text.strip())
    return out


def norm(s: str) -> str:
    return re.sub(r"\s+", "", s).lower()


def build_rows(topic: str, google: list, naver: list[str], today: str, notes: list[str]):
    """시트에 넣을 행 목록. 구글 순서 유지 → 네이버 전용 표현 뒤에 붙임."""
    naver_keys = {norm(n) for n in naver}
    google_keys = {norm(g[0]) for g in google}
    note = " / ".join(notes)
    rows = []
    for value, rel in google:
        source = "google+naver" if norm(value) in naver_keys else "google_autocomplete"
        rows.append([today, topic, value, rel if rel is not None else "", source, note])
    done = set()
    for n in naver:
        k = norm(n)
        if k in google_keys or k in done:
            continue
        done.add(k)
        rows.append([today, topic, n, "", "naver_autocomplete", note])
    if not note:  # 비고가 모두 비면 6번째 열을 생략해 기존 행과 같은 모양 유지
        rows = [r[:5] for r in rows]
    return rows


def main() -> int:
    topics = split_topics(os.environ.get("TOPICS", ""))
    if not topics:
        print("소재가 비어 있습니다.", file=sys.stderr)
        return 1

    api_key = os.environ.get("SERPAPI_KEY", "")
    dry_run = os.environ.get("DRY_RUN", "") in ("1", "true", "True")
    if not api_key:
        print("SERPAPI_KEY 가 설정되지 않았습니다.", file=sys.stderr)
        return 1

    today = datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).strftime("%Y-%m-%d")
    all_rows, failures = [], []

    for topic in topics:
        notes, google, naver = [], [], []
        try:
            google = google_autocomplete(topic, api_key)
        except Exception as e:  # 키 값이 노출되지 않도록 메시지만 요약
            msg = re.sub(r"api_key=[^&\s]+", "api_key=***", str(e))
            failures.append(f"{topic}: 구글 실패 - {msg}")
            notes.append("구글 자동완성 실패")
        try:
            naver = naver_autocomplete(topic)
        except Exception as e:
            failures.append(f"{topic}: 네이버 실패 - {e}")
            notes.append("네이버 자동완성 실패 - 네이버 표현은 시트에 직접 추가")
        if not google and not naver:
            notes.append("표현 0개")
        rows = build_rows(topic, google, naver, today, notes)
        print(f"[{topic}] 구글 {len(google)}개 / 네이버 {len(naver)}개 → {len(rows)}행")
        for r in rows:
            print("   ", r[2], "|", r[3], "|", r[4])
        all_rows.extend(rows)

    if not all_rows:
        print("기록할 행이 없습니다.", file=sys.stderr)
        return 1

    if dry_run:
        print(f"\n[DRY RUN] 시트에는 기록하지 않았습니다 (총 {len(all_rows)}행).")
    else:
        import gspread

        creds = json.loads(os.environ["GOOGLE_CREDENTIALS"])
        sheet_id = os.environ["KEYWORD_LOG_SHEET_ID"]
        gc = gspread.service_account_from_dict(creds)
        ws = gc.open_by_key(sheet_id).worksheet(SHEET_TAB)
        # 열 수를 맞춰 비고 열(6번째)이 있는 행과 없는 행을 같이 넣는다
        width = max(len(r) for r in all_rows)
        padded = [r + [""] * (width - len(r)) for r in all_rows]
        ws.append_rows(padded, value_input_option="RAW")
        print(f"\n구글 시트 `{SHEET_TAB}` 에 {len(padded)}행을 추가했습니다.")

    if failures:
        print("\n주의: 일부 호출이 실패했습니다.", file=sys.stderr)
        for f in failures:
            print(" -", f, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

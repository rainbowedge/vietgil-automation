#!/usr/bin/env python3
"""C 워크플로 (구글 경쟁 검색결과 수집) - GitHub Actions 버전.

검색어(보통 메인 키워드)로 구글 한국 조건(SerpApi engine=google, gl=kr, hl=ko,
location=South Korea) 상위 10개 결과를 모아 구글 시트 `소재-검색결과-로그`(시트1)에
한 행씩 추가한다. 검색 방식과 출처 분류는 B 워크플로(keyword_b.py)와 같은 함수를 쓴다.

시트 열: 날짜 | 소재 | 순위 | 제목 | 출처 | 링크 | 스니펫

환경변수
  TOPIC                검색어 (여러 개는 쉼표 또는 줄바꿈으로 구분, 최대 5개)
  SERPAPI_KEY          SerpApi 키 (GitHub Secret)
  GOOGLE_CREDENTIALS   서비스 계정 JSON 전체 (GitHub Secret)
  S5_LOG_SHEET_ID      소재-검색결과-로그 시트 ID
  DRY_RUN              1이면 시트에 쓰지 않고 결과만 출력
"""
import json
import os
import re
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from keyword_b import classify, composition, serp_search

MAX_TOPICS = 5
SHEET_TAB = "시트1"
TZ = ZoneInfo("Asia/Ho_Chi_Minh")


def split_topics(raw):
    seen, topics = set(), []
    for p in re.split(r"[,\n]+", raw or ""):
        p = p.strip()
        if p and p not in seen:
            seen.add(p)
            topics.append(p)
    return topics


def main():
    topics = split_topics(os.environ.get("TOPIC", ""))
    if not topics:
        sys.exit("TOPIC이 비어 있음")
    if len(topics) > MAX_TOPICS:
        print(f"경고: 검색어는 최대 {MAX_TOPICS}개 - 앞의 {MAX_TOPICS}개만 처리: {topics[MAX_TOPICS:]} 제외")
        topics = topics[:MAX_TOPICS]
    dry = os.environ.get("DRY_RUN") == "1"
    api_key = os.environ.get("SERPAPI_KEY", "")
    if not api_key:
        sys.exit("SERPAPI_KEY가 없음")

    today = datetime.now(TZ).strftime("%Y-%m-%d")
    rows, failed = [], []
    for topic in topics:
        try:
            results = serp_search(topic, api_key)
        except Exception as e:  # 한 검색어가 실패해도 나머지는 계속
            print(f"[{topic}] 검색 실패: {e}")
            failed.append(topic)
            continue
        if not results:
            print(f"[{topic}] 검색 결과가 비어 있음")
            failed.append(topic)
            continue
        tokens = [t for t in topic.split() if t]
        blob = " ".join((r.get("title", "") + " " + r.get("snippet", "")) for r in results)
        warn = "" if any(t in blob for t in tokens) else "  [경고: 결과가 검색어와 무관해 보임 - 확인 필요]"
        print(f"---- {topic} ----  상위결과구성: {composition(results)}{warn}")
        for i, r in enumerate(results, 1):
            link = r.get("link", "")
            print(f"  {i:>2}. [{classify(link)}] {r.get('title', '')[:40]} | {r.get('displayed_link', '')}")
            rows.append([today, topic, i, r.get("title", ""),
                         r.get("displayed_link", ""), link, r.get("snippet", "")])

    if not rows:
        sys.exit("기록할 결과가 없음")
    if dry:
        print(f"DRY_RUN: 시트에 쓰지 않음 ({len(rows)}행)")
    else:
        creds_raw = os.environ.get("GOOGLE_CREDENTIALS", "")
        if not creds_raw:
            sys.exit("GOOGLE_CREDENTIALS가 없음")
        import gspread
        gc = gspread.service_account_from_dict(json.loads(creds_raw))
        ws = gc.open_by_key(os.environ["S5_LOG_SHEET_ID"]).worksheet(SHEET_TAB)
        ws.append_rows(rows, value_input_option="RAW")
        print(f"소재-검색결과-로그 {len(rows)}행 기록")
    if failed:
        sys.exit(f"일부 검색어 실패: {failed}")


if __name__ == "__main__":
    main()

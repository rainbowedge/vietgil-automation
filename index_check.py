"""공개된 모든 글의 구글 색인 상태를 Search Console URL 검사 API로 확인 (읽기 전용)."""
import json
import os
import sys
import time

import requests

from gsc_feedback import gsc_service, pick_site

SITE = "https://vietgil.com/"
POSTS_API = SITE + "wp-json/wp/v2/posts"


def get_page(page):
    """글 목록 한 페이지 조회. 접속 실패는 최대 3번 시도"""
    for attempt in range(1, 4):
        try:
            res = requests.get(
                POSTS_API, params={"per_page": 100, "page": page, "_fields": "link"}, timeout=30
            )
            res.raise_for_status()
            return res
        except requests.exceptions.RequestException:
            if attempt == 3:
                raise
            time.sleep(30)


def post_urls():
    first = get_page(1)
    urls = [p["link"] for p in first.json()]
    for page in range(2, int(first.headers.get("X-WP-TotalPages", 1)) + 1):
        urls += [p["link"] for p in get_page(page).json()]
    return urls


def inspect(svc, site, url):
    resp = svc.urlInspection().index().inspect(
        body={"inspectionUrl": url, "siteUrl": site, "languageCode": "ko"}
    ).execute()
    return resp["inspectionResult"]["indexStatusResult"]


def main():
    creds_info = json.loads(os.environ["GOOGLE_CREDENTIALS"])
    svc = gsc_service(creds_info)
    site = pick_site(svc, SITE, creds_info.get("client_email", "?"))
    urls = post_urls()
    print(f"검사 대상: {len(urls)}편")

    indexed, not_indexed, errors = [], [], []
    for url in urls:
        try:
            r = inspect(svc, site, url)
        except Exception as e:
            errors.append(url)
            print(f"  ⚠ 검사 실패 {url}: {e}")
            if len(errors) >= 3 and not (indexed or not_indexed):
                sys.exit("❌ 처음 3건이 모두 실패해 중단합니다")
            continue
        row = (url, r.get("coverageState", "-"), r.get("lastCrawlTime", "-")[:10])
        (indexed if r.get("verdict") == "PASS" else not_indexed).append(row)

    print(f"\n결과: 색인됨 {len(indexed)} / 색인 안 됨 {len(not_indexed)} / 검사 실패 {len(errors)}")
    for title, rows in (("색인 안 됨", not_indexed), ("색인됨", indexed)):
        print(f"\n[{title}]")
        for url, state, crawled in rows:
            print(f"  {url} | {state} | 마지막 크롤링 {crawled}")

    if errors:
        sys.exit(1)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
드라이브 "Vietgil 원고 대기" 폴더의 원고(.md)를 워드프레스 초안으로 올린다.
GitHub Actions(upload_post.yml)에서 실행한다. 올린 원고는 "Vietgil 원고 처리완료"로 옮긴다.

규칙
- 항상 초안(draft)으로만 올린다. 자동 발행하지 않는다.
- 같은 슬러그의 글이 이미 발행돼 있으면 건드리지 않는다(원고는 .skipped_published_날짜 이름으로 처리완료로 이동).
- 업로드가 끝나지 않았거나 이미지가 빠지면 원고를 대기함에 남기고 실패로 끝낸다
  (다음 실행에서 이어서 처리 — 이미 만든 이미지는 다시 만들지 않는다).
- 공개 저장소라서 실행 로그가 공개된다. 제목·본문·편집 주소는 로그에 쓰지 않는다.

환경변수: GOOGLE_CREDENTIALS, PENDING_FOLDER_ID, DONE_FOLDER_ID,
          WP_URL, WP_USER, WP_APP_PASSWORD, GEMINI_API_KEY,
          DRY_RUN(1이면 형식만 확인), ONLY_FILE(파일명에 이 글자가 든 원고만)
"""
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
UPLOAD_SCRIPT = os.getenv("UPLOAD_SCRIPT", str(HERE / "upload_to_wp.py"))
FOLDER = "application/vnd.google-apps.folder"


def drive_service(creds_info):
    from google.oauth2.service_account import Credentials
    from googleapiclient.discovery import build
    creds = Credentials.from_service_account_info(
        creds_info, scopes=["https://www.googleapis.com/auth/drive"])
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def list_pending(svc, folder_id, only_file=""):
    q = f"'{folder_id}' in parents and trashed = false and mimeType != '{FOLDER}'"
    files = svc.files().list(q=q, fields="files(id,name,size)", supportsAllDrives=True,
                             includeItemsFromAllDrives=True, orderBy="name",
                             pageSize=100).execute().get("files", [])
    out = [f for f in files if f["name"].lower().endswith(".md")]
    if only_file:
        out = [f for f in out if only_file in f["name"]]
    return sorted(out, key=lambda f: f["name"])


def download(svc, file_id, dest):
    data = svc.files().get_media(fileId=file_id, supportsAllDrives=True).execute()
    Path(dest).write_bytes(data)


def move_to_done(svc, f, pending_id, done_id, new_name=None):
    body = {"name": new_name} if new_name else None
    svc.files().update(fileId=f["id"], body=body, addParents=done_id, removeParents=pending_id,
                       fields="id", supportsAllDrives=True).execute()


def check_format(path):
    """형식 확인. 문제 목록을 돌려준다(비어 있으면 정상)."""
    import frontmatter
    problems = []
    try:
        post = frontmatter.load(str(path))
    except Exception as e:  # noqa: BLE001
        return [f"머리말을 읽지 못함: {type(e).__name__}"], {}
    meta = post.metadata
    for key in ("title", "slug", "focus_keyword", "meta_description", "categories", "tags"):
        if not meta.get(key):
            problems.append(f"머리말에 {key} 없음")
    info = {"prompts": 0}
    try:
        sys.path.insert(0, str(HERE))
        os.environ.setdefault("WP_URL", "https://example.invalid")
        import upload_to_wp as u
        info["prompts"] = len(u.parse_image_prompts(post.content))
        if info["prompts"] == 0:
            problems.append("이미지 프롬프트를 찾지 못함")
        if not u.find_featured_filename(post.content) and not meta.get("featured_image_filename"):
            problems.append("대표 이미지를 찾지 못함")
    except Exception as e:  # noqa: BLE001
        problems.append(f"이미지 안내 해석 실패: {type(e).__name__}")
    return problems, info


def classify(returncode, out):
    """upload_to_wp.py 실행 결과를 분류한다."""
    if returncode == 0 and "SKIPPED_PUBLISHED" in out:
        return "skipped_published"
    if returncode == 0 and ("신규 생성 완료" in out or "기존 글 업데이트 완료" in out):
        missing = bool(re.search(r"미디어 라이브러리에 없는 이미지|대표 이미지 없음|GEMINI_API_KEY가 없어", out))
        failed_img = bool(re.search(r"생성/업로드 실패|업로드 실패", out))
        return "images_incomplete" if (missing or failed_img) else "ok"
    return "failed"


def safe_lines(out, limit=8):
    """공개 로그에 남겨도 되는 줄만 고른다(오류·경고 요약)."""
    keep = [ln.strip() for ln in out.splitlines() if ("❌" in ln or "⚠️" in ln)]
    return [ln[:160] for ln in keep[:limit]]


def run_upload(path):
    env = dict(os.environ, VIETGIL_SKIP_IF_PUBLISHED="1", PYTHONIOENCODING="utf-8")
    p = subprocess.run([sys.executable, UPLOAD_SCRIPT, str(path)], capture_output=True,
                       text=True, env=env, cwd=str(HERE), timeout=900)
    return p.returncode, (p.stdout or "") + "\n" + (p.stderr or "")


def main():
    pending_id = os.environ["PENDING_FOLDER_ID"]
    done_id = os.environ["DONE_FOLDER_ID"]
    dry = os.getenv("DRY_RUN") == "1"
    only = os.getenv("ONLY_FILE", "").strip()
    svc = drive_service(json.loads(os.environ["GOOGLE_CREDENTIALS"]))

    files = list_pending(svc, pending_id, only)
    print(f"대기 원고 {len(files)}건" + (" (형식 확인만 합니다)" if dry else ""))
    if not files:
        return 0

    stamp = datetime.now(timezone(timedelta(hours=7))).strftime("%Y%m%d")
    work = Path(tempfile.mkdtemp(prefix="posts_"))
    bad = 0
    for i, f in enumerate(files, 1):
        path = work / f["name"]
        download(svc, f["id"], path)
        problems, info = check_format(path)
        if problems:
            bad += 1
            print(f"[{i}/{len(files)}] ❌ 형식 문제: " + "; ".join(problems))
            continue
        if dry:
            print(f"[{i}/{len(files)}] 형식 확인 OK (이미지 프롬프트 {info['prompts']}개)")
            continue

        code, out = run_upload(path)
        kind = classify(code, out)
        if kind == "skipped_published":
            move_to_done(svc, f, pending_id, done_id, new_name=f["name"] + f".skipped_published_{stamp}")
            print(f"[{i}/{len(files)}] ⚠️ 이미 발행된 글이라 건너뜀 (원고는 처리완료로 이동)")
        elif kind == "ok":
            m = re.search(r"post=(\d+)", out)
            img = re.search(r"이미지 연결: (\d+)개", out)
            meta_ok = "랭크매스 포커스 키워드·메타 디스크립션 저장 확인됨" in out
            move_to_done(svc, f, pending_id, done_id)
            print(f"[{i}/{len(files)}] ✅ 초안 업로드 완료 (글 ID {m.group(1) if m else '?'}, "
                  f"본문 이미지 {img.group(1) if img else '?'}개, 랭크매스 메타 {'확인' if meta_ok else '미확인'})")
        elif kind == "images_incomplete":
            bad += 1
            print(f"[{i}/{len(files)}] ❌ 초안은 올렸지만 이미지가 빠짐 — 원고를 대기함에 남김(다음 실행에서 이어서 처리)")
            for ln in safe_lines(out):
                print("    " + ln)
        else:
            bad += 1
            print(f"[{i}/{len(files)}] ❌ 업로드 실패(종료코드 {code}) — 원고를 대기함에 남김")
            for ln in safe_lines(out):
                print("    " + ln)
    print(f"끝: 문제 {bad}건")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

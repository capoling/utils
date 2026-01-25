#!/usr/bin/env python3
import os
import re
import sys
import time
import json
import argparse
from pathlib import Path
from typing import Dict, List, Optional, Tuple
import requests

BASE_API = "https://canvas.mit.edu/api/v1"

# ============================================================
# Utilities
# ============================================================

def sanitize_component(name: str) -> str:
    name = (name or "").strip()
    if not name:
        name = "_"
    name = name.replace("/", "／").replace("\\", "＼")
    name = re.sub(r"[\x00-\x1f\x7f]", "", name)
    if name in {".", ".."}:
        name = "_" + name
    return name

def sanitize_folder_name(name: str) -> str:
    name = (name or "").strip()
    if not name:
        return "Untitled Course"
    name = name.replace("/", "／").replace("\\", "＼")
    name = re.sub(r"[\x00-\x1f\x7f]", "", name)
    name = re.sub(r"\s+", " ", name).strip()
    name = name.rstrip(". ").strip()
    if name in {".", ".."}:
        name = "_" + name
    return name

def ensure_dir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)

def load_state(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            pass
    return {}

def save_state(path: Path, state: dict) -> None:
    path.write_text(json.dumps(state, indent=2, sort_keys=True))

def session_with_token(token: str) -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "Authorization": f"Bearer {token}",
        "User-Agent": "canvas-downloader/1.4"
    })
    return s

# ============================================================
# HTTP helpers
# ============================================================

def request_json(
    session: requests.Session,
    url: str,
    params: Optional[dict] = None,
    retries: int = 6
) -> requests.Response:
    backoff = 1.0
    last_exc: Optional[Exception] = None

    for _ in range(retries):
        try:
            r = session.get(url, params=params, timeout=60, allow_redirects=True)

            if r.status_code in (429, 500, 502, 503, 504):
                retry_after = r.headers.get("Retry-After")
                time.sleep(float(retry_after) if retry_after else backoff)
                backoff = min(backoff * 2, 60)
                continue

            r.raise_for_status()
            return r

        except Exception as e:
            last_exc = e
            time.sleep(min(backoff, 60))
            backoff = min(backoff * 2, 60)

    raise RuntimeError(f"Request failed after retries: {url}") from last_exc

def paginated_get(
    session: requests.Session,
    url: str,
    params: Optional[dict] = None
) -> List[dict]:
    results: List[dict] = []
    next_url = url
    next_params = params.copy() if params else None

    while next_url:
        r = request_json(session, next_url, next_params)
        data = r.json()
        if isinstance(data, dict):
            data = [data]
        results.extend(data)
        next_url = r.links.get("next", {}).get("url")
        next_params = None

    return results

def download_file(
    session: requests.Session,
    download_url: str,
    dest: Path
) -> None:
    tmp = dest.with_suffix(dest.suffix + ".part")
    ensure_dir(dest.parent)

    r = session.get(download_url, stream=True, timeout=120, allow_redirects=True)
    if r.status_code == 429:
        retry_after = r.headers.get("Retry-After")
        time.sleep(float(retry_after) if retry_after else 3)
        r = session.get(download_url, stream=True, timeout=120, allow_redirects=True)

    r.raise_for_status()

    with tmp.open("wb") as f:
        for chunk in r.iter_content(chunk_size=256 * 1024):
            if chunk:
                f.write(chunk)

    tmp.replace(dest)

# ============================================================
# Course naming (DEFAULT)
# ============================================================

def get_course_metadata(session: requests.Session, course_id: str) -> Tuple[Optional[str], Optional[str]]:
    r = session.get(f"{BASE_API}/courses/{course_id}", timeout=30)
    if r.status_code in (403, 404):
        return None, None
    r.raise_for_status()
    data = r.json()
    return data.get("name"), data.get("course_code")

def pick_course_folder_name(course_id: str, course_name: Optional[str], course_code: Optional[str]) -> str:
    parts = []
    if course_code:
        parts.append(course_code)
    if course_name:
        parts.append(course_name)

    base = " - ".join(parts) if parts else f"Course {course_id}"
    return sanitize_folder_name(base)

def unique_path(parent: Path, desired: str, course_id: str) -> Path:
    p = parent / desired
    if not p.exists():
        return p

    p2 = parent / f"{desired} ({course_id})"
    if not p2.exists():
        return p2

    i = 2
    while True:
        px = parent / f"{desired} ({course_id}) {i}"
        if not px.exists():
            return px
        i += 1

# ============================================================
# Files area
# ============================================================

def get_course_root_folder(session: requests.Session, course_id: str) -> dict:
    return request_json(session, f"{BASE_API}/courses/{course_id}/folders/root").json()

def list_subfolders(session: requests.Session, folder_id: int) -> List[dict]:
    return paginated_get(session, f"{BASE_API}/folders/{folder_id}/folders", {"per_page": 100})

def list_files_in_folder(session: requests.Session, folder_id: int) -> List[dict]:
    return paginated_get(session, f"{BASE_API}/folders/{folder_id}/files", {"per_page": 100})

def resolve_download_url(session: requests.Session, file_obj: dict) -> Optional[str]:
    if file_obj.get("url"):
        return file_obj["url"]
    file_id = file_obj.get("id")
    if not file_id:
        return None
    meta = request_json(session, f"{BASE_API}/files/{file_id}").json()
    return meta.get("url") or meta.get("download_url")

def download_files_area(session, course_id, course_dir, state, delay):
    files_root = course_dir / "Files"
    ensure_dir(files_root)

    done = set(state.get("files_downloaded", []))
    root = get_course_root_folder(session, course_id)
    root_id = root["id"]

    folder_paths: Dict[int, Path] = {root_id: files_root}
    queue: List[int] = [root_id]

    while queue:
        fid = queue.pop(0)
        local_dir = folder_paths[fid]
        ensure_dir(local_dir)

        for f in list_files_in_folder(session, fid):
            file_id = f.get("id")
            fid_str = str(file_id) if file_id else ""
            if fid_str and fid_str in done:
                continue

            name = sanitize_component(f.get("display_name") or f.get("filename") or fid_str)
            dest = local_dir / name
            if dest.exists() and fid_str:
                dest = local_dir / f"{fid_str}-{name}"

            url = resolve_download_url(session, f)
            if not url:
                continue

            download_file(session, url, dest)
            if fid_str:
                done.add(fid_str)
                state["files_downloaded"] = sorted(done)
                save_state(course_dir / ".state.json", state)

            time.sleep(delay)

        for sf in list_subfolders(session, fid):
            sf_id = sf["id"]
            if sf_id not in folder_paths:
                folder_paths[sf_id] = local_dir / sanitize_component(sf.get("name"))
                queue.append(sf_id)

# ============================================================
# Modules (DEFAULT ENABLED)
# ============================================================

def list_modules(session, course_id):
    return paginated_get(session, f"{BASE_API}/courses/{course_id}/modules", {"per_page": 100})

def list_module_items(session, course_id, module_id):
    return paginated_get(
        session,
        f"{BASE_API}/courses/{course_id}/modules/{module_id}/items",
        {"per_page": 100, "include[]": "content_details"}
    )

def download_modules(session, course_id, course_dir, state, delay):
    modules_root = course_dir / "Modules"
    ensure_dir(modules_root)

    done = set(state.get("modules_downloaded", []))

    for m in list_modules(session, course_id):
        module_dir = modules_root / sanitize_component(m.get("name"))
        ensure_dir(module_dir)

        for item in list_module_items(session, course_id, m["id"]):
            if item.get("type") != "File":
                continue

            file_id = item.get("content_id")
            if not file_id:
                continue
            fid_str = str(file_id)
            if fid_str in done:
                continue

            details = item.get("content_details") or {}
            name = sanitize_component(details.get("display_name") or item.get("title") or fid_str)
            dest = module_dir / name
            if dest.exists():
                dest = module_dir / f"{fid_str}-{name}"

            meta = request_json(session, f"{BASE_API}/files/{fid_str}").json()
            url = meta.get("url") or meta.get("download_url")
            if not url:
                continue

            download_file(session, url, dest)
            done.add(fid_str)
            state["modules_downloaded"] = sorted(done)
            save_state(course_dir / ".state.json", state)

            time.sleep(delay)

# ============================================================
# Main
# ============================================================

def main():
    parser = argparse.ArgumentParser(description="Download Canvas Files and Modules with named course folders.")
    parser.add_argument("--courses", nargs="+", required=True)
    parser.add_argument("--out", default=str(Path.home() / "Downloads" / "mit-stuff"))
    parser.add_argument("--delay", type=float, default=0.2)
    parser.add_argument("--skip-files-area", action="store_true")
    parser.add_argument("--skip-modules", action="store_true")
    parser.add_argument("--prefix-id", action="store_true", help="Prefix folder with '<id> - '")
    args = parser.parse_args()

    token = os.environ.get("CANVAS_TOKEN")
    if not token:
        print("Set CANVAS_TOKEN first", file=sys.stderr)
        sys.exit(1)

    base_out = Path(args.out).expanduser()
    ensure_dir(base_out)
    session = session_with_token(token)

    for course_id in args.courses:
        name, code = get_course_metadata(session, course_id)
        folder_name = pick_course_folder_name(course_id, name, code)
        if args.prefix_id:
            folder_name = sanitize_folder_name(f"{course_id} - {folder_name}")

        course_dir = unique_path(base_out, folder_name, course_id)
        ensure_dir(course_dir)

        print(f"==> Course {course_id}")
        print(f"    - Output folder: {course_dir}")

        state = load_state(course_dir / ".state.json")

        if not args.skip_files_area:
            try:
                print("    - Downloading Files area")
                download_files_area(session, course_id, course_dir, state, args.delay)
            except requests.exceptions.HTTPError as e:
                if e.response and e.response.status_code == 403:
                    print("    ! Files area forbidden (403), skipping")
                else:
                    raise

        if not args.skip_modules:
            try:
                print("    - Downloading Modules")
                download_modules(session, course_id, course_dir, state, args.delay)
            except requests.exceptions.HTTPError as e:
                if e.response and e.response.status_code == 403:
                    print("    ! Modules forbidden (403), skipping")
                else:
                    raise

    print("Done.")

if __name__ == "__main__":
    main()

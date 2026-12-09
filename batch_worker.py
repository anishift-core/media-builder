#!/usr/bin/env python3
"""
AniShift - VIP Monarch Batch Series + Subtitles ZIP Builder (cloud_worker/batch_worker.py)
Builds a single ZIP containing requested episode MP4s (reusing dl-cache when available,
or building via dl_worker.py) + Sinhala subtitles from Firestore, then uploads to GitHub Release.
"""

import os
import re
import sys
import json
import shutil
import zipfile
import argparse
import tempfile
import subprocess
from urllib.parse import quote
import requests

FIREBASE_PROJECT_ID = "anishift-core"


def sanitize_title(title, anime_id):
    clean_t = str(title or "").replace("’", "").replace("‘", "").replace("'", "").replace('"', "")
    safe = re.sub(r"[^a-zA-Z0-9\s_-]", "", clean_t).strip()
    safe = re.sub(r"\s+", "_", safe)
    safe = re.sub(r"_+", "_", safe).strip("_")
    return safe or f"anime_{anime_id}"


def fetch_episode_docs(anime_id):
    """Fetch episode documents from Firestore REST API (anime_series/{anime_id}/episodes)."""
    url = f"https://firestore.googleapis.com/v1/projects/{FIREBASE_PROJECT_ID}/databases/(default)/documents/anime_series/{anime_id}/episodes?pageSize=200"
    eps_map = {}
    try:
        r = requests.get(url, timeout=15)
        if r.status_code == 200:
            for doc in r.json().get("documents", []):
                doc_id = doc.get("name", "").rsplit("/", 1)[-1]
                m = re.search(r"(\d+)", doc_id)
                fields = doc.get("fields", {})
                ep_num = int(fields.get("episodeNumber", {}).get("integerValue", 0) or (m.group(1) if m else 0))
                if ep_num > 0:
                    eps_map[ep_num] = fields
    except Exception as e:
        print(f"[WARN] Could not fetch Firestore episodes: {e}")
    return eps_map


def extract_sinhala_sub_url(fields):
    if not fields:
        return None
    for key in ("sinhala_sub_url", "sinhalaSubUrl", "sub_url", "vtt_url", "subtitle_url"):
        val = fields.get(key, {}).get("stringValue")
        if val and val.startswith("http"):
            return val
    subs_arr = fields.get("subtitles", {}).get("arrayValue", {}).get("values", [])
    for item in subs_arr:
        mf = item.get("mapValue", {}).get("fields", {})
        lang = (mf.get("lang", {}).get("stringValue") or mf.get("label", {}).get("stringValue") or "").lower()
        u = mf.get("url", {}).get("stringValue") or mf.get("file", {}).get("stringValue")
        if u and ("si" in lang or "sinhala" in lang or "සිංහල" in lang):
            return u
    return None


def parse_episode_range(eps_str, available_eps):
    eps_str = str(eps_str or "all").strip().lower()
    m = re.match(r"^(\d+)-(\d+)$", eps_str)
    if m:
        start_ep = max(1, int(m.group(1)))
        end_ep = max(start_ep, int(m.group(2)))
        return list(range(start_ep, min(end_ep, start_ep + 23) + 1))

    if available_eps:
        sorted_eps = sorted(available_eps.keys())
        return sorted_eps[:24]
    return list(range(1, 13))


def upload_to_github_release(repo, tag, token, filepath, asset_name):
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "AniShift-Batch-Builder",
    }
    rel_url = f"https://api.github.com/repos/{repo}/releases/tags/{tag}"
    r = requests.get(rel_url, headers=headers, timeout=15)
    if r.status_code == 404:
        r = requests.post(
            f"https://api.github.com/repos/{repo}/releases",
            headers=headers,
            json={"tag_name": tag, "name": "AniShift Download Cache", "draft": False, "prerelease": False},
            timeout=15,
        )
    r.raise_for_status()
    rel = r.json()
    release_id = rel["id"]

    # Delete existing asset with same name if present
    for asset in rel.get("assets", []):
        if asset.get("name") == asset_name:
            requests.delete(
                f"https://api.github.com/repos/{repo}/releases/assets/{asset['id']}",
                headers=headers,
                timeout=15,
            )

    upload_url = f"https://uploads.github.com/repos/{repo}/releases/{release_id}/assets?name={quote(asset_name)}"
    with open(filepath, "rb") as f:
        up_headers = {**headers, "Content-Type": "application/zip"}
        ur = requests.post(upload_url, headers=up_headers, data=f, timeout=600)
        ur.raise_for_status()
    print(f"[OK] Uploaded {asset_name} to release {tag}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--anime-id", required=True)
    parser.add_argument("--eps", default="all")
    parser.add_argument("--quality", default="720p")
    parser.add_argument("--title", default="Anime")
    parser.add_argument("--subs", default="1")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--tag", default="dl-cache")
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("[ERROR] GITHUB_TOKEN missing")
        sys.exit(1)

    safe_title = sanitize_title(args.title, args.anime_id)
    include_subs = str(args.subs) == "1"
    eps_docs = fetch_episode_docs(args.anime_id)
    ep_list = parse_episode_range(args.eps, eps_docs)

    asset_name = f"{safe_title}_Ep_{args.eps}_{args.quality}{'_Sub' if include_subs else ''}_Batch.zip"
    print(f"[BATCH] Building {asset_name} for episodes: {ep_list}")

    work_dir = tempfile.mkdtemp(prefix="anishift_batch_")
    zip_path = os.path.join(work_dir, asset_name)

    try:
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
            for ep in ep_list:
                ep_asset = f"{safe_title}_Ep_{ep}_{args.quality}.mp4"
                ep_release_url = f"https://github.com/{args.repo}/releases/download/{args.tag}/{quote(ep_asset)}"
                local_mp4 = os.path.join(work_dir, ep_asset)

                # 1. Check if single episode MP4 is already cached in dl-cache
                cached = False
                try:
                    hr = requests.head(ep_release_url, allow_redirects=True, timeout=15)
                    if hr.status_code == 200:
                        print(f"[CACHE HIT] Downloading cached {ep_asset}...")
                        with requests.get(ep_release_url, stream=True, timeout=180) as dr:
                            dr.raise_for_status()
                            with open(local_mp4, "wb") as out:
                                for chunk in dr.iter_content(chunk_size=1024 * 1024):
                                    if chunk:
                                        out.write(chunk)
                        cached = True
                except Exception:
                    pass

                # 2. If not cached, invoke dl_worker.py to build & upload it, then download it
                if not cached:
                    print(f"[BUILD] Building {ep_asset} via dl_worker.py...")
                    cmd = [
                        sys.executable,
                        "dl_worker.py",
                        "--anime-id", str(args.anime_id),
                        "--ep", str(ep),
                        "--quality", str(args.quality),
                        "--title", str(args.title),
                        "--movie", "0",
                        "--repo", str(args.repo),
                        "--tag", str(args.tag),
                    ]
                    res = subprocess.run(cmd, check=False)
                    if res.returncode == 0:
                        with requests.get(ep_release_url, stream=True, timeout=180) as dr:
                            if dr.status_code == 200:
                                with open(local_mp4, "wb") as out:
                                    for chunk in dr.iter_content(chunk_size=1024 * 1024):
                                        if chunk:
                                            out.write(chunk)

                if os.path.exists(local_mp4) and os.path.getsize(local_mp4) > 10000:
                    zf.write(local_mp4, arcname=f"Episodes/{ep_asset}")
                    os.remove(local_mp4)
                else:
                    print(f"[WARN] Skipping Episode {ep} (MP4 not produced)")

                # 3. Include Sinhala subtitle if requested
                if include_subs:
                    sub_url = extract_sinhala_sub_url(eps_docs.get(ep))
                    if sub_url:
                        try:
                            sr = requests.get(sub_url, timeout=15)
                            if sr.status_code == 200 and sr.content:
                                ext = ".srt" if ".srt" in sub_url.lower() else ".vtt"
                                zf.writestr(f"Subtitles/{safe_title}_Ep_{ep:02d}_Sinhala{ext}", sr.content)
                        except Exception as se:
                            print(f"[WARN] Sub fetch failed for ep {ep}: {se}")

        if os.path.getsize(zip_path) < 1000:
            raise RuntimeError("Batch ZIP ended up empty!")

        upload_to_github_release(args.repo, args.tag, token, zip_path, asset_name)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    main()

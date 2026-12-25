# -------------------------------------------------------------------
# Host the rendered video on GitHub Releases (replaces Cloudinary).
#
# Buffer needs a public URL it can download the video from. Each video
# is attached as an asset to a monthly release in this repo
# (tag "videos-YYYY-MM"), which is free, permanent and needs no extra
# account: it uses the workflow's own GITHUB_TOKEN (needs
# "permissions: contents: write").
#
# Writes the public URL to video_url.txt and, when run in Actions, to
# $GITHUB_OUTPUT as video_url=...
# -------------------------------------------------------------------
import os
import uuid
from datetime import datetime, timezone

import requests

VIDEO_PATH = "final_short.mp4"
API = "https://api.github.com"
TIMEOUT = 300


def _headers(token, **extra):
    h = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    h.update(extra)
    return h


def get_or_create_release(repo, token, tag):
    resp = requests.get(f"{API}/repos/{repo}/releases/tags/{tag}", headers=_headers(token), timeout=60)
    if resp.status_code == 200:
        return resp.json()
    if resp.status_code != 404:
        print(f"❌ Could not look up release {tag} ({resp.status_code}): {resp.text[:500]}")
        resp.raise_for_status()

    body = {
        "tag_name": tag,
        "name": f"Video hosting {tag[len('videos-'):]}",
        "body": "Rendered videos hosted here so Buffer can fetch them. Created automatically by the pipeline.",
        "prerelease": True,
    }
    sha = os.environ.get("GITHUB_SHA")
    if sha:
        body["target_commitish"] = sha
    resp = requests.post(f"{API}/repos/{repo}/releases", headers=_headers(token), json=body, timeout=60)
    if resp.status_code == 422:
        # Another run created it at the same moment; fetch it again.
        resp = requests.get(f"{API}/repos/{repo}/releases/tags/{tag}", headers=_headers(token), timeout=60)
    if not resp.ok:
        print(f"❌ Could not create release {tag} ({resp.status_code}): {resp.text[:500]}")
        resp.raise_for_status()
    return resp.json()


def upload_asset(release, token, video_path, asset_name):
    upload_url = release["upload_url"].split("{", 1)[0]
    size = os.path.getsize(video_path)
    print(f"📤 Uploading {size / (1024 * 1024):.1f} MB video to GitHub release '{release['tag_name']}'...")
    with open(video_path, "rb") as f:
        resp = requests.post(
            upload_url,
            params={"name": asset_name},
            headers=_headers(token, **{"Content-Type": "video/mp4", "Content-Length": str(size)}),
            data=f,
            timeout=TIMEOUT,
        )
    if not resp.ok:
        print(f"❌ GitHub release upload failed ({resp.status_code}): {resp.text[:1000]}")
        resp.raise_for_status()
    return resp.json()


def main():
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        raise ValueError("❌ Missing GITHUB_TOKEN or GITHUB_REPOSITORY (pass GITHUB_TOKEN: ${{ github.token }} in the workflow).")
    if not os.path.exists(VIDEO_PATH):
        raise FileNotFoundError(f"❌ '{VIDEO_PATH}' missing! Run render_video.py first.")

    now = datetime.now(timezone.utc)
    tag = f"videos-{now:%Y-%m}"
    asset_name = f"short-{now:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}.mp4"

    release = get_or_create_release(repo, token, tag)
    asset = upload_asset(release, token, VIDEO_PATH, asset_name)

    public_url = asset.get("browser_download_url")
    if not public_url:
        raise RuntimeError(f"❌ Unexpected GitHub response: {asset}")

    print(f"✅ Uploaded! Public URL: {public_url}")

    with open("video_url.txt", "w", encoding="utf-8") as f:
        f.write(public_url)

    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as f:
            f.write(f"video_url={public_url}\n")


if __name__ == "__main__":
    main()

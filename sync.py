#!/usr/bin/env python3
"""Mirror every GitHub repository of an account (code + release assets) to Hugging Face.

- Finds all repositories of the GitHub account automatically (new ones are picked up too).
- Syncs only what changed: the last synced commit and the release list are stored in
  `.github-sync.json` inside each Hugging Face repo and compared on every run.
- Release assets go to `releases/<tag>/<file>`; deleted files/releases are removed on HF too.

Environment:
  HF_TOKEN      Hugging Face write token (required)
  GITHUB_TOKEN  GitHub token for API calls (recommended, raises the rate limit)
  ONLY_REPO     sync just this repository (optional)
  FORCE         "true" = upload even if nothing changed (optional)
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import traceback
import urllib.error
import urllib.request

from huggingface_hub import HfApi, get_token, hf_hub_download
from huggingface_hub.utils import EntryNotFoundError, RepositoryNotFoundError

ROOT = pathlib.Path(__file__).resolve().parent
CFG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
GH_OWNER, HF_OWNER = CFG["github_owner"], CFG["hf_owner"]
STATE_FILE = ".github-sync.json"
GH_TOKEN = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
FORCE = os.environ.get("FORCE", "").lower() == "true"
ONLY = (os.environ.get("ONLY_REPO") or "").strip()
api = HfApi(token=os.environ.get("HF_TOKEN") or get_token())


# ---------------------------------------------------------------- GitHub API
def _request(url: str) -> urllib.request.Request:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "hf-sync"}
    if GH_TOKEN:
        headers["Authorization"] = f"Bearer {GH_TOKEN}"
    return urllib.request.Request(url, headers=headers)


def gh(path: str):
    """GET from the GitHub API, following pagination for list results."""
    url, items = f"https://api.github.com{path}", []
    while url:
        with urllib.request.urlopen(_request(url), timeout=60) as r:
            data, link = json.load(r), r.headers.get("Link", "")
        if not isinstance(data, list):
            return data
        items += data
        url = next((p[p.find("<") + 1:p.find(">")] for p in link.split(",") if 'rel="next"' in p), None)
    return items


def list_repos() -> list[dict]:
    repos = gh(f"/users/{GH_OWNER}/repos?per_page=100&type=owner")
    out = []
    for r in repos:
        name = r["name"]
        if ONLY and name != ONLY:
            continue
        if name in CFG.get("exclude", []) or r["private"] or r["archived"]:
            continue
        if r["fork"] and name not in CFG.get("include_forks", []):
            continue
        out.append(r)
    prio = CFG.get("priority", [])
    return sorted(out, key=lambda r: (r["name"] not in prio, r["name"].lower()))


def github_state(repo: dict) -> dict:
    name, branch = repo["name"], repo["default_branch"]
    try:
        commit = gh(f"/repos/{GH_OWNER}/{name}/commits/{branch}")["sha"]
    except urllib.error.HTTPError as e:
        if e.code not in (404, 409):  # 409 = empty repository
            raise
        commit = None
    if name in CFG.get("latest_release_only", []):
        # Big apps released daily: keep only the current "Latest" release on Hugging Face.
        try:
            gh_releases = [gh(f"/repos/{GH_OWNER}/{name}/releases/latest")]
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            gh_releases = []
    else:
        gh_releases = gh(f"/repos/{GH_OWNER}/{name}/releases?per_page=100")
    releases = []
    for rel in gh_releases:
        if rel["draft"]:
            continue
        releases.append({
            "tag": rel["tag_name"],
            "assets": sorted(
                [{"name": a["name"], "size": a["size"], "updated_at": a["updated_at"],
                  "url": a["browser_download_url"]} for a in rel["assets"]],
                key=lambda a: a["name"]),
        })
    releases.sort(key=lambda r: r["tag"])
    return {"github": f"https://github.com/{GH_OWNER}/{name}", "branch": branch,
            "commit": commit, "card": card_metadata(name), "releases": releases}


def comparable(state: dict | None) -> dict | None:
    if not state:
        return None
    return {"commit": state.get("commit"), "card": state.get("card"),
            "releases": [{"tag": r["tag"], "assets": [(a["name"], a["size"], a["updated_at"])
                                                      for a in r["assets"]]}
                         for r in state.get("releases", [])]}


# ------------------------------------------------------------ Hugging Face
def hf_type(name: str) -> str:
    return CFG.get("types", {}).get(name, CFG.get("default_type", "dataset"))


def card_metadata(name: str) -> dict:
    """YAML metadata for the HF repo card: defaults from config, overridden per repo."""
    card = dict(CFG.get("card_defaults", {}).get(hf_type(name), {}))
    card.update(CFG.get("cards", {}).get(name, {}))
    return card


def hf_url(repo_id: str, rtype: str) -> str:
    return f"https://huggingface.co/{'' if rtype == 'model' else rtype + 's/'}{repo_id}"


def hf_state(repo_id: str, rtype: str) -> dict | None:
    try:
        path = hf_hub_download(repo_id, STATE_FILE, repo_type=rtype, token=api.token,
                               force_download=True)
        return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except (EntryNotFoundError, RepositoryNotFoundError):
        return None
    except Exception:  # unreadable state → just resync
        return None


def download(url: str, dest: pathlib.Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "hf-sync"})
    with urllib.request.urlopen(req, timeout=600) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f, length=1 << 20)


def add_front_matter(readme: pathlib.Path, fields: dict) -> None:
    text = readme.read_text(encoding="utf-8") if readme.exists() else f"# {readme.parent.name}\n"
    if text.startswith("---\n"):
        return
    # JSON values are valid YAML, which keeps lists and non-ASCII text safe.
    yaml = "".join(f"{k}: {json.dumps(v, ensure_ascii=False)}\n" for k, v in fields.items())
    readme.write_text(f"---\n{yaml}---\n\n{text}", encoding="utf-8")


def prepare(work: pathlib.Path, name: str, rtype: str) -> None:
    card = card_metadata(name)
    if rtype == "space":
        add_front_matter(work / "README.md", {
            "title": name, "emoji": "🕌", "colorFrom": "green", "colorTo": "blue",
            "sdk": "static", "pinned": False, **card})
        if not (work / "index.html").exists():
            html = (ROOT / "space_index.html").read_text(encoding="utf-8")
            (work / "index.html").write_text(html.replace("__TITLE__", name), encoding="utf-8")
    else:
        add_front_matter(work / "README.md", {"pretty_name": name, **card})


def sync_repo(repo: dict) -> str:
    name = repo["name"]
    rtype, repo_id = hf_type(name), f"{HF_OWNER}/{name}"
    state = github_state(repo)
    if state["commit"] is None and not state["releases"]:
        return "skipped (empty repository)"
    if not FORCE and comparable(state) == comparable(hf_state(repo_id, rtype)):
        return "up to date"

    with tempfile.TemporaryDirectory() as tmp:
        work = pathlib.Path(tmp) / name
        if state["commit"]:
            subprocess.run(["git", "clone", "--quiet", "--depth", "1", "--branch", state["branch"],
                            f"https://github.com/{GH_OWNER}/{name}.git", str(work)], check=True)
        else:
            work.mkdir()
        max_bytes = CFG.get("max_asset_mb", 5000) * 1024 * 1024
        for rel in state["releases"]:
            for a in rel["assets"]:
                if a["size"] > max_bytes:
                    print(f"  ! {name}: skip {rel['tag']}/{a['name']} ({a['size'] >> 20} MB)")
                    continue
                download(a["url"], work / "releases" / rel["tag"] / a["name"])
        prepare(work, name, rtype)
        (work / STATE_FILE).write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n",
                                       encoding="utf-8")

        api.create_repo(repo_id, repo_type=rtype, exist_ok=True,
                        **({"space_sdk": "static"} if rtype == "space" else {}))
        tags = ", ".join(r["tag"] for r in state["releases"]) or "none"
        sha = (state["commit"] or "")[:7] or "no commits"
        api.upload_folder(
            repo_id=repo_id, repo_type=rtype, folder_path=str(work),
            ignore_patterns=[".git/*", ".github/*", ".gitattributes"],
            delete_patterns=["*"],  # true mirror; HF keeps its own .gitattributes
            commit_message=f"Sync from GitHub {sha} (releases: {tags})",
        )
    if name in CFG.get("squash_history", []):
        # Drop old commits so outdated release binaries stop taking storage.
        api.super_squash_history(repo_id, repo_type=rtype,
                                 commit_message=f"Sync from GitHub {sha} (releases: {tags})")
    return f"synced → {hf_url(repo_id, rtype)}"


def main() -> int:
    if not api.token:
        print("HF_TOKEN is not set", file=sys.stderr)
        return 1
    who = api.whoami()["name"]
    print(f"Hugging Face user: {who}")
    rows, failed = [], 0
    for repo in list_repos():
        try:
            result = sync_repo(repo)
        except Exception as e:  # keep going with the other repos
            failed += 1
            traceback.print_exc()
            result = f"FAILED: {type(e).__name__}: {e}"
        print(f"{repo['name']}: {result}", flush=True)
        rows.append((repo["name"], hf_type(repo["name"]), result))

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("| Repository | HF type | Result |\n|---|---|---|\n")
            f.writelines(f"| {n} | {t} | {r} |\n" for n, t, r in rows)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

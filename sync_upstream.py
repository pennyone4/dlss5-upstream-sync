#!/usr/bin/env python3
"""
Automated GitHub Releases -> Gitee orphan-branch chunked mirror syncer.

Fetches latest upstream assets from GitHub Releases API, validates official size,
SHA-256 digest, and binary integrity, splits assets into <= 7 MiB immutable
content-addressed parts (avoiding Gitee raw >10 MB anonymous HTTP 403), generates
upstream_manifest.json, and force-pushes a single-commit orphan branch to Gitee
so the mirror repository never accumulates binary Git history.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any


USER_AGENT = "DLSS5-PLUS-Upstream-Sync/1.0"
DEFAULT_CHUNK_SIZE = 7 * 1024 * 1024  # 7 MiB (< Gitee ~10 MB raw limit)


def log(msg: str) -> None:
    print(msg, flush=True)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def http_get_bytes(url: str, headers: dict[str, str] | None = None, timeout: int = 60, retries: int = 3) -> bytes:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status} for {url}")
                return resp.read()
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2 * attempt)
    raise RuntimeError(f"Failed to GET {url}: {last_err}")


def fetch_github_latest_asset(repo: str, asset_name: str, github_token: str | None) -> dict[str, Any]:
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    headers = {"Accept": "application/vnd.github+json"}
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"
    raw = http_get_bytes(api_url, headers=headers, timeout=30, retries=3)
    release = json.loads(raw.decode("utf-8"))
    tag = str(release.get("tag_name") or "").strip()
    published_at = str(release.get("published_at") or "").strip()
    for item in release.get("assets") or []:
        if item.get("name") != asset_name:
            continue
        url = str(item.get("browser_download_url") or "").strip()
        size = int(item.get("size") or 0)
        digest = str(item.get("digest") or "").strip().lower()
        sha = digest[7:] if digest.startswith("sha256:") else ""
        expected_prefix = f"https://github.com/{repo}/releases/download/"
        if not url.startswith(expected_prefix) or "/../" in url or not url.endswith("/" + asset_name):
            raise RuntimeError(f"Unexpected asset URL for {repo}/{asset_name}: {url}")
        if size < 4096:
            raise RuntimeError(f"Asset too small ({size} bytes) for {repo}/{asset_name}")
        return {
            "repo": repo,
            "name": asset_name,
            "tag": tag,
            "published_at": published_at,
            "browser_download_url": url,
            "size": size,
            "sha256": sha,
        }
    raise RuntimeError(f"Asset {asset_name} not found in latest release of {repo}")


def validate_payload(data: bytes, mode: str, asset_name: str) -> None:
    if len(data) < 4096:
        raise RuntimeError(f"{asset_name}: payload too small ({len(data)} bytes)")
    if mode == "pe64":
        if data[:2] != b"MZ":
            raise RuntimeError(f"{asset_name}: missing MZ header")
    elif mode == "reframework_zip":
        if data[:2] != b"PK":
            raise RuntimeError(f"{asset_name}: missing ZIP PK header")
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            names = {n.replace("\\", "/") for n in zf.namelist()}
            if "dinput8.dll" not in names:
                raise RuntimeError(f"{asset_name}: dinput8.dll not found in archive")
            dll_head = zf.read("dinput8.dll")[:2]
            if dll_head != b"MZ":
                raise RuntimeError(f"{asset_name}: extracted dinput8.dll missing MZ header")


def fetch_remote_gitee_manifest(owner: str, repo: str, branch: str) -> dict[str, Any] | None:
    url = f"https://gitee.com/{owner}/{repo}/raw/{branch}/upstream_manifest.json?t={int(time.time())}"
    try:
        raw = http_get_bytes(url, headers={"Cache-Control": "no-cache"}, timeout=20, retries=2)
        return json.loads(raw.decode("utf-8"))
    except Exception as exc:
        log(f"[INFO] Remote Gitee manifest not available yet ({exc}); treating as initial sync.")
        return None


def verify_gitee_token_login(gitee_token: str, fallback_user: str) -> str:
    if not gitee_token:
        return fallback_user
    url = f"https://gitee.com/api/v5/user?access_token={urllib.parse.quote(gitee_token, safe='')}"
    try:
        raw = http_get_bytes(url, timeout=20, retries=2)
        info = json.loads(raw.decode("utf-8"))
        login = str(info.get("login") or "").strip()
        if login:
            log(f"[INFO] Verified Gitee token belongs to account: {login}")
            return login
    except Exception as exc:
        safe_err = str(exc).replace(gitee_token, "***")
        raise RuntimeError(f"Gitee token validation failed: {safe_err}")
    return fallback_user


def load_existing_manifest(clone_dir: Path) -> dict[str, dict[str, Any]]:
    manifest_path = clone_dir / "upstream_manifest.json"
    if not manifest_path.is_file():
        return {}
    try:
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
        out: dict[str, dict[str, Any]] = {}
        for asset in doc.get("assets") or []:
            repo = str(asset.get("repo") or "")
            name = str(asset.get("name") or "")
            if repo and name:
                out[f"{repo}/{name}"] = asset
        return out
    except Exception:
        return {}


def manifest_entry_matches(existing: dict[str, Any] | None, meta: dict[str, Any]) -> bool:
    if not existing:
        return False
    if existing.get("browser_download_url") != meta["browser_download_url"]:
        return False
    if int(existing.get("size") or 0) != meta["size"]:
        return False
    existing_digest = str(existing.get("digest") or "").lower()
    if not existing_digest.startswith("sha256:") or len(existing_digest) != 71:
        return False
    if meta["sha256"] and existing_digest != f"sha256:{meta['sha256']}":
        return False
    parts = existing.get("parts") or []
    return bool(parts) and sum(int(p.get("size") or 0) for p in parts) == meta["size"]


def can_reuse_existing_asset(existing: dict[str, Any] | None, meta: dict[str, Any], clone_dir: Path) -> bool:
    if not manifest_entry_matches(existing, meta):
        return False
    assert existing is not None
    total = 0
    for part in existing.get("parts") or []:
        rel = str(part.get("path") or "")
        p_size = int(part.get("size") or 0)
        p_sha = str(part.get("sha256") or "").lower()
        if not rel or ".." in rel or p_size <= 0 or len(p_sha) != 64:
            return False
        fp = clone_dir / rel
        if not fp.is_file() or fp.stat().st_size != p_size or sha256_file(fp) != p_sha:
            return False
        total += p_size
    return total == meta["size"]


def write_chunked_asset(
    stage_dir: Path,
    key: str,
    asset_name: str,
    data: bytes,
    full_sha: str,
    chunk_size: int,
) -> list[dict[str, Any]]:
    rel_dir = Path(key) / full_sha[:12]
    abs_dir = stage_dir / rel_dir
    abs_dir.mkdir(parents=True, exist_ok=True)
    parts: list[dict[str, Any]] = []
    offset = 0
    index = 1
    while offset < len(data):
        chunk = data[offset : offset + chunk_size]
        part_name = f"{asset_name}.part{index:02d}"
        part_rel = (rel_dir / part_name).as_posix()
        (stage_dir / part_rel).write_bytes(chunk)
        parts.append(
            {
                "path": part_rel,
                "size": len(chunk),
                "sha256": sha256_bytes(chunk),
            }
        )
        offset += len(chunk)
        index += 1
    return parts


def copy_existing_parts(existing: dict[str, Any], clone_dir: Path, stage_dir: Path) -> None:
    for part in existing["parts"]:
        rel = part["path"]
        src = clone_dir / rel
        dst = stage_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    return env


def to_text(val: str | bytes | None) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return val


def run_git(
    args: list[str],
    cwd: Path,
    redact: str | None = None,
    timeout: int = 180,
    http_tuning: bool = False,
) -> subprocess.CompletedProcess[str]:
    cmd = ["git"]
    if http_tuning:
        cmd.extend(
            [
                "-c",
                "http.version=HTTP/1.1",
                "-c",
                "http.postBuffer=16777216",
                "-c",
                "http.connectTimeout=20",
                "-c",
                "http.lowSpeedLimit=1024",
                "-c",
                "http.lowSpeedTime=30",
            ]
        )
    cmd.extend(args)
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=git_env(),
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        out = (to_text(exc.stdout) + "\n" + to_text(exc.stderr)).strip()
        if redact:
            out = out.replace(redact, "***")
        raise RuntimeError(f"git {' '.join(args[:2])} timed out after {timeout}s: {out}")
    if proc.returncode != 0:
        msg = (to_text(proc.stdout) + "\n" + to_text(proc.stderr)).strip()
        if redact:
            msg = msg.replace(redact, "***")
        raise RuntimeError(f"git {' '.join(args[:2])} failed ({proc.returncode}): {msg}")
    return proc


def build_readme(manifest: dict[str, Any]) -> str:
    lines = [
        "# DLSS5 PLUS Upstream Auto-Mirror",
        "",
        "此仓库由 GitHub Actions 自动定时同步（单提交孤儿分支，永不膨胀），为大陆用户提供免登录高速分卷镜像。",
        "客户端下载后会严格校验上游 GitHub Release 官方 SHA-256。",
        "",
        f"- 最近同步时间 (UTC): `{manifest['generated_at']}`",
        "",
        "| 组件 | 上游仓库 | 文件名 | 大小 | 分卷数 | 官方 SHA-256 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for a in manifest["assets"]:
        size_mb = a["size"] / (1024 * 1024)
        sha = a["digest"].replace("sha256:", "")
        lines.append(
            f"| `{a['key']}` | `{a['repo']}` | `{a['name']}` | {size_mb:.2f} MB | {len(a['parts'])} | `{sha[:16]}...` |"
        )
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync upstream GitHub releases into chunked Gitee orphan mirror.")
    parser.add_argument("--config", default="upstream_targets.json", help="Path to upstream_targets.json")
    parser.add_argument("--gitee-owner", default=os.environ.get("GITEE_OWNER", "pennyone"))
    parser.add_argument("--gitee-repo", default=os.environ.get("GITEE_REPO", "dlss5-upstream-mirror"))
    parser.add_argument("--gitee-branch", default=os.environ.get("GITEE_BRANCH", "master"))
    parser.add_argument("--force", action="store_true", help="Force re-download and push even if unchanged")
    parser.add_argument("--dry-run", action="store_true", help="Do not push to Gitee")
    parser.add_argument("--output-dir", default="", help="Optional local output directory for testing")
    args = parser.parse_args()

    cfg_path = Path(args.config)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    chunk_size = int(cfg.get("chunk_size_bytes") or DEFAULT_CHUNK_SIZE)
    fallback_mirrors = list(cfg.get("fallback_mirrors") or [])
    targets = list(cfg.get("targets") or [])
    if not targets:
        raise RuntimeError("No targets configured in upstream_targets.json")

    github_token = os.environ.get("GITHUB_TOKEN", "").strip() or None
    gitee_token = os.environ.get("GITEE_TOKEN", "").strip()
    gitee_user = os.environ.get("GITEE_USER", args.gitee_owner).strip()
    if not args.dry_run and not args.output_dir:
        if not gitee_token:
            raise RuntimeError("GITEE_TOKEN environment variable is required to push to Gitee.")
        gitee_user = verify_gitee_token_login(gitee_token, gitee_user)

    public_gitee_url = f"https://gitee.com/{args.gitee_owner}/{args.gitee_repo}.git"
    push_gitee_url = (
        f"https://{urllib.parse.quote(gitee_user, safe='')}:{urllib.parse.quote(gitee_token, safe='')}@gitee.com/"
        f"{args.gitee_owner}/{args.gitee_repo}.git"
        if gitee_token
        else public_gitee_url
    )

    # 1. Query all GitHub upstream releases first (fast & local inside GitHub Actions).
    metas: dict[str, dict[str, Any] | None] = {}
    for target in targets:
        repo = str(target["repo"])
        asset_name = str(target["asset_name"])
        map_key = f"{repo}/{asset_name}"
        try:
            metas[map_key] = fetch_github_latest_asset(repo, asset_name, github_token)
            m = metas[map_key]
            assert m is not None
            log(f"[UPSTREAM] {map_key}: tag={m['tag']} size={m['size']} sha256={m['sha256'][:12] if m['sha256'] else 'computed-on-dl'}")
        except Exception as exc:
            log(f"[WARN] Upstream query failed for {map_key}: {exc}")
            metas[map_key] = None

    # 2. Fast-path check via raw upstream_manifest.json (avoids slow git clone when unchanged or empty).
    remote_doc: dict[str, Any] | None = None
    remote_map: dict[str, dict[str, Any]] = {}
    if not args.output_dir:
        remote_doc = fetch_remote_gitee_manifest(args.gitee_owner, args.gitee_repo, args.gitee_branch)
        if remote_doc:
            for asset in remote_doc.get("assets") or []:
                r_repo = str(asset.get("repo") or "")
                r_name = str(asset.get("name") or "")
                if r_repo and r_name:
                    remote_map[f"{r_repo}/{r_name}"] = asset
            if not args.force:
                same_cfg = (
                    list(remote_doc.get("fallback_mirrors") or []) == fallback_mirrors
                    and int(remote_doc.get("chunk_size_bytes") or 0) == chunk_size
                )
                all_match = same_cfg and all(
                    metas[f"{t['repo']}/{t['asset_name']}"] is not None
                    and manifest_entry_matches(
                        remote_map.get(f"{t['repo']}/{t['asset_name']}"),
                        metas[f"{t['repo']}/{t['asset_name']}"] or {},
                    )
                    for t in targets
                )
                if all_match:
                    log("[DONE] Remote Gitee upstream_manifest.json is already up to date. No download or push needed.")
                    return 0

    with tempfile.TemporaryDirectory(prefix="dlss5-sync-") as tmp:
        tmp_path = Path(tmp)
        clone_dir = tmp_path / "existing"
        stage_dir = Path(args.output_dir).resolve() if args.output_dir else (tmp_path / "stage")
        if args.output_dir and stage_dir.exists():
            shutil.rmtree(stage_dir)
        stage_dir.mkdir(parents=True, exist_ok=True)

        existing_map: dict[str, dict[str, Any]] = {}
        # Only clone existing Gitee repo if we might reuse an unchanged/preserved target from it.
        need_clone = bool(remote_doc) and not args.output_dir and (
            any(metas[f"{t['repo']}/{t['asset_name']}"] is None for t in targets)
            or (
                not args.force
                and any(
                    metas[f"{t['repo']}/{t['asset_name']}"] is not None
                    and manifest_entry_matches(
                        remote_map.get(f"{t['repo']}/{t['asset_name']}"),
                        metas[f"{t['repo']}/{t['asset_name']}"] or {},
                    )
                    for t in targets
                )
            )
        )
        if need_clone:
            try:
                log(f"[INFO] Cloning existing Gitee mirror ({args.gitee_branch}) to reuse unchanged assets...")
                run_git(
                    ["clone", "--depth", "1", "--branch", args.gitee_branch, public_gitee_url, str(clone_dir)],
                    tmp_path,
                    timeout=90,
                    http_tuning=True,
                )
                existing_map = load_existing_manifest(clone_dir)
                log(f"[INFO] Loaded existing Gitee mirror clone ({len(existing_map)} assets).")
            except Exception as exc:
                log(f"[WARN] Could not clone existing Gitee mirror ({exc}); will re-download all targets cleanly.")

        new_assets: list[dict[str, Any]] = []
        for target in targets:
            key = str(target["key"])
            repo = str(target["repo"])
            asset_name = str(target["asset_name"])
            validate_mode = str(target.get("validate") or "")
            map_key = f"{repo}/{asset_name}"
            meta = metas[map_key]
            existing = existing_map.get(map_key)

            if meta is None:
                if existing and can_reuse_existing_asset(
                    existing,
                    {
                        "browser_download_url": existing["browser_download_url"],
                        "size": int(existing["size"]),
                        "sha256": str(existing["digest"]).replace("sha256:", ""),
                    },
                    clone_dir,
                ):
                    log(f"[WARN] Preserving previous valid mirror for {map_key}.")
                    copy_existing_parts(existing, clone_dir, stage_dir)
                    new_assets.append(existing)
                    continue
                raise RuntimeError(f"Failed to query {map_key} and no valid previous mirror exists.")

            if not args.force and can_reuse_existing_asset(existing, meta, clone_dir):
                log(f"[SKIP] {map_key} unchanged ({meta['tag']}, {meta['size']} bytes); reusing parts.")
                copy_existing_parts(existing, clone_dir, stage_dir)
                new_assets.append(existing)
                continue

            log(f"[SYNC] Downloading {map_key} ({meta['tag']}, {meta['size']} bytes)...")
            dl_headers = {"Authorization": f"Bearer {github_token}"} if github_token else None
            payload = http_get_bytes(meta["browser_download_url"], headers=dl_headers, timeout=180, retries=3)
            if len(payload) != meta["size"]:
                raise RuntimeError(f"{map_key}: size mismatch (got {len(payload)}, expected {meta['size']})")
            actual_sha = sha256_bytes(payload)
            if meta["sha256"] and actual_sha != meta["sha256"]:
                raise RuntimeError(f"{map_key}: SHA-256 mismatch (got {actual_sha}, expected {meta['sha256']})")
            validate_payload(payload, validate_mode, asset_name)

            parts = write_chunked_asset(stage_dir, key, asset_name, payload, actual_sha, chunk_size)
            new_assets.append(
                {
                    "key": key,
                    "repo": repo,
                    "name": asset_name,
                    "tag": meta["tag"],
                    "published_at": meta["published_at"],
                    "browser_download_url": meta["browser_download_url"],
                    "digest": f"sha256:{actual_sha}",
                    "size": meta["size"],
                    "parts": parts,
                }
            )
            log(f"[OK] {map_key} split into {len(parts)} parts (sha256={actual_sha[:12]}...).")

        manifest = {
            "schema_version": 1,
            "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "chunk_size_bytes": chunk_size,
            "fallback_mirrors": fallback_mirrors,
            "assets": new_assets,
        }
        (stage_dir / "upstream_manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (stage_dir / "README.md").write_text(build_readme(manifest), encoding="utf-8")

        if args.dry_run or args.output_dir:
            log(f"[DRY-RUN] Staged manifest and parts at {stage_dir}")
            return 0

        # Build an orphan staging branch and push one small file per commit so each
        # trans-Pacific HTTPS push to Gitee is small (2-7 MB compressed) and resilient,
        # then atomically flip the target branch (0-byte ref update) for zero downtime.
        staging_branch = "sync-staging"
        run_git(["init", "-b", staging_branch], stage_dir)
        run_git(["config", "user.name", "DLSS5 Auto Sync"], stage_dir)
        run_git(["config", "user.email", "actions@users.noreply.github.com"], stage_dir)
        run_git(["config", "core.autocrlf", "false"], stage_dir)
        run_git(["remote", "add", "origin", push_gitee_url], stage_dir, redact=gitee_token)

        def push_with_retry(refspec: str, force: bool, label: str, timeout: int = 180) -> None:
            push_args = ["push", "--progress"]
            if force:
                push_args.append("--force")
            push_args.extend(["origin", refspec])
            last_err: Exception | None = None
            for attempt in range(1, 4):
                t0 = time.monotonic()
                try:
                    log(f"[PUSH] {label} (attempt {attempt}/3)...")
                    proc = run_git(push_args, stage_dir, redact=gitee_token, timeout=timeout, http_tuning=True)
                    elapsed = time.monotonic() - t0
                    detail = (proc.stderr or proc.stdout or "").strip().splitlines()
                    tail = detail[-1] if detail else "ok"
                    log(f"[PUSH OK] {label} in {elapsed:.1f}s ({tail})")
                    return
                except Exception as exc:
                    last_err = exc
                    log(f"[WARN] {label} attempt {attempt}/3 failed after {time.monotonic() - t0:.1f}s: {exc}")
                    if attempt < 3:
                        time.sleep(5 * attempt)
            assert last_err is not None
            raise last_err

        # Step 1: Tiny initial orphan commit (README.md) to verify push path fast.
        run_git(["add", "README.md"], stage_dir)
        run_git(["commit", "-m", f"chore(sync): init staging {manifest['generated_at']}"], stage_dir)
        push_with_retry(f"HEAD:{staging_branch}", force=True, label="README.md (staging init)", timeout=90)

        # Step 2: Commit & push each part individually (<= 3.5 MiB each, < 16 MiB postBuffer).
        for asset in new_assets:
            for part in asset["parts"]:
                rel = part["path"]
                run_git(["add", rel], stage_dir)
                run_git(["commit", "-m", f"chore(sync): add {rel}"], stage_dir)
                push_with_retry(f"HEAD:{staging_branch}", force=False, label=rel, timeout=120)

        # Step 3: Add upstream_manifest.json last, then atomically swap target branch.
        run_git(["add", "upstream_manifest.json"], stage_dir)
        run_git(["commit", "-m", f"chore(sync): publish upstream mirror {manifest['generated_at']}"], stage_dir)
        push_with_retry(f"HEAD:{staging_branch}", force=False, label="upstream_manifest.json", timeout=90)
        push_with_retry(f"HEAD:{args.gitee_branch}", force=True, label=f"atomic flip -> {args.gitee_branch}", timeout=90)

        # Step 4: Clean up temporary staging branch (best effort).
        try:
            run_git(["push", "origin", f":{staging_branch}"], stage_dir, redact=gitee_token, timeout=60, http_tuning=True)
        except Exception as exc:
            log(f"[WARN] Could not delete temporary {staging_branch} branch (non-fatal): {exc}")

        log(f"[PUSHED] Updated {public_gitee_url} ({len(new_assets)} assets, zero-downtime orphan swap).")
        return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1)

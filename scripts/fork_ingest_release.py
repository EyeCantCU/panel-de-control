#!/usr/bin/env python3
"""Ingest an upstream Panel de Control release, replay fork feature commits,
redirect self_updater.py to the fork, verify tests, and repackage Panel.de.Control.zip.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ASSET_CANDIDATES = ("Panel.de.Control.zip", "Panel de Control.zip")
PLUGIN_DIR_NAME = "Panel de Control"
OUTPUT_ZIP_NAME = "Panel.de.Control.zip"
PYTEST_SUITES = (
    "tests/test_tdp_xbox_ally_x_kernel_pending.py",
    "tests/test_tdp_firmware_attr.py",
    "tests/test_tdp_factory.py",
    "tests/test_device_quirks.py",
    "tests/test_device_registry.py",
    "tests/test_shared_device_catalog.py",
    "tests/test_controllers_ip_profile.py",
)


def run(cmd: list[str], *, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    print(f"+ {' '.join(cmd)}", flush=True)
    return subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, check=check)


def api_json(url: str, token: str | None) -> tuple[int, dict]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "pdc-fork-ingest",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, {"message": body}


def download_file(url: str, dest: Path, token: str | None) -> None:
    headers = {"User-Agent": "pdc-fork-ingest"}
    if token and "api.github.com" in url:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=120) as resp:  # noqa: S310
        dest.write_bytes(resp.read())


def find_zip_asset(release: dict) -> dict | None:
    for asset in release.get("assets") or []:
        if asset.get("name") in ASSET_CANDIDATES:
            return asset
    return None


def extract_zip_preserving_modes(zip_path: Path, dest: Path) -> Path:
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            out = Path(zf.extract(info, dest))
            mode = (info.external_attr >> 16) & 0o777
            if mode and not out.is_symlink():
                os.chmod(out, mode)
    top = dest / PLUGIN_DIR_NAME
    if top.is_dir():
        return top
    subdirs = [p for p in dest.iterdir() if p.is_dir()]
    if len(subdirs) == 1:
        return subdirs[0]
    raise RuntimeError(f"Unexpected zip layout inside {zip_path}")


def create_zip_preserving_modes(staging_parent: Path, folder_name: str, out_zip: Path) -> None:
    root = staging_parent / folder_name
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for path in sorted(root.rglob("*")):
            arcname = path.relative_to(staging_parent).as_posix()
            st = path.stat()
            if path.is_dir():
                info = zipfile.ZipInfo(arcname + "/")
                info.external_attr = (st.st_mode & 0xFFFF) << 16
                zf.writestr(info, b"")
            else:
                info = zipfile.ZipInfo.from_file(path, arcname)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = (st.st_mode & 0xFFFF) << 16
                with open(path, "rb") as fh:
                    zf.writestr(info, fh.read())


def write_github_output(values: dict[str, str]) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT")
    if not out_path:
        return
    with open(out_path, "a", encoding="utf-8") as fh:
        for key, value in values.items():
            fh.write(f"{key}={value}\n")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--upstream-repo", default="Hooandee/panel-de-control")
    parser.add_argument("--fork-repo", required=True)
    parser.add_argument("--feature-branch", default="feat/rog-xbox-ally-x20")
    parser.add_argument("--upstream-tag", default="")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--out-dir", required=True)
    args = parser.parse_args()

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    fork_owner = args.fork_repo.split("/", 1)[0]
    upstream_owner = args.upstream_repo.split("/", 1)[0]
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Resolve upstream release.
    if args.upstream_tag:
        rel_url = f"https://api.github.com/repos/{args.upstream_repo}/releases/tags/{args.upstream_tag}"
    else:
        rel_url = f"https://api.github.com/repos/{args.upstream_repo}/releases/latest"
    status, upstream_rel = api_json(rel_url, token)
    if status != 200:
        raise RuntimeError(f"Failed to query {rel_url}: HTTP {status} {upstream_rel}")
    if upstream_rel.get("draft") or upstream_rel.get("prerelease"):
        print("Upstream release is draft/prerelease; skipping.")
        write_github_output({"should_publish": "false"})
        return 0
    tag = str(upstream_rel["tag_name"])
    upstream_asset = find_zip_asset(upstream_rel)
    if upstream_asset is None:
        print(f"Upstream release {tag} has no {OUTPUT_ZIP_NAME} asset yet; skipping.")
        write_github_output({"should_publish": "false"})
        return 0

    # 2. Check whether fork already published this tag.
    fork_rel_url = f"https://api.github.com/repos/{args.fork_repo}/releases/tags/{tag}"
    fork_status, fork_rel = api_json(fork_rel_url, token)
    if (
        not args.force
        and fork_status == 200
        and not fork_rel.get("draft")
        and find_zip_asset(fork_rel) is not None
    ):
        print(f"Fork already published {tag} with {OUTPUT_ZIP_NAME}; nothing to do.")
        write_github_output({"should_publish": "false", "tag_name": tag})
        return 0

    with tempfile.TemporaryDirectory(prefix="pdc-ingest-") as tmp:
        tmp_path = Path(tmp)
        repo_dir = tmp_path / "repo"

        # 3. Clone upstream and fetch tag + fork feature branch.
        upstream_git = f"https://github.com/{args.upstream_repo}.git"
        fork_git = (
            f"https://x-access-token:{token}@github.com/{args.fork_repo}.git"
            if token
            else f"https://github.com/{args.fork_repo}.git"
        )
        run(["git", "init", str(repo_dir)])
        run(["git", "config", "user.name", "github-actions[bot]"], cwd=repo_dir)
        run(
            ["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"],
            cwd=repo_dir,
        )
        run(["git", "remote", "add", "upstream", upstream_git], cwd=repo_dir)
        run(["git", "remote", "add", "fork", fork_git], cwd=repo_dir)
        run(["git", "fetch", "upstream", f"refs/tags/{tag}:refs/tags/{tag}"], cwd=repo_dir)
        run(["git", "fetch", "fork", f"refs/heads/{args.feature_branch}:refs/heads/fork-feature"], cwd=repo_dir)

        # 4. Replay feature branch commits onto the upstream tag unless already merged upstream.
        cherry = run(["git", "cherry", tag, "fork-feature"], cwd=repo_dir)
        pending_commits = [line for line in cherry.stdout.splitlines() if line.startswith("+ ")]
        feature_applied = False
        if pending_commits:
            merge_base = run(["git", "merge-base", tag, "fork-feature"], cwd=repo_dir).stdout.strip()
            if not merge_base:
                raise RuntimeError(f"No common ancestor between {tag} and {args.feature_branch}")
            run(["git", "checkout", "-B", "release-build", "fork-feature"], cwd=repo_dir)
            rebase = run(["git", "rebase", "--onto", tag, merge_base, "release-build"], cwd=repo_dir, check=False)
            if rebase.returncode != 0:
                conflicts = run(
                    ["git", "diff", "--name-only", "--diff-filter=U"], cwd=repo_dir, check=False
                ).stdout.strip()
                raise RuntimeError(
                    f"Rebase of {args.feature_branch} onto {tag} failed!\n"
                    f"Conflicting files:\n{conflicts}\n{rebase.stdout}\n{rebase.stderr}"
                )
            feature_applied = True
            print(f"Rebased {len(pending_commits)} commit(s) from {args.feature_branch} onto {tag}.")
        else:
            run(["git", "checkout", "-B", "release-build", tag], cwd=repo_dir)
            print(f"All commits from {args.feature_branch} are already present in {tag}.")

        # Determine changed files vs upstream tag BEFORE applying updater redirect.
        changed_files = [
            line.strip()
            for line in run(["git", "diff", "--name-only", tag, "HEAD"], cwd=repo_dir).stdout.splitlines()
            if line.strip()
        ]
        frontend_changed = any(
            path.startswith(("src/", "kiosk/")) or path in ("package.json", "pnpm-lock.yaml", "rollup.config.js")
            for path in changed_files
        )

        # 5. Redirect self_updater.py to the fork owner.
        updater_path = repo_dir / "py_modules" / "self_updater.py"
        updater_src = updater_path.read_text(encoding="utf-8")
        needle = f'_GITHUB_OWNER = "{upstream_owner}"'
        replacement = f'_GITHUB_OWNER = "{fork_owner}"'
        if updater_src.count(needle) != 1:
            raise RuntimeError(
                f"Expected exactly one occurrence of {needle!r} in py_modules/self_updater.py"
            )
        updater_path.write_text(updater_src.replace(needle, replacement, 1), encoding="utf-8")
        run(["git", "add", "py_modules/self_updater.py"], cwd=repo_dir)
        run(
            ["git", "commit", "-m", f"chore(fork): redirect self-updater to {fork_owner} for {tag}"],
            cwd=repo_dir,
        )

        # 6. Verify merged code with catalog check + pytest.
        cat_check = run([sys.executable, "scripts/export_device_catalog.py", "--check"], cwd=repo_dir, check=False)
        if cat_check.returncode != 0:
            raise RuntimeError(f"Catalog check failed:\n{cat_check.stdout}\n{cat_check.stderr}")

        existing_suites = [s for s in PYTEST_SUITES if (repo_dir / s).is_file()]
        if existing_suites:
            pt = run([sys.executable, "-m", "pytest", "-q", *existing_suites], cwd=repo_dir, check=False)
            print(pt.stdout)
            if pt.returncode != 0:
                raise RuntimeError(f"pytest failed:\n{pt.stdout}\n{pt.stderr}")

        # 7. Download and unpack upstream's official Panel.de.Control.zip to reuse binaries (and dist/).
        upstream_zip = tmp_path / "upstream.zip"
        download_file(str(upstream_asset["browser_download_url"]), upstream_zip, token)
        upstream_extracted = extract_zip_preserving_modes(upstream_zip, tmp_path / "upstream_extracted")

        # Extract upstream's baked PostHog token (if present) so main.py matches upstream release builds.
        upstream_main = (upstream_extracted / "main.py").read_text(encoding="utf-8")
        token_match = re.search(r'"(phc_[a-zA-Z0-9_-]+)"', upstream_main)
        baked_token = token_match.group(1) if token_match else ""

        # Populate bin/ (and dist/ unless frontend changed) inside repo_dir so copy-plugin-payload.mjs runs verbatim.
        repo_bin = repo_dir / "bin"
        if repo_bin.exists():
            shutil.rmtree(repo_bin)
        shutil.copytree(upstream_extracted / "bin", repo_bin)

        if frontend_changed:
            print("Frontend files changed on feature branch; rebuilding dist/ with pnpm...")
            build = run(["pnpm", "install", "--frozen-lockfile"], cwd=repo_dir, check=False)
            if build.returncode != 0:
                raise RuntimeError(f"pnpm install failed:\n{build.stdout}\n{build.stderr}")
            build = run(["pnpm", "build"], cwd=repo_dir, check=False)
            if build.returncode != 0:
                raise RuntimeError(f"pnpm build failed:\n{build.stdout}\n{build.stderr}")
        else:
            repo_dist = repo_dir / "dist"
            if repo_dist.exists():
                shutil.rmtree(repo_dist)
            shutil.copytree(upstream_extracted / "dist", repo_dist)

        # 8. Package using upstream's own payload script.
        staging = tmp_path / "staging"
        staged_plugin = staging / PLUGIN_DIR_NAME
        copy_res = run(["node", "scripts/copy-plugin-payload.mjs", str(repo_dir), str(staged_plugin)], cwd=repo_dir, check=False)
        if copy_res.returncode != 0:
            raise RuntimeError(f"copy-plugin-payload.mjs failed:\n{copy_res.stdout}\n{copy_res.stderr}")

        # Re-inject baked PostHog token into staged main.py if upstream release had one.
        if baked_token:
            staged_main = staged_plugin / "main.py"
            main_text = staged_main.read_text(encoding="utf-8")
            if "__PDC_PROJECT_TOKEN__" in main_text:
                staged_main.write_text(
                    main_text.replace("__PDC_PROJECT_TOKEN__", baked_token, 1),
                    encoding="utf-8",
                )

        # Ensure bundled binaries stay executable.
        for binary in (staged_plugin / "bin").glob("*"):
            if binary.is_file() and not binary.name.endswith((".txt", ".dll")) and not binary.name.startswith(".") and "LICENSE" not in binary.name:
                os.chmod(binary, binary.stat().st_mode | 0o111)

        # Sanity-check the staged payload before zipping.
        staged_updater = (staged_plugin / "py_modules" / "self_updater.py").read_text(encoding="utf-8")
        if replacement not in staged_updater:
            raise RuntimeError("Staged self_updater.py is missing fork owner redirect!")

        # 9. Repackage zip and push tag to fork.
        out_zip = out_dir / OUTPUT_ZIP_NAME
        create_zip_preserving_modes(staging, PLUGIN_DIR_NAME, out_zip)

        # Verify zip readability and permissions.
        with zipfile.ZipFile(out_zip) as zf:
            names = set(zf.namelist())
            assert f"{PLUGIN_DIR_NAME}/main.py" in names
            assert f"{PLUGIN_DIR_NAME}/py_modules/self_updater.py" in names
            ryzen_name = f"{PLUGIN_DIR_NAME}/bin/ryzenadj"
            if ryzen_name in names:
                mode = (zf.getinfo(ryzen_name).external_attr >> 16) & 0o777
                assert mode & 0o111, f"{ryzen_name} lost executable bit: {oct(mode)}"

        # Push release tag pointing to the exact rebased + redirected commit.
        commit_sha = run(["git", "rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
        if token:
            run(["git", "tag", "-f", tag, "HEAD"], cwd=repo_dir)
            run(["git", "push", "fork", f"refs/tags/{tag}", "--force"], cwd=repo_dir)

        # Build release notes: keep upstream's exact multilingual body + short fork footer.
        upstream_body = str(upstream_rel.get("body") or "").strip()
        fork_note = (
            f"\n\n---\n_Fork build of `{args.upstream_repo}@{tag}`"
            + (f" with `{args.feature_branch}` applied" if feature_applied else " (feature already upstream)")
            + f" and in-app updates pointed to `{args.fork_repo}`._\n"
        )
        notes_path = out_dir / "release-notes.md"
        notes_path.write_text((upstream_body + fork_note).lstrip(), encoding="utf-8")

        release_title = str(upstream_rel.get("name") or tag)
        write_github_output(
            {
                "should_publish": "true",
                "tag_name": tag,
                "release_title": release_title,
                "zip_path": str(out_zip),
                "notes_path": str(notes_path),
                "commit_sha": commit_sha,
                "feature_applied": "true" if feature_applied else "false",
            }
        )
        print(f"Prepared {out_zip} for {args.fork_repo}@{tag} (commit {commit_sha[:8]}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

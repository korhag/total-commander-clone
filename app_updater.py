"""
Waypane - Read-only version checks, explicit Windows rebuilds and separate publishing.
"""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from config_backup import (
    _authGitEnv,
    _loadSavedGitAuth,
    _runGit,
    findGitRepoRoot,
    loadGitAccountProfile,
    resolveBackupRepoRoot,
    runGitPushWithAuth,
)


# Public upstream (read without credentials).
PUBLIC_REPO_OWNER = "korhag"
PUBLIC_REPO_NAME = "waypane"
PUBLIC_REPO = f"{PUBLIC_REPO_OWNER}/{PUBLIC_REPO_NAME}"
PUBLIC_REPO_HTTPS = f"https://github.com/{PUBLIC_REPO}.git"
PUBLIC_DEFAULT_BRANCH = "main"

_VERSION_RE = re.compile(
    r'(?m)^APP_VERSION\s*=\s*["\'](\d+\.\d+\.\d+(?:\.\d+)?)["\']'
)


# ------------------------------------------------------------
# Function: parseVersion
# Purpose: Parse "x.y.z" into a comparable tuple of ints.
# ------------------------------------------------------------
def parseVersion(text: str) -> Optional[Tuple[int, ...]]:
    raw = (text or "").strip()
    if not raw:
        return None
    parts = []
    for piece in raw.split("."):
        if not piece.isdigit():
            return None
        parts.append(int(piece))
    if len(parts) < 2:
        return None
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


# ------------------------------------------------------------
# Function: parseAppVersionFromText
# Purpose: Extract APP_VERSION from app_version.py contents.
# ------------------------------------------------------------
def parseAppVersionFromText(text: str) -> Optional[str]:
    match = _VERSION_RE.search(text or "")
    if not match:
        return None
    return match.group(1)


# ------------------------------------------------------------
# Function: compareVersions
# Purpose: -1 if a<b, 0 if equal, 1 if a>b. None if unparsable.
# ------------------------------------------------------------
def compareVersions(a: str, b: str) -> Optional[int]:
    ta = parseVersion(a)
    tb = parseVersion(b)
    if ta is None or tb is None:
        return None
    if ta < tb:
        return -1
    if ta > tb:
        return 1
    return 0


# ------------------------------------------------------------
# Function: _looksLikeProjectRoot
# Purpose: Folder has main.py and the update/build scripts.
# ------------------------------------------------------------
def _looksLikeProjectRoot(path: str) -> bool:
    if not path or not os.path.isdir(path):
        return False
    return (
        os.path.isfile(os.path.join(path, "main.py"))
        and os.path.isfile(os.path.join(path, "scripts", "update-and-rebuild.bat"))
        and os.path.isfile(os.path.join(path, "scripts", "build.bat"))
    )


# ------------------------------------------------------------
# Function: findProjectRoot
# Purpose: Walk parents for a project folder (with or without .git).
# ------------------------------------------------------------
def findProjectRoot(start_path: Optional[str] = None) -> Optional[str]:
    candidates: List[str] = []
    if start_path:
        candidates.append(start_path)
    candidates.append(os.path.dirname(os.path.abspath(__file__)))
    if getattr(__import__("sys"), "frozen", False):
        import sys

        candidates.append(os.path.dirname(sys.executable))

    seen = set()
    for start in candidates:
        if not start:
            continue
        cur = os.path.abspath(start)
        for _ in range(12):
            if cur in seen:
                break
            seen.add(cur)
            if _looksLikeProjectRoot(cur):
                return cur
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
    return None


# ------------------------------------------------------------
# Function: resolveUpdateRepoRoot
# Purpose: Find project root for updates (.git preferred, not required).
# ------------------------------------------------------------
def resolveUpdateRepoRoot(project_root: Optional[str] = None) -> Optional[str]:
    # Prefer a real git checkout when present.
    root = resolveBackupRepoRoot(project_root)
    if root and os.path.isdir(os.path.join(root, ".git")) and _looksLikeProjectRoot(root):
        return root
    if project_root:
        found = findGitRepoRoot(project_root)
        if found and _looksLikeProjectRoot(found):
            return found
    # Zip-based updates work without .git — only need source + scripts.
    return findProjectRoot(project_root)


# ------------------------------------------------------------
# Function: _gitAvailable
# ------------------------------------------------------------
def _gitAvailable() -> bool:
    try:
        completed = subprocess.run(
            ["git", "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            **(
                {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
                if os.name == "nt"
                else {}
            ),
        )
        return completed.returncode == 0
    except Exception:
        return False


# ------------------------------------------------------------
# Function: _currentBranch
# ------------------------------------------------------------
def _currentBranch(repo_root: str) -> str:
    ok, out = _runGit(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=15)
    branch = (out or "").strip()
    if ok and branch and branch != "HEAD":
        return branch
    return PUBLIC_DEFAULT_BRANCH


# ------------------------------------------------------------
# Function: _defaultRemote
# ------------------------------------------------------------
def _defaultRemote(repo_root: str) -> str:
    ok, out = _runGit(repo_root, ["remote"], timeout=15)
    if not ok:
        return "origin"
    remotes = [line.strip() for line in (out or "").splitlines() if line.strip()]
    if "origin" in remotes:
        return "origin"
    return remotes[0] if remotes else "origin"


# ------------------------------------------------------------
# Function: ensurePublicOrigin
# Purpose: If origin is missing, add the public HTTPS remote (no auth).
# ------------------------------------------------------------
def ensurePublicOrigin(repo_root: str) -> Tuple[bool, str]:
    remote = _defaultRemote(repo_root)
    ok, url = _runGit(repo_root, ["remote", "get-url", remote], timeout=15)
    if ok and (url or "").strip():
        return True, remote

    ok, out = _runGit(
        repo_root,
        ["remote", "add", "origin", PUBLIC_REPO_HTTPS],
        timeout=15,
    )
    if ok:
        return True, "origin"
    # Race / already exists under another form
    ok2, _ = _runGit(
        repo_root,
        ["remote", "set-url", "origin", PUBLIC_REPO_HTTPS],
        timeout=15,
    )
    if ok2:
        return True, "origin"
    return False, out or "Could not configure origin"


def readSourceVersion(repo_root):
    """Read the on-disk manifest without importing or executing the checkout."""
    if not repo_root:
        return None
    try:
        return parseAppVersionFromText((Path(repo_root) / "app_version.py").read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError):
        return None


def fetchPublicAppVersionViaHttps(branch: str = PUBLIC_DEFAULT_BRANCH) -> Tuple[Optional[str], str]:
    # Both endpoints read the same branch. Never silently substitute a different branch.
    urls = (
        f"https://raw.githubusercontent.com/{PUBLIC_REPO}/{branch}/app_version.py",
        f"https://api.github.com/repos/{PUBLIC_REPO}/contents/app_version.py?ref={branch}",
    )
    errors = []
    for url in urls:
        request = urllib.request.Request(url, headers={
            "User-Agent": "Waypane-Updater", "Cache-Control": "no-cache",
            "Accept": "application/vnd.github.raw+json",
        })
        try:
            with urllib.request.urlopen(request, timeout=6) as response:
                version = parseAppVersionFromText(response.read(65536).decode("utf-8-sig"))
            if version:
                return version, branch
            errors.append("Missing or invalid APP_VERSION")
        except (OSError, ValueError) as exc:
            errors.append(str(exc))
    return None, " / ".join(dict.fromkeys(errors))


def versionStatus(running, source, remote):
    """Choose the newest usable path without conflating source and installed versions."""
    here = parseVersion(running)
    disk = parseVersion(source)
    online = parseVersion(remote)
    if not here:
        return "error", "The running version could not be read."
    if disk and disk > here and (not online or disk >= online):
        return "rebuild_available", "Newer source is ready on this computer."
    if online and online > here:
        return "update_available", "A newer version is available on GitHub."
    if not online:
        return "fetch_failed", "GitHub could not be checked."
    if here > online:
        if disk and here > disk:
            return "local_ahead", "This build is newer than both the local source and GitHub."
        return "local_ahead", "This build is newer than GitHub."
    if disk and disk < here:
        return "up_to_date", "This build matches GitHub. The local source is older."
    return "up_to_date", "All three versions match." if disk else "This build matches GitHub."


def checkRemoteAppVersion(
    local_version: str,
    project_root: Optional[str] = None,
    skip_version: str = "",
) -> Dict[str, Any]:
    root = resolveUpdateRepoRoot(project_root)
    source = readSourceVersion(root)
    remote, info = fetchPublicAppVersionViaHttps(PUBLIC_DEFAULT_BRANCH)
    status, message = versionStatus(local_version, source, remote)
    git_checkout = bool(root and (Path(root) / ".git").exists())
    has_git = git_checkout and bool(remote) and _gitAvailable()
    can_build = bool(root and os.name == "nt" and source
                     and (Path(root) / "scripts/rebuild_windows.py").is_file()
                     and (Path(root) / "Waypane.spec").is_file())
    newer_source = compareVersions(source, local_version) == 1
    blocked = ""
    if not root:
        blocked = "The project folder could not be found near this app."
    elif not source:
        blocked = "The local version could not be read from app_version.py."
    elif not can_build and (newer_source or status == "update_available"):
        blocked = "Automatic builds require the complete Windows project and its build tools."
    elif status == "update_available" and git_checkout:
        if not has_git or getWorkingTreeDirty(root) is not False:
            blocked = "GitHub updates require a clean Git checkout. Save your local work first."
        elif _currentBranch(root) != PUBLIC_DEFAULT_BRANCH:
            blocked = "Switch to the main branch before downloading an update."
    if skip_version and skip_version.strip() == remote and status == "update_available":
        status = "skipped"
    return {
        "status": status, "message": message,
        "local": local_version, "source_version": source or "", "remote": remote or "",
        "repo_root": root or "", "repository": PUBLIC_REPO, "branch": PUBLIC_DEFAULT_BRANCH,
        "checked_at": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z"),
        "remote_error": "" if remote else info, "blocked": blocked,
        "can_rebuild": can_build and newer_source,
        "can_update": can_build and status == "update_available" and not blocked,
        "can_publish": bool(has_git and remote and compareVersions(source, remote) == 1),
        "git_checkout": git_checkout,
    }


# ------------------------------------------------------------
# Function: getRemoteUrl
# Purpose: origin (or default remote) URL for display / credentials.
# ------------------------------------------------------------
def getRemoteUrl(repo_root: str) -> str:
    if not repo_root:
        return PUBLIC_REPO_HTTPS
    remote = _defaultRemote(repo_root)
    ok, url = _runGit(repo_root, ["remote", "get-url", remote], timeout=15)
    if ok and (url or "").strip():
        return (url or "").strip()
    profile = loadGitAccountProfile(repo_root) or {}
    saved = (profile.get("remoteUrl") or "").strip()
    return saved or PUBLIC_REPO_HTTPS


# ------------------------------------------------------------
# Function: getWorkingTreeDirty
# Purpose: True when git status --porcelain has any output.
#          None when git status itself failed (state unknown).
# ------------------------------------------------------------
def getWorkingTreeDirty(repo_root: str) -> Optional[bool]:
    ok, status = _runGit(repo_root, ["--no-optional-locks", "status", "--porcelain"], timeout=30)
    if not ok:
        return None
    return bool((status or "").strip())


# ------------------------------------------------------------
# Function: getPublishPreview
# Purpose: Facts for the publish confirmation dialog.
# ------------------------------------------------------------
def getPublishPreview(
    repo_root: str,
    local_version: str = "",
    remote_version: str = "",
) -> Dict[str, Any]:
    has_git = (
        bool(repo_root)
        and _gitAvailable()
        and os.path.isdir(os.path.join(repo_root, ".git"))
    )
    branch = _currentBranch(repo_root) if has_git else PUBLIC_DEFAULT_BRANCH
    remote_url = getRemoteUrl(repo_root) if has_git else PUBLIC_REPO_HTTPS
    dirty = getWorkingTreeDirty(repo_root) if has_git else False
    return {
        "repo_root": repo_root or "",
        "branch": branch,
        "remote_url": remote_url,
        "dirty": dirty,
        "local": local_version,
        "remote": remote_version,
        "can_publish": has_git,
    }


# ------------------------------------------------------------
# Function: _looksLikeAuthFailure
# Purpose: Detect push/fetch auth failures from git stderr text.
# ------------------------------------------------------------
def _looksLikeAuthFailure(text: str) -> bool:
    lower = (text or "").lower()
    needles = (
        "authentication failed",
        "could not read username",
        "invalid username or password",
        "403",
        "401",
        "support for password authentication was removed",
        "permission denied",
        "access denied",
        "fatal: could not read password",
        "repository not found",
    )
    return any(n in lower for n in needles)


# ------------------------------------------------------------
# Function: _looksLikeNonFastForward
# Purpose: Detect rejected non-force-safe pushes.
# ------------------------------------------------------------
def _looksLikeNonFastForward(text: str) -> bool:
    lower = (text or "").lower()
    return any(
        n in lower
        for n in (
            "non-fast-forward",
            "fetch first",
            "updates were rejected",
            "failed to push some refs",
            "[rejected]",
        )
    )


# ------------------------------------------------------------
# Function: publishLocalVersionToGitHub
# Purpose: Fetch, verify local APP_VERSION is still ahead, commit
#          if dirty, then normal (non-force) push. auth optional
#          dict with username + pat; falls back to saved credentials.
# Output: (ok, message). Third tuple slot auth_failed for UI retry.
# ------------------------------------------------------------
def publishLocalVersionToGitHub(
    repo_root: str,
    auth: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str, bool]:
    if not repo_root or not os.path.isdir(repo_root):
        return False, "Invalid project root.", False
    if not _gitAvailable():
        return False, "Git is not installed or not on PATH.", False
    if not os.path.isdir(os.path.join(repo_root, ".git")):
        return (
            False,
            "This folder is not a Git checkout (no .git). "
            "Publishing requires the source repository.",
            False,
        )

    local_version = readSourceVersion(repo_root)
    if not local_version:
        return False, "Cannot read the local source version. Publish aborted.", False
    ensurePublicOrigin(repo_root)
    remote = _defaultRemote(repo_root)
    branch = _currentBranch(repo_root)

    use_auth = auth if auth and auth.get("pat") else _loadSavedGitAuth(repo_root)
    auth_env = _authGitEnv(use_auth)

    # Prefer configuring remote URL when auth dialog supplied one.
    if auth and (auth.get("remote_url") or "").strip():
        url = (auth.get("remote_url") or "").strip()
        _runGit(repo_root, ["remote", "set-url", remote, url], timeout=15)

    fetch_cmd = ["fetch", remote, branch]
    ok, fetch_out = _runGit(repo_root, fetch_cmd, timeout=90, extra_env=auth_env)
    if not ok and not auth_env:
        # Anonymous fetch failed — retry with saved PAT if any.
        saved = _loadSavedGitAuth(repo_root)
        retry_env = _authGitEnv(saved)
        if retry_env:
            ok, fetch_out = _runGit(repo_root, fetch_cmd, timeout=90, extra_env=retry_env)
            if ok:
                use_auth = saved
    if not ok:
        auth_fail = _looksLikeAuthFailure(fetch_out)
        return (
            False,
            f"git fetch failed:\n{(fetch_out or 'Unknown error')[:500]}",
            auth_fail,
        )

    ok, remote_file = _runGit(
        repo_root,
        ["show", f"{remote}/{branch}:app_version.py"],
        timeout=30,
    )
    if ok:
        remote_version = parseAppVersionFromText(remote_file)
        if remote_version:
            cmp = compareVersions(local_version, remote_version)
            if cmp is not None and cmp <= 0:
                return (
                    False,
                    f"Local version v{local_version} is no longer ahead of "
                    f"GitHub v{remote_version}. Publish aborted.",
                    False,
                )

    dirty = getWorkingTreeDirty(repo_root)
    if dirty is None:
        return False, "Could not read git status. Publish aborted.", False
    if dirty:
        ok, add_out = _runGit(repo_root, ["add", "-A"], timeout=60)
        if not ok:
            return False, f"git add failed:\n{(add_out or '')[:400]}", False
        msg = f"release: v{local_version}"
        ok, commit_out = _runGit(repo_root, ["commit", "-m", msg], timeout=60)
        if not ok:
            # Nothing to commit after add is fine; other errors are not.
            lower = (commit_out or "").lower()
            if "nothing to commit" not in lower:
                return (
                    False,
                    f"git commit failed:\n{(commit_out or '')[:400]}",
                    False,
                )

    ok, push_out = runGitPushWithAuth(repo_root, auth=use_auth)
    if ok:
        return (
            True,
            f"Published v{local_version} to {remote}/{branch} "
            f"({getRemoteUrl(repo_root)}).",
            False,
        )

    if _looksLikeNonFastForward(push_out):
        return (
            False,
            "Push was rejected (non-fast-forward). "
            "Pull or merge remote changes first, then try again.\n"
            "This app never force-pushes.\n\n"
            f"{(push_out or '')[:400]}",
            False,
        )
    auth_fail = _looksLikeAuthFailure(push_out)
    return (
        False,
        f"git push failed:\n{(push_out or 'Unknown error')[:500]}",
        auth_fail,
    )


def launchUpdateAndRebuild(repo_root: str, *, mode="remote", expected_version="", running="") -> Tuple[bool, str]:
    """Run the project helper after confirmation. It waits for this process to exit."""
    if not repo_root or not os.path.isdir(repo_root):
        return False, "Invalid project root."
    if os.name != "nt":
        return False, "Windows builds only. Run git pull on a clean checkout, then restart."
    if mode not in ("remote", "local") or compareVersions(expected_version, running) != 1:
        return False, "No newer version was selected. Check again."
    if mode == "local" and readSourceVersion(repo_root) != expected_version:
        return False, "The local source changed. Check again before rebuilding."
    if mode == "remote" and (Path(repo_root) / ".git").exists() and getWorkingTreeDirty(repo_root) is not False:
        return False, "The working tree is no longer clean. Save your changes and check again."
    helper = Path(repo_root) / "scripts/rebuild_windows.py"
    if not helper.is_file():
        return False, f"Missing rebuild helper at {helper}"
    python = Path(repo_root) / ".venv/Scripts/python.exe"
    interpreter = [str(python)] if python.is_file() else ["py", "-3"]
    command = [*interpreter, "-E", str(helper), "--mode", mode, "--expected", expected_version,
               "--running", running, "--wait-pid", str(os.getpid()), "--restart"]
    env = os.environ.copy()
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    # PyInstaller's bundled DLLs and Qt plugin paths must not leak into the build interpreter.
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        import ctypes
        ctypes.windll.kernel32.SetDllDirectoryW(None)
        for name in ("QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH"):
            env.pop(name, None)
        env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep)
                                      if not p.lower().startswith(bundle.lower()))
    try:
        subprocess.Popen(command, cwd=repo_root, env=env, close_fds=True,
                         creationflags=subprocess.CREATE_NEW_CONSOLE)
        return True, ""
    except OSError as exc:
        return False, f"Could not start Python for the build. {exc}"
    finally:
        if bundle:
            ctypes.windll.kernel32.SetDllDirectoryW(bundle)

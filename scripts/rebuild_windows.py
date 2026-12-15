"""Build a Windows bundle from local sources or a user-approved GitHub update."""
from __future__ import annotations

import argparse
import ctypes
from datetime import datetime
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

from app_updater import (PUBLIC_DEFAULT_BRANCH, PUBLIC_REPO_HTTPS, compareVersions,
                         fetchPublicAppVersionViaHttps, getWorkingTreeDirty, parseAppVersionFromText,
                         readSourceVersion)
from scripts import build_signed_windows as signing


def wait_for_exit(pid):
    """Wait for this particular Waypane process. Never terminate another instance."""
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        if ctypes.get_last_error() == 87:  # already gone
            return
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if kernel.WaitForSingleObject(handle, 120000) != 0:
            raise RuntimeError("Waypane did not exit. Close it normally and try again.")
    finally:
        kernel.CloseHandle(handle)


def git_update(project, expected):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=project, text=True, encoding="utf8",
                                       env=dict(os.environ, GIT_TERMINAL_PROMPT="0")).strip()

    def require_clean_main():
        if git("branch", "--show-current") != PUBLIC_DEFAULT_BRANCH or getWorkingTreeDirty(project) is not False:
            raise RuntimeError("Update stopped. The main branch must be checked out and clean.")

    require_clean_main()
    git("fetch", "--no-tags", PUBLIC_REPO_HTTPS, PUBLIC_DEFAULT_BRANCH)
    commit = git("rev-parse", "FETCH_HEAD")
    if parseAppVersionFromText(git("show", f"{commit}:app_version.py")) != expected:
        raise RuntimeError("GitHub changed during the update. Check again.")
    require_clean_main()
    git("merge", "--ff-only", commit)
    if git("rev-parse", "HEAD") != commit:
        raise RuntimeError("Local history differs from GitHub. No build was installed.")


def zip_update(project, staging, expected):
    """Download separately so a failed or stale download never overlays the project."""
    download = staging / "download"
    download.mkdir()
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                    "-File", str(project / "scripts/download-public-update.ps1"),
                    "-ProjectRoot", str(download), "-Branch", PUBLIC_DEFAULT_BRANCH], check=True)
    if readSourceVersion(download) != expected:
        raise RuntimeError("Downloaded version changed. Check again.")
    backup = project / "dist" / ("source-backup-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    backup.mkdir(parents=True)
    print(f"Backing up replaced source files to {backup}", flush=True)
    files = [p.relative_to(download) for p in download.rglob("*") if p.is_file()]
    for rel in files:
        target = project / rel
        if not target.resolve().is_relative_to(project) or target.is_symlink():
            raise RuntimeError(f"Cannot safely replace {rel}")
        if target.exists():
            (backup / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, backup / rel)
    for rel in files:
        target = project / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(download / rel, target)


def verify(bundle, expected):
    exe = bundle / "Waypane.exe"
    if not exe.is_file() or not (bundle / "_internal/PyQt5/Qt5/plugins/platforms/qwindows.dll").is_file():
        raise RuntimeError("The build is incomplete. The executable or Qt Windows plugin is missing.")
    print(f"Verifying {exe} (v{expected})", flush=True)
    subprocess.run([str(exe), "--verify-build", expected], cwd=bundle, timeout=45, check=True,
                   env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1", QT_QPA_PLATFORM="windows"))


def install_verified(bundle, destination, expected, restart=False):
    """Swap complete folders. Keep a restorable copy and never merge locked files."""
    verify(bundle, expected)
    destination.parent.mkdir(parents=True, exist_ok=True)
    backup = destination.with_name("Waypane.rollback")
    previous = destination.exists()
    if previous:
        if backup.exists():
            # Never discard an existing recovery copy if the current destination is locked.
            backup = backup.with_name("Waypane.rollback-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
        destination.rename(backup)
    installed = False
    try:
        bundle.rename(destination)
        installed = True
        verify(destination, expected)
        if restart:
            subprocess.Popen([str(destination / "Waypane.exe")], cwd=destination,
                             env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"))
    except BaseException:
        if installed:
            destination.rename(bundle)
        if previous:
            backup.rename(destination)
        raise
    if previous:
        print(f"Previous build kept at {backup}", flush=True)


def stage_bundle(project, staging, expected):
    destination = project / "dist/Waypane"
    command = None
    python = Path(sys.executable)
    if (project / ".waypane-signing.json").exists():
        command = signing.signing_command(project)
        python = signing.qt_build_python(staging / "qt", command)
    elif (destination / ".waypane-signed").exists() or destination.with_name("Waypane.previous").exists():
        raise RuntimeError("Restore the signing configuration before replacing a signed installation.")
    subprocess.run([str(python), "-E", "-m", "PyInstaller", "--noconfirm", "--log-level", "WARN",
                    "--distpath", str(staging / "dist"), "--workpath", str(staging / "work"),
                    "Waypane.spec"], cwd=project, check=True)
    bundle = staging / "dist/Waypane"
    if command:
        signing.sign_bundle(bundle, command)
        (bundle / ".waypane-signed").touch()
    if readSourceVersion(project) != expected:
        raise RuntimeError("Source version changed during the build. Check again.")
    return bundle


def rebuild(project, mode, expected, running, restart=False):
    import msvcrt

    if running and compareVersions(expected, running) != 1:
        raise RuntimeError("The selected version is not newer than the running build.")
    staging_root = project / "dist_build"
    staging_root.mkdir(exist_ok=True)
    with (staging_root / ".lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        with tempfile.TemporaryDirectory(dir=staging_root, prefix="update-", ignore_cleanup_errors=True) as work:
            staging = Path(work)
            source = readSourceVersion(project)
            if mode == "remote":
                if compareVersions(expected, source) != 1:
                    raise RuntimeError("The local source changed. Check for updates again.")
                if (project / ".git").exists():
                    git_update(project, expected)
                else:
                    zip_update(project, staging, expected)
                subprocess.run([sys.executable, "-m", "pip", "install", "-r", "requirements.txt"],
                               cwd=project, check=True)
            if readSourceVersion(project) != expected:
                raise RuntimeError("The source does not match the requested version. Check again.")
            print(f"Building Waypane v{expected} from {project}", flush=True)
            bundle = stage_bundle(project, staging, expected)
            install_verified(bundle, project / "dist/Waypane", expected, restart)
    print(f"Installed and verified Waypane v{expected}.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["local", "remote"], default="local")
    parser.add_argument("--expected")
    parser.add_argument("--running")
    parser.add_argument("--wait-pid", type=int)
    parser.add_argument("--restart", action="store_true")
    args = parser.parse_args()
    try:
        if args.wait_pid:
            wait_for_exit(args.wait_pid)
        if not args.expected and args.mode == "remote":
            args.expected, detail = fetchPublicAppVersionViaHttps()
            if not args.expected:
                raise RuntimeError(f"Could not read the GitHub version. {detail}")
        if not args.expected:
            args.expected = readSourceVersion(PROJECT)
        if not args.expected:
            raise RuntimeError("Local source version unavailable.")
        rebuild(PROJECT, args.mode, args.expected, args.running, args.restart)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"\nWaypane build failed. {exc}", file=sys.stderr)
        if args.restart and sys.stdin.isatty():
            input("Press Enter to close.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

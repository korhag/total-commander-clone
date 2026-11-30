"""Build, sign, and install the Windows onedir bundle."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


SIGNATURES_COMMAND = """
$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $PSHOME 'Modules/Microsoft.PowerShell.Security/Microsoft.PowerShell.Security.psd1')
$paths = ConvertFrom-Json -InputObject ($input | Out-String)
$signatures = foreach ($path in $paths) {
    $signature = Get-AuthenticodeSignature -LiteralPath $path
    @{
        status = [string]$signature.Status
        type = [string]$signature.SignatureType
        timestamped = ($null -ne $signature.TimeStamperCertificate)
    }
}
ConvertTo-Json -InputObject @($signatures) -Compress
"""


def signing_command(project: Path) -> list[str]:
    config = json.loads((project / ".waypane-signing.json").read_text(encoding="utf-8-sig"))
    if not isinstance(config, dict) or not all(isinstance(value, str) for value in config.values()):
        raise ValueError(".waypane-signing.json must be an object with string values.")

    tool = config.get("signTool") or shutil.which("signtool.exe")
    if not tool or not (project / tool).is_file():
        raise ValueError("SignTool is required. Set signTool in .waypane-signing.json or add it to PATH.")

    thumbprint = config.get("certificateThumbprint")
    dlib = config.get("artifactDlib")
    metadata = config.get("artifactMetadata")
    if thumbprint and not (dlib or metadata):
        if not re.fullmatch(r"[0-9a-fA-F]{40}", thumbprint):
            raise ValueError("certificateThumbprint must contain 40 hexadecimal digits.")
        identity = ["/sha1", thumbprint]
        timestamp = "http://timestamp.digicert.com"
    elif dlib and metadata and not thumbprint:
        dlib_path, metadata_path = project / dlib, project / metadata
        if not dlib_path.is_file() or not metadata_path.is_file():
            raise ValueError("artifactDlib and artifactMetadata must point to existing files.")
        identity = ["/dlib", str(dlib_path), "/dmdf", str(metadata_path)]
        timestamp = "http://timestamp.acs.microsoft.com/"
    else:
        raise ValueError("Configure certificateThumbprint or both artifactDlib and artifactMetadata.")

    return [str(project / tool), "sign", "/fd", "SHA256", "/tr",
            config.get("timestampUrl") or timestamp, "/td", "SHA256", *identity]


def get_signatures(files: list[Path]) -> list[dict]:
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-Command", SIGNATURES_COMMAND],
        input=json.dumps([str(file) for file in files]),
        text=True, errors="replace", capture_output=True,
    )
    if result.returncode:
        raise ValueError(f"Windows could not inspect bundle signatures. {result.stderr.strip()}")
    signatures = json.loads(result.stdout)
    if len(signatures) != len(files):
        raise ValueError("Windows did not return a signature result for every native file.")
    return signatures


def sign_files(files: list[Path], root: Path, command: list[str]) -> None:
    unsigned = set()
    for file, signature in zip(files, get_signatures(files)):
        if signature["status"] == "Valid" and signature["type"] == "Authenticode":
            continue
        if signature["status"] != "NotSigned":
            raise ValueError(f"Existing signature on {file.relative_to(root)} is not a valid embedded signature "
                             f"({signature['status']}, {signature['type']}).")
        unsigned.add(file)

    for file in files:
        if file in unsigned:
            subprocess.run([*command, str(file)], check=True)

    for file, signature in zip(files, get_signatures(files)):
        if signature["status"] != "Valid" or signature["type"] != "Authenticode":
            raise ValueError(f"Signature verification failed for {file.relative_to(root)} "
                             f"({signature['status']}, {signature['type']}).")
        if file in unsigned and not signature["timestamped"]:
            raise ValueError(f"Missing trusted timestamp on {file.relative_to(root)}.")
    print(f"[INFO] Verified {len(files)} native files ({len(unsigned)} newly signed).", flush=True)


def sign_bundle(bundle: Path, command: list[str]) -> None:
    if not (bundle / "Waypane.exe").is_file() or not (bundle / "_internal").is_dir():
        raise ValueError(f"PyInstaller did not produce the expected Waypane bundle at {bundle}.")
    files = sorted(file for file in bundle.rglob("*")
                   if file.suffix.lower() in {".exe", ".dll", ".pyd"} and file.is_file())
    sign_files(files, bundle, command)


def qt_build_python(directory: Path, command: list[str]) -> Path:
    # PyInstaller imports Qt to discover plugins. SAC can block the unsigned wheel at this step.
    probe = ["-E", "-c", "from PyQt5 import QtCore, QtGui, QtWidgets"]
    if subprocess.run([sys.executable, *probe], capture_output=True).returncode == 0:
        return Path(sys.executable)

    spec = importlib.util.find_spec("PyQt5")
    if spec is None or spec.origin is None:
        raise ValueError("PyQt5 is missing from the build environment.")
    print("[INFO] Preparing a signed copy of PyQt5 for PyInstaller's plugin discovery.", flush=True)
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(directory)], check=True)
    packages = directory / "Lib/site-packages"
    dependencies = [path for path in sys.path if Path(path).name.lower() == "site-packages"]
    # Keep the copied Qt in the build interpreter's site-packages so PyInstaller preserves its DLL layout.
    # Reuse the other packages from the project's installed Python environment.
    (packages / "waypane-build.pth").write_text(f"import sys; sys.path.extend({ascii(dependencies)})\n", encoding="ascii")
    qt_package = packages / "PyQt5"
    shutil.copytree(Path(spec.origin).parent, qt_package, ignore=shutil.ignore_patterns("__pycache__"))
    bindings = {"sip", "QtCore", "QtGui", "QtWidgets"}
    files = [file for file in qt_package.glob("*.pyd") if file.name.split(".", 1)[0] in bindings]
    libraries = {"Qt5Core.dll", "Qt5Gui.dll", "Qt5Widgets.dll"}
    files.extend(file for file in qt_package.rglob("*.dll") if file.name in libraries)
    sign_files(sorted(files), qt_package, command)

    python = directory / "Scripts/python.exe"
    subprocess.run([str(python), *probe], check=True)
    return python


def recover_previous(destination: Path) -> Path:
    previous = destination.with_name("Waypane.previous")
    if previous.exists() and not destination.exists():
        previous.rename(destination)
    return previous


def promote_bundle(bundle: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    previous = recover_previous(destination)
    if previous.exists():
        shutil.rmtree(previous)
    if destination.exists():
        destination.rename(previous)
    try:
        bundle.rename(destination)
    except OSError:
        # Both moves stay on the same volume. Restore the whole previous bundle on failure.
        try:
            recover_previous(destination)
        except OSError as error:
            print(f"[ERROR] Could not restore the previous build at {previous}: {error}", file=sys.stderr)
        raise
    if previous.exists():
        try:
            shutil.rmtree(previous)
        except OSError as error:
            print(f"[WARN] Previous build remains at {previous}: {error}", file=sys.stderr)


def build_signed(project: Path) -> None:
    import msvcrt

    staging = project / "dist_build_signed"
    staging.mkdir(exist_ok=True)
    with (staging / ".lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise ValueError("Could not lock the signing workspace. Close any other signing build and retry.") from error

        destination = project / "dist/Waypane"
        recover_previous(destination)
        command = signing_command(project)
        staged_dist = staging / "dist"
        bundle = staged_dist / "Waypane"
        with tempfile.TemporaryDirectory(dir=staging, prefix="qt-") as qt_directory:
            python = qt_build_python(Path(qt_directory), command)
            subprocess.run(
                [str(python), "-E", "-m", "PyInstaller", "--noconfirm", "--clean",
                 "--distpath", str(staged_dist), "--workpath", str(staging / "work"), "Waypane.spec"],
                cwd=project, check=True,
            )
        if not (bundle / "_internal/PyQt5/Qt5/plugins/platforms/qwindows.dll").is_file():
            raise ValueError("PyInstaller did not bundle the Qt Windows platform plugin (qwindows.dll).")
        sign_bundle(bundle, command)
        (bundle / ".waypane-signed").touch()
        try:
            promote_bundle(bundle, destination)
        except OSError as error:
            raise ValueError(f"Could not install the verified build from {bundle}. "
                             f"Close Waypane and any windows using the installed folder and retry. {error}") from error
        print(f"[INFO] Signed build complete. Output: {destination / 'Waypane.exe'}")


if __name__ == "__main__":
    try:
        build_signed(Path(__file__).resolve().parent.parent)
    except subprocess.CalledProcessError as error:
        print(f"[ERROR] {Path(error.cmd[0]).name} failed with exit code {error.returncode}. "
              "See the command output above.", file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError) as error:
        print(f"[ERROR] {error}", file=sys.stderr)
        sys.exit(1)

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux installer")
class LinuxInstallerTests(unittest.TestCase):
    def test_reinstall_after_rename(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            old = base / "old"
            root = base / "waypane"
            scripts = old / "scripts"
            scripts.mkdir(parents=True)
            shutil.copy(Path(__file__).resolve().parents[1] / "scripts/install_linux.sh", scripts)
            (old / "requirements.txt").write_text("pip\n")
            subprocess.run([sys.executable, "-m", "venv", old / ".venv"], check=True)
            # Keep the installer offline and prevent system package installation.
            sevenzip = scripts / "7z"
            sevenzip.write_text("#!/bin/sh\nexit 0\n")
            sevenzip.chmod(0o755)
            old.rename(root)
            env = dict(os.environ, HOME=str(base), XDG_DATA_HOME=str(base),
                       PIP_NO_INDEX="1", PIP_CONFIG_FILE=os.devnull,
                       PATH=f"{root}/scripts:{os.environ['PATH']}")
            subprocess.run(["bash", "install_linux.sh"], cwd=root / "scripts",
                           env=env, check=True, stdout=subprocess.PIPE)
            entry = (base / "applications/waypane.desktop").read_text().splitlines()
            self.assertIn(f'Exec="{root}/scripts/run.sh"', entry)
            self.assertIn(f"Path={root}", entry)
            self.assertIn(f"Icon={root}/file-explorer.ico", entry)

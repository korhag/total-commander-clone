"""Exercise Windows release signing and promotion without a production credential."""

from pathlib import Path
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from scripts import build_signed_windows as signing


def signature(status, kind="Authenticode", timestamped=True):
    return {"status": status, "type": kind, "timestamped": timestamped}


class TestBundleSigning(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.bundle = Path(temp.name) / "staged build"
        self.internal = self.bundle / "_internal"
        self.internal.mkdir(parents=True)
        self.exe = self.bundle / "Waypane.exe"
        self.exe.write_bytes(b"launcher")
        self.command = ["publisher tool.exe", "sign", "--profile", "release profile"]

    def test_signs_unsigned_native_files_and_preserves_vendor_signature(self):
        plugin = self.internal / "PyQt5" / "QtCore.pyd"
        plugin.parent.mkdir()
        plugin.write_bytes(b"module")
        vendor = self.internal / "Qt5Core.dll"
        vendor.write_bytes(b"signed by vendor")
        archive_helper = self.internal / "7zip" / "7z.dll"
        archive_helper.parent.mkdir()
        archive_helper.write_bytes(b"archive library")
        (self.internal / "base_library.zip").write_bytes(b"archive")
        unsigned = {self.exe, plugin, archive_helper}
        signed = set()
        inspected = []

        def inspect(paths):
            inspected.append(set(paths))
            return [
                signature("NotSigned", "None", False)
                if path in unsigned - signed else signature("Valid")
                for path in paths
            ]

        def sign(args, *, check):
            self.assertTrue(check)
            self.assertEqual(args[:-1], self.command)
            target = Path(args[-1])
            self.assertIn(target, unsigned - signed)
            signed.add(target)

        with mock.patch.object(signing, "get_signatures", side_effect=inspect), \
             mock.patch.object(signing.subprocess, "run", side_effect=sign):
            signing.sign_bundle(self.bundle, self.command)

        self.assertEqual(signed, unsigned)
        self.assertEqual(inspected[0], {vendor, *unsigned})
        self.assertTrue(unsigned.issubset(inspected[-1]))
        self.assertEqual(vendor.read_bytes(), b"signed by vendor")

    def test_rejects_damaged_existing_signature(self):
        with mock.patch.object(signing, "get_signatures", return_value=[signature("HashMismatch")]), \
             mock.patch.object(signing.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "Waypane[.]exe.*HashMismatch"):
                signing.sign_bundle(self.bundle, self.command)
        run.assert_not_called()

    def test_requires_embedded_timestamped_signature_after_signer_succeeds(self):
        for result, message in [
            (signature("Valid", timestamped=False), "timestamp.*Waypane[.]exe"),
            (signature("Valid", "Catalog"), "Waypane[.]exe.*Catalog"),
        ]:
            with self.subTest(result=result):
                audit_results = [[signature("NotSigned", "None", False)], [result]]
                with mock.patch.object(signing, "get_signatures", side_effect=audit_results), \
                     mock.patch.object(signing.subprocess, "run"):
                    with self.assertRaisesRegex(ValueError, message):
                        signing.sign_bundle(self.bundle, self.command)

    def test_signer_failure_propagates(self):
        with mock.patch.object(signing, "get_signatures", return_value=[signature("NotSigned", "None", False)]), \
             mock.patch.object(signing.subprocess, "run", side_effect=subprocess.CalledProcessError(1, self.command)):
            with self.assertRaises(subprocess.CalledProcessError):
                signing.sign_bundle(self.bundle, self.command)


class TestBundlePromotion(unittest.TestCase):
    def test_retries_after_interruption_with_only_previous_build_present(self):
        with tempfile.TemporaryDirectory() as root:
            destination = Path(root) / "dist" / "Waypane"
            previous = destination.with_name("Waypane.previous")
            previous.mkdir(parents=True)
            (previous / "obsolete.dll").write_bytes(b"previous build")
            bundle = Path(root) / "stage" / "Waypane"
            bundle.mkdir(parents=True)
            (bundle / "Waypane.exe").write_bytes(b"new release")

            signing.recover_previous(destination)
            self.assertTrue((destination / "obsolete.dll").is_file())
            signing.promote_bundle(bundle, destination)

            self.assertEqual((destination / "Waypane.exe").read_bytes(), b"new release")
            self.assertFalse((destination / "obsolete.dll").exists())
            self.assertFalse(bundle.exists())
            self.assertFalse(previous.exists())

    def test_failed_swap_restores_previous_installation(self):
        with tempfile.TemporaryDirectory() as root:
            destination = Path(root) / "dist" / "Waypane"
            destination.mkdir(parents=True)
            (destination / "Waypane.exe").write_bytes(b"prior release")
            bundle = Path(root) / "stage" / "Waypane"
            bundle.mkdir(parents=True)
            (bundle / "Waypane.exe").write_bytes(b"new release")
            rename = Path.rename

            def fail_new_release(path, target):
                if path == bundle and target == destination:
                    raise PermissionError("destination locked")
                return rename(path, target)

            with mock.patch.object(Path, "rename", fail_new_release):
                with self.assertRaises(PermissionError):
                    signing.promote_bundle(bundle, destination)

            self.assertEqual((destination / "Waypane.exe").read_bytes(), b"prior release")
            self.assertEqual((bundle / "Waypane.exe").read_bytes(), b"new release")
            self.assertFalse(destination.with_name("Waypane.previous").exists())


class TestQtBuildPython(unittest.TestCase):
    def test_blocked_import_uses_signed_copy_for_pyinstaller(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "installed" / "PyQt5"
            source.mkdir(parents=True)
            contents = ["__init__.py", "sip.cp312-win_amd64.pyd", "QtCore.pyd",
                        "QtGui.pyd", "QtWidgets.pyd", "QtMultimedia.pyd"]
            for name in contents:
                (source / name).write_bytes(b"original")
            staging = Path(root) / "staging"
            packages = staging / "Lib/site-packages"
            packages.mkdir(parents=True)

            def sign(files, package, command):
                self.assertEqual({file.name for file in files}, set(contents[1:5]))
                self.assertEqual(package, packages / "PyQt5")
                self.assertEqual(command, ["signtool.exe"])
                for file in files:
                    file.write_bytes(b"signed copy")

            spec = SimpleNamespace(origin=str(source / "__init__.py"))
            with mock.patch.object(signing.importlib.util, "find_spec", return_value=spec), \
                 mock.patch.object(signing.subprocess, "run", side_effect=[SimpleNamespace(returncode=1), None, None]) as run, \
                 mock.patch.object(signing, "sign_files", side_effect=sign):
                python = signing.qt_build_python(staging, ["signtool.exe"])

            self.assertEqual(python, staging / "Scripts/python.exe")
            self.assertEqual(run.call_args.args[0][0], str(python))
            self.assertTrue((packages / "waypane-build.pth").is_file())
            self.assertEqual((source / "QtCore.pyd").read_bytes(), b"original")
            self.assertEqual((packages / "PyQt5/QtCore.pyd").read_bytes(), b"signed copy")

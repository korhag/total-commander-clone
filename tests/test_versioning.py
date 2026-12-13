"""Check the version and release history used by Waypane's update tools."""

import re
import unittest
from datetime import date
from pathlib import Path

from app_version import APP_VERSION


CHANGELOG = Path(__file__).resolve().parents[1] / "CHANGELOG.md"
RELEASE = re.compile(r"\[(\d+\.\d+\.\d+)\] - (\d{4}-\d{2}-\d{2})")


class TestVersioning(unittest.TestCase):
    def test_release_history(self):
        sections = re.split(r"^## ", CHANGELOG.read_text(encoding="utf-8"), flags=re.M)
        self.assertGreaterEqual(len(sections), 3, "Expected Unreleased and at least one release")
        self.assertEqual(sections[1].partition("\n")[0], "[Unreleased]")

        previous = None
        for section in sections[2:]:
            heading, _, notes = section.partition("\n")
            match = RELEASE.fullmatch(heading)
            self.assertIsNotNone(match, f"Expected ## [x.y.z] - YYYY-MM-DD, got {heading!r}")
            version, released = match.groups()
            date.fromisoformat(released)
            number = tuple(map(int, version.split(".")))
            if previous is None:
                self.assertEqual(version, APP_VERSION, "Latest release must match APP_VERSION")
                bullets = [line[2:].strip() for line in notes.splitlines() if line.startswith("- ")]
                self.assertTrue(
                    any(len(re.findall(r"[A-Za-z]+", bullet)) >= 2 for bullet in bullets),
                    f"Add a descriptive release note for {version}",
                )
            else:
                self.assertLess(number, previous, f"Duplicate or out-of-order release {version}")
            previous = number

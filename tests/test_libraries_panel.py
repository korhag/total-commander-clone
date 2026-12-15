"""
The libraries sidebar filters the active library as you type.
"""

import unittest

from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QLineEdit, QCheckBox

from libraries_panel import LibrariesPanel


_APP = QApplication.instance() or QApplication([])


def _folder(name, relative, values):
    return {
        "display_name": name,
        "library_id": "lib",
        "library_name": "Work",
        "root_id": "root",
        "root_name": "PARA",
        "relative_path": relative,
        "resolved_path": "/tmp/" + name,
        "is_available": True,
        "fields": [
            {"id": field_id, "name": label, "values": field_values}
            for field_id, label, field_values in (
                ("c", "Customer", values.get("c", [])),
                ("s", "Status", values.get("s", [])),
            )
            if field_values
        ],
        "field_map": values,
        "note": "",
    }


# ------------------------------------------------------------
# Class: TestLibrariesPanel
# Purpose: A typed value narrows the matching folders immediately.
# ------------------------------------------------------------
class TestLibrariesPanel(unittest.TestCase):

    def _panel(self):
        panel = LibrariesPanel()
        self.addCleanup(panel.close)
        panel.resize(360, 840)
        panel.show()
        offline = _folder("First", "First", {"c": ["Acme"], "s": ["Open"]})
        offline.update(is_available=False, resolved_path="")
        panel.setData(
            [{"id": "lib", "name": "Work", "roots": [{"id": "r"}]}],
            [offline, _folder("Second", "Second", {"c": ["Acme Ltd"], "s": ["Open"]}),
             _folder("Third", "Third", {"c": ["Beta"], "s": ["Closed"]})],
            [{"id": "c", "name": "Customer"}, {"id": "s", "name": "Status"}],
            {"c": ["Acme", "Acme Ltd", "Beta"], "s": ["Open", "Closed"]},
            "lib", {"c": {"acme": 1, "acme ltd": 1, "beta": 1}, "s": {"open": 2, "closed": 1}})
        QTest.qWait(10)
        return panel

    def test_exact_checks_counts_and_combined_filters(self):
        p = self._panel()
        c, s = p._rows
        self.assertEqual(p._results_label.text(), "Work · All saved folders (3)")
        self.assertIn("1 offline", p._offline.text())
        self.assertTrue(c._body.isVisible())
        self.assertFalse(s._body.isVisible())
        first, _, beta = c.findChildren(QCheckBox)
        self.assertIn("1 saved folder", first.toolTip())
        QTest.mouseClick(first, Qt.LeftButton)
        self.assertEqual(p._results_label.text(), "Work · 1 of 3 folders")
        self.assertIn("First", p._results_list.item(0).text())
        beta.click()
        self.assertEqual(p._results_list.count(), 2)
        s._toggle.click()
        s.findChildren(QCheckBox)[1].click()
        self.assertEqual(p._results_list.count(), 1)
        self.assertIn("Third", p._results_list.item(0).text())
        self.assertTrue(p._offline.isHidden())
        c._toggle.click()
        self.assertEqual(p._terms.count(), 3)
        p._dropTerm(p._terms.item(1))
        self.assertEqual(p._results_list.count(), 0)
        p._clearAll()
        self.assertEqual(p._results_list.count(), 3)
        self.assertFalse(c.checkedValues())

    def test_searching_choices_and_explicit_contains(self):
        p = self._panel()
        customer = p._rows[0]
        QTest.keyClicks(customer._edit, "acm")
        QTest.qWait(10)
        self.assertEqual(p._results_list.count(), 3)
        self.assertEqual(len([c for c in customer.findChildren(QCheckBox) if c.isVisible()]), 2)
        customer._contains.click()
        self.assertEqual(p._results_list.count(), 2)
        self.assertIn("contains acm", p._terms.item(0).text())
        customer._toggle.click()
        p._query.setText("second")
        self.assertEqual(p._results_list.count(), 1)
        p._field_search.setText("status")
        self.assertTrue(p._summary.isVisible())
        p._clearAll()
        self.assertEqual(p._results_list.count(), 3)

    def test_typing_filters_matching_folders(self):
        panel = LibrariesPanel()
        panel.resize(360, 720)
        panel.show()
        QTest.qWait(0)
        panel.setData(
            [{
                "id": "lib",
                "name": "Work",
                "roots": [{
                    "id": "root",
                    "name": "PARA",
                    "path": "/tmp/PARA",
                    "is_available": True,
                }],
            }],
            [
                _folder("Workshop", "02-Areas/Workshop", {"c": ["Acme Ltd"], "s": ["Open"]}),
                _folder("Other", "Other", {"c": ["Beta"], "s": ["Closed"]}),
            ],
            [{"id": "c", "name": "Customer"}, {"id": "s", "name": "Status"}],
            {},
            "lib",
        )
        QTest.qWait(0)
        self.assertEqual(panel._results_list.count(), 2)

        customer = panel.findChild(QLineEdit, "fieldFilterEdit:c")
        customer.setFocus()
        QTest.keyClicks(customer, "acm")
        QTest.qWait(0)
        self.assertEqual(panel._results_list.count(), 1)
        self.assertIn("Workshop", panel._results_list.item(0).text())
        self.assertIn("PARA / 02-Areas/Workshop", panel._results_list.item(0).text())

        status = panel.findChild(QLineEdit, "fieldFilterEdit:s")
        status.setFocus()
        QTest.keyClicks(status, "closed")
        QTest.qWait(0)
        self.assertEqual(panel._results_list.count(), 0)

        customer.setText("")
        customer.textEdited.emit("")
        QTest.qWait(0)
        self.assertEqual(panel._results_list.count(), 1)
        self.assertIn("Other", panel._results_list.item(0).text())

        panel.close()
        panel.deleteLater()


if __name__ == "__main__":
    unittest.main()

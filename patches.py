"""Minimal, version-bound application edits. No original module is redistributed."""

import ast
import difflib
from pathlib import Path
import shutil
from abl_bridge.core import atom, check, digest, UI

EXPECTED = {
    "bootstrap.py": "29d33df95d96b35d2215c188565ada1346b20cdd5d639555a76afc85e8dfc979",
    "ui_add_books.py": "bad641027e295e544d81244e876e3fe839d1a798fb3322e3244ea9d4605e83e1",
    "ui_added_books_tab.py": "6e155ac9158a2512c4e2515c6635d61e446e67266871a10d952e1d5767aded2d",
    "catalog_guard.py": "92519d3a29da4e6df0b6e07652a13c2868283ff106041439b81e628f48e0df2a",
    "shamela_sync.py": "949190adce4213c84a97bfc0e7941945a4905526e3d6ae765f887bcab24d0320",
}
EDITS = {
    "bootstrap.py": (
        "            QTimer.singleShot(1500, shamela_sync.reconcile_indexed_books_on_startup)",
        """            QTimer.singleShot(1500, shamela_sync.reconcile_indexed_books_on_startup)
            from shamela_ext.abl_bridge.ui import start_index
            QTimer.singleShot(2400, lambda: start_index(self))""",
    ),
    "ui_add_books.py": (
        "        self.tabs.currentChanged.connect(self._refresh_hw_banner)",
        """        from shamela_ext.abl_bridge.ui import Library
        self.tabs.addTab(Library(self), "كتب أهل البيت")
        self.tabs.currentChanged.connect(self._refresh_hw_banner)""",
    ),
    "ui_added_books_tab.py": (
        '            "WHERE book_id >= ? OR meta_data LIKE ? "',
        '''            "WHERE (book_id >= ? OR meta_data LIKE ?) "
            "AND COALESCE(meta_data,'') NOT LIKE '%\\\"abl2s\\\":%' "''',
    ),
}


def prepare(ui, dst):
    for n, h in EXPECTED.items():
        check(digest(ui / n) == h, "الإصدار المحلي مختلف " + str(ui / n))
    check(not (ui / "abl_bridge").exists(), "الإضافة مثبتة مسبقاً")
    shutil.copytree(ui, dst)
    changes = []
    for file, (from_, to) in EDITS.items():
        path = dst / file
        raw = path.read_bytes()
        old = raw.decode("utf-8")
        nl = "\r\n" if "\r\n" in old else "\n"
        check(old.count(from_) == 1, file)
        new = old.replace(from_, to.replace("\n", nl))
        ast.parse(new, feature_version=(3, 7))
        atom(path, new)
        changes.extend(
            difflib.unified_diff(
                old.splitlines(True),
                new.splitlines(True),
                "a/shamela_ext/" + file,
                "b/shamela_ext/" + file,
                n=0,
            )
        )
    for path in sorted(Path(__file__).parent.joinpath("abl_bridge").glob("*.py")):
        src = path.read_text(encoding="utf8")
        ast.parse(src, feature_version=(3, 7))
        atom(dst / "abl_bridge" / path.name, src)
    return "".join(changes)

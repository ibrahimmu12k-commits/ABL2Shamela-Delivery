"""Add one page to the existing add-books dialog. No palette or menu changes."""

import json
import subprocess
import traceback
import uuid
from pathlib import Path
from qtpy import QtCore as C, QtWidgets as W
from shamela_ext import shamela_sync
from .core import atom, conn, read, save, check, HOME
from .export import export
from .model import details
from . import native


def root():
    return Path(shamela_sync.get_shamela_home()) / "database"


class Task(C.QThread):
    progress = C.Signal(int, int)

    def __init__(self, fn, parent):
        super(Task, self).__init__(parent)
        self.fn = fn
        self.error = None
        self.result = None

    def run(self):
        try:
            self.result = self.fn(self.progress.emit, self.isInterruptionRequested)
        except Exception:
            self.error = traceback.format_exc()
            atom(root() / "abl/last_error.log", self.error)


class Wait(W.QProgressDialog):
    def closeEvent(self, event):
        if self.worker.isRunning():
            self.worker.requestInterruption()
            event.ignore()
        else:
            super(Wait, self).closeEvent(event)

    def reject(self):
        if self.worker.isRunning():
            self.worker.requestInterruption()
        else:
            super(Wait, self).reject()


def start_index(parent):
    path = root() / "abl/index.json"
    if not path.exists() or read(path)["complete"]:
        return
    import engine

    def job(progress, stop):
        with shamela_sync._SYNC_LOCK:
            native.build(root(), engine, progress, stop)
        return read(path)["complete"]

    dlg = Wait("تجهيز فهرس المكتبة. انتظر حتى ينتهي العمل…", None, 0, 0, parent)
    dlg.setWindowTitle("فهرسة الكتب")
    dlg.setWindowModality(C.Qt.ApplicationModal)
    dlg.setAutoClose(False)
    dlg.setAutoReset(False)
    dlg.setMinimumDuration(0)
    worker = Task(job, dlg)
    dlg.worker = worker
    parent._abl_index = dlg

    def update(n, total):
        dlg.setRange(0, total)
        dlg.setValue(n)
        dlg.setLabelText("الفهرسة {} / {}".format(n, total))

    def done():
        dlg.hide()
        if worker.error:
            W.QMessageBox.critical(parent, "توقفت الفهرسة", worker.error[-900:])
        elif worker.result:
            shamela_sync.refresh_shamela_ui_caches()
            W.QMessageBox.information(
                parent, "الفهرسة", "اكتملت كتابة الفهارس. تحقق من البحث قبل اعتماد المكتبة."
            )
        else:
            W.QMessageBox.information(
                parent, "الفهرسة", "أعد فتح البرنامج لاستئناف الفهرسة قبل إجراء أي تعديل."
            )

    worker.progress.connect(update, C.Qt.QueuedConnection)
    worker.finished.connect(done, C.Qt.QueuedConnection)
    W.QApplication.instance().aboutToQuit.connect(lambda: finish(worker))
    dlg.show()
    worker.start()


def finish(worker):
    if worker.isRunning():
        worker.requestInterruption()
        worker.wait()


class Books(C.QAbstractTableModel):
    headers = ["المعرّف", "العنوان", "المؤلف", "المحقق", "الطبعة", "الجزء", "التصنيف", "الحالة"]

    def __init__(self, parent):
        super(Books, self).__init__(parent)
        self.rows = []

    def rowCount(self, parent=C.QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=C.QModelIndex()):
        return len(self.headers)

    def data(self, index, role=C.Qt.DisplayRole):
        if index.isValid() and role in (C.Qt.DisplayRole, C.Qt.ToolTipRole):
            return str(self.rows[index.row()][index.column()])

    def headerData(self, section, orientation, role=C.Qt.DisplayRole):
        if role == C.Qt.DisplayRole and orientation == C.Qt.Horizontal:
            return self.headers[section]


def load_rows(progress, stop):
    rows = []
    with conn(root() / "abl/bridge.db") as c:
        for sid, bid, raw, state in c.execute("select sid,bid,raw,state from entries order by sid"):
            if stop():
                return []
            b = json.loads(raw)
            name, era, editor, edition, part, category = details(b)
            rows.append([sid, b["title"], name, editor, edition, part, category, state, bid])
    return rows


class Library(W.QWidget):
    def __init__(self, parent):
        super(Library, self).__init__(parent)
        parent.installEventFilter(self)
        self.worker = None
        self.loaded = False
        box = W.QVBoxLayout(self)
        self.search = W.QLineEdit()
        self.search.setPlaceholderText("بحث في العنوان والمؤلف والتصنيف والحالة")
        box.addWidget(self.search)
        self.table = W.QTableView()
        self.model = Books(self)
        self.proxy = C.QSortFilterProxyModel(self)
        self.proxy.setSourceModel(self.model)
        self.proxy.setFilterKeyColumn(-1)
        self.search.textChanged.connect(self.proxy.setFilterFixedString)
        self.table.setModel(self.proxy)
        self.table.setSelectionBehavior(W.QAbstractItemView.SelectRows)
        self.table.setSelectionMode(W.QAbstractItemView.ExtendedSelection)
        self.table.setColumnWidth(1, 320)
        self.table.setColumnWidth(2, 180)
        box.addWidget(self.table)
        bar = W.QHBoxLayout()
        self.buttons = []
        for text, fn in [
            ("تنزيل هذا الكتاب", lambda: self.download(False)),
            ("تنزيل جميع الكتب", lambda: self.download(True)),
            ("حذف المحدد", self.remove),
        ]:
            btn = W.QPushButton(text)
            btn.clicked.connect(fn)
            self.buttons.append(btn)
            bar.addWidget(btn)
        self.cancel = W.QPushButton("إيقاف")
        self.cancel.setEnabled(False)
        self.cancel.clicked.connect(self.pause)
        bar.addWidget(self.cancel)
        box.addLayout(bar)
        self.progress = W.QProgressBar()
        self.info = W.QLabel("اختر كتاباً أو أكثر")
        self.info.setWordWrap(True)
        box.addWidget(self.progress)
        box.addWidget(self.info)
        W.QApplication.instance().aboutToQuit.connect(self.wait_job)

    def eventFilter(self, obj, event):
        if (
            event.type() == C.QEvent.Close
            and getattr(self, "worker", None)
            and self.worker.isRunning()
        ):
            self.worker.requestInterruption()
            event.ignore()
            return True
        return super(Library, self).eventFilter(obj, event)

    def wait_job(self):
        if self.worker:
            finish(self.worker)

    def showEvent(self, event):
        super(Library, self).showEvent(event)
        if not self.loaded and not self.worker:
            self.run_task(load_rows, "load")

    def run_task(self, fn, mode):
        if self.worker:
            return
        self.mode = mode
        for btn in self.buttons:
            btn.setEnabled(False)
        self.cancel.setEnabled(mode == "export")
        self.progress.setRange(0, 0)
        self.worker = Task(fn, self)
        self.worker.progress.connect(self.updated)
        self.worker.finished.connect(self.done)
        self.worker.start()

    def pause(self):
        if self.worker:
            self.worker.requestInterruption()

    def updated(self, n, total):
        self.progress.setRange(0, total)
        self.progress.setValue(n)

    def done(self):
        worker = self.worker
        self.worker = None
        self.cancel.setEnabled(False)
        self.updated(1, 1)
        if worker.error:
            W.QMessageBox.critical(self, "تعذر الإجراء", worker.error[-800:])
        elif self.mode == "load":
            self.model.beginResetModel()
            self.model.rows = worker.result
            self.model.endResetModel()
            self.loaded = True
            self.info.setText(
                "عدد الكتب {}. يظهر النص المتاح محلياً فقط في التصدير.".format(len(worker.result))
            )
        elif self.mode == "export":
            s = worker.result
            msg = "تم {}، سبق التحقق {}، بلا ملفات {}، أخطاء {}. راجع index.csv وABL-export.json.".format(
                s["written"], s["resumed"], s["unavailable"], len(s["failed"])
            )
            if s["paused"]:
                msg += " للاستئناف اختر العملية والمجلد نفسيهما."
            self.info.setText(msg)
            W.QMessageBox.information(self, "التصدير", msg)
        else:
            self.info.setText("أغلق البرنامجين وانتظر انتهاء نافذة الحذف قبل إعادة فتح الشاملة.")
        for btn in self.buttons:
            btn.setEnabled(self.loaded and not (self.mode == "remove" and not worker.error))
        worker.deleteLater()

    def selection(self):
        return [
            self.model.rows[self.proxy.mapToSource(i).row()]
            for i in self.table.selectionModel().selectedRows()
        ]

    def download(self, all_books):
        rows = self.selection()
        if not all_books and len(rows) != 1:
            W.QMessageBox.warning(self, "تحديد", "اختر كتاباً واحداً")
            return
        folder = W.QFileDialog.getExistingDirectory(self, "اختر مجلد التصدير")
        if folder:
            ids = None if all_books else {rows[0][0]}
            self.run_task(lambda cb, stop: export(root(), Path(folder), ids, cb, stop), "export")

    def remove(self):
        rows = self.selection()
        if not rows:
            return
        dlg = W.QMessageBox(self)
        dlg.setWindowTitle("حذف من الشاملة فقط")
        titles = "\n".join("{} — {}".format(r[0], r[1]) for r in rows)
        dlg.setTextFormat(C.Qt.PlainText)
        dlg.setText(
            "حذف {} كتاباً بعد إغلاق البرنامجين؟ ستُحفظ نسخة احتياطية.\n{}".format(
                len(rows), "\n".join(titles.splitlines()[:8])
            )
        )
        dlg.setDetailedText(titles)
        dlg.setStandardButtons(W.QMessageBox.Yes | W.QMessageBox.No)
        dlg.setDefaultButton(W.QMessageBox.No)
        if dlg.exec_() != W.QMessageBox.Yes:
            return

        def start(cb, stop):
            check(root().parent.resolve() == HOME.resolve(), "مسار التثبيت")
            check(read(root() / "abl/index.json")["complete"], "أكمل الفهرسة أولاً")
            request = HOME / "ABL-delete.json"
            check(not request.exists(), "طلب حذف قيد الانتظار")
            token = uuid.uuid4().hex
            save(request, dict(job=token, books={str(r[0]): [r[-1], r[1]] for r in rows}))
            py = HOME / "ext_runtime/python/python.exe"
            try:
                subprocess.Popen(
                    [str(py), "-B", "-X", "utf8", str(Path(__file__).with_name("remove.py")), token],
                    cwd=str(HOME),
                    creationflags=subprocess.CREATE_NEW_CONSOLE,
                )
            except Exception:
                request.unlink()
                raise

        self.run_task(start, "remove")

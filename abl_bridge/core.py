"""Filesystem primitives shared with the Windows maintenance worker."""

import csv
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time
from contextlib import contextmanager

HOME = Path(r"D:\shamela-v4-ocr-pro")
SOURCE = Path(r"C:\Program Files\ABLibrary\backend")
UI = Path("app/win/64/112/lib/shamela_ext")
INDEXES = ("author", "s_author", "book", "s_book", "page", "title")
FIXED = ("user", "jvm", "service", "update")
PATCHED = ("bootstrap.py", "ui_add_books.py", "ui_added_books_tab.py")
FLOOR = 500000


def check(ok, why):
    if not ok:
        raise RuntimeError(str(why))


def dump(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def read(p):
    return json.loads(p.read_text(encoding="utf-8-sig"))


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for data in iter(lambda: f.read(1048576), b""):
            h.update(data)
    return h.hexdigest()


def atom(p, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=str(p.parent), delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            temp.unlink()
            raise
    try:
        os.replace(str(temp), str(p))
    finally:
        if temp.exists():
            temp.unlink()


def save(p, data):
    atom(p, dump(data) + "\n")


def report(p, data):
    atom(p, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def log(root, msg):
    p = root / "ABL2Shamela.log"
    atom(
        p,
        (p.read_bytes() if p.exists() else b"")
        + (
            time.strftime("%F %T " if os.name != "nt" else "%Y-%m-%d %H:%M:%S ") + str(msg) + "\n"
        ).encode(),
    )
    print(msg, flush=True)


def closed():
    check(os.name == "nt", "يتطلب التشغيل Windows")
    exe = Path(os.environ["SystemRoot"]) / "System32/tasklist.exe"
    data = subprocess.check_output([str(exe), "/NH", "/FO", "CSV"]).decode("mbcs", "replace")
    names = {r[0].lower() for r in csv.reader(io.StringIO(data)) if len(r) >= 5}
    check(names, "تعذر فحص العمليات")
    return not names.intersection({"shamela.exe", "ablibrary.exe", "ablibrarycore.exe"})


def stopcheck():
    check(closed(), "أغلق الشاملة ومكتبة أهل البيت أولاً")


@contextmanager
def lock(home):
    import msvcrt

    with (home / "ABL2Shamela.lock").open("a+b") as f:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def no_link(p):
    check(
        not p.is_symlink() and not (getattr(p.lstat(), "st_file_attributes", 0) & 1024),
        "رابط غير مسموح " + str(p),
    )


def files(root):
    no_link(root)
    for folder, dirs, names in os.walk(str(root), onerror=raise_error):
        for n in dirs + names:
            no_link(Path(folder) / n)
        for n in sorted(names):
            yield Path(folder) / n


def raise_error(e):
    raise e


def hashes(root):
    return {p.relative_to(root).as_posix(): digest(p) for p in files(root)}


def signature(obj):
    return hashlib.sha256(dump(obj).encode()).hexdigest()


def pagepath(root, bid):
    return root / "book" / ("%03d" % (bid % 1000)) / (str(bid) + ".db")


@contextmanager
def conn(p, write=False, new=False):
    check(new or p.is_file(), "ملف غير موجود " + str(p))
    c = sqlite3.connect(
        p.resolve().as_uri()
        + ("?mode=rwc" if new else "?mode=rw" if write else "?mode=ro&immutable=1"),
        uri=True,
        timeout=30,
    )
    try:
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA trusted_schema=OFF")
        if write or new:
            c.execute("PRAGMA synchronous=FULL")
        with c:
            yield c
    finally:
        c.close()


def integrity(c, foreign=True):
    result = c.execute("pragma integrity_check").fetchall()
    check(result == [("ok",)], result[:4])
    bad = c.execute("pragma foreign_key_check").fetchall()
    check(not foreign or not bad, repr(bad[:5]))
    return bad


def snapshot(src, dest):
    dest.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm", "-journal"):
        p = Path(str(src) + suffix)
        if p.exists():
            no_link(p)
            shutil.copyfile(str(p), str(dest / p.name))
            check(digest(p) == digest(dest / p.name), "تغيّر المصدر " + str(p))
    p = dest / src.name
    with conn(p, True) as c:
        check(c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0, p)
    return p


def schema(c):
    return [
        list(r)
        for r in c.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name")
    ]


def reset_index(root):
    for n in INDEXES:
        p = root / "store" / n
        check(p.is_dir(), p)
        no_link(p)
        shutil.rmtree(str(p))
        p.mkdir()
    save(root / "abl/index.json", {"authors": 0, "books": 0, "complete": False})


def version_rows(root):
    return [
        json.loads(x)
        for x in (root / "book_versions.jsonl").read_text(encoding="utf-8-sig").splitlines()
        if x.strip()
    ]


def write_versions(root, rows):
    atom(root / "book_versions.jsonl", "".join(dump(r) + "\n" for r in sorted(rows)))


def catalog(root, old):
    with conn(root / "master.db") as c:
        for table in ("book", "author"):
            key = table + "s"
            data = list(
                c.execute(
                    "SELECT {0}_id,{0}_name FROM {0} WHERE {0}_id<? ORDER BY 1".format(table),
                    (FLOOR,),
                )
            )
            old[key] = data
            old[key + "_sum"] = sum(r[0] for r in data)
            old[key + "_count"] = len(data)
    # No official digest is available for a changed local catalogue.
    old["M"] = ""
    a = old.pop("books")
    b = old.pop("authors")
    atom(
        root / "catalogue.json",
        dump(old)[:-1] + ',\n"books": ' + dump(a) + ',\n"authors": ' + dump(b) + "}\n",
    )


def prepared(root):
    for n in ("master.db", "cover.db"):
        with conn(root / n, True) as c:
            check(c.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete", n)
            integrity(c)
    check(not (root / "master.db-wal").exists(), root)


def backup(home):
    stopcheck()
    db = home / "database"
    ui = home / UI
    for p in (db, ui):
        check(p.is_dir(), p)
    size = sum(x.stat().st_size for t in [db, ui] for x in files(t))
    check(shutil.disk_usage(str(home)).free > size * 3 + 512 * 1024**2, "مساحة القرص غير كافية")
    target = home / "upgrade-backups" / time.strftime("%Y%m%d-%H%M%S")
    target.parent.mkdir(exist_ok=True)
    no_link(target.parent)
    target.mkdir()
    manifest = {}
    for key, src in [("database", db), ("shamela_ext", ui)]:
        shutil.copytree(str(src), str(target / key))
        h = hashes(src)
        check(h == hashes(target / key), "فشل التحقق من النسخة " + key)
        manifest.update({key + "/" + k: v for k, v in h.items()})
    stopcheck()
    atom(target / "SHA256SUMS.txt", "".join(v + "  " + k + "\n" for k, v in sorted(manifest.items())))
    save(target / "ABL-backup.json", {"version": 1, "sha256": digest(target / "SHA256SUMS.txt")})
    return target


def validate(b):
    check(read(b / "ABL-backup.json")["sha256"] == digest(b / "SHA256SUMS.txt"), "بصمة قائمة النسخة")
    data = {
        line[66:]: line[:64]
        for line in (b / "SHA256SUMS.txt").read_text(encoding="utf8").splitlines()
    }
    for key in ("database", "shamela_ext"):
        check(
            hashes(b / key)
            == {k[len(key) + 1 :]: v for k, v in data.items() if k.startswith(key + "/")},
            "نسخة تالفة " + key,
        )


def unchanged(home, b):
    validate(b)
    for src, name in [(home / "database", "database"), (home / UI, "shamela_ext")]:
        check(hashes(src) == hashes(b / name), "تغيّرت الملفات منذ النسخ " + name)


def recover(home):
    marker = home / "ABL-switch.json"
    if not marker.exists():
        return
    info = read(marker)
    check(str(info["tag"]).isdigit(), "سجل التبديل غير صالح")
    for key, live in [("ui", home / UI), ("db", home / "database")]:
        old = home / ("ABL-old-" + key + "-" + info["tag"])
        if old.exists():
            if live.exists():
                live.rename(home / ("ABL-interrupted-" + key + "-" + str(time.time_ns())))
            old.rename(live)
    marker.unlink()


def switch(home, stage, ui=None):
    stopcheck()
    marker = home / "ABL-switch.json"
    check(not marker.exists(), "شغّل Restore.cmd لإصلاح التبديل المتوقف")
    tag = str(time.time_ns())
    save(marker, {"tag": tag})
    try:
        for key, live, new in [("db", home / "database", stage), ("ui", home / UI, ui)]:
            if new is None:
                continue
            live.rename(home / ("ABL-old-" + key + "-" + tag))
            new.rename(live)
        marker.unlink()
    except BaseException:
        recover(home)
        raise


def restore(home, name=None):
    stopcheck()
    recover(home)
    base = home / "upgrade-backups"
    check(
        not name or (name.isascii() and len(name) == 15 and name.replace("-", "").isdigit()),
        "اسم النسخة غير صحيح",
    )
    choices = sorted(
        p.parent for p in base.glob("*/ABL-backup.json") if not name or p.parent.name == name
    )
    check(choices, "لا توجد نسخة مكتملة")
    b = choices[-1]
    validate(b)
    with tempfile.TemporaryDirectory(dir=str(home)) as d:
        tmp = Path(d)
        for n in ("database", "shamela_ext"):
            shutil.copytree(str(b / n), str(tmp / n))
            check(hashes(tmp / n) == hashes(b / n), n)
        switch(home, tmp / "database", tmp / "shamela_ext")
    return b

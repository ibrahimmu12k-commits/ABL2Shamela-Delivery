"""Run with the standalone interpreter, only after the host has exited."""

import sys
from pathlib import Path

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from abl_bridge.core import *
from abl_bridge.model import layers, purge_files, purge_rows, validate_protected, mappings


def remove(home, chosen):
    check(chosen, "اختيار فارغ")
    with conn(home / "database/abl/bridge.db") as a:
        for i in chosen:
            check(
                a.execute("select 1 from entries where sid=?", (i,)).fetchone(),
                "هذا الكتاب غير مستورد",
            )
    stage = home / "database.staging"
    check(not stage.exists() and not (home / "ABL-switch.json").exists(), "مرحلة معلقة")
    b = backup(home)
    before = b / "database"
    shutil.copytree(str(before), str(stage))
    prepared(stage)
    path = stage / "abl/bridge.db"
    with conn(path) as a:
        integrity(a)
        all_ids = dict(a.execute("select sid,bid from entries"))
        ids = {all_ids[i] for i in chosen}
        check(len(ids) == len(chosen), "معرف متكرر")
    with conn(stage / "master.db", True) as c:
        original = {i for i, in c.execute("select book_id from book")}
        personal = original - set(all_ids.values())
        check(not layers(stage, personal).intersection(ids), "تعارض مع كتاب شخصي")
        c.execute("attach database ? as covers", (str(stage / "cover.db"),))
        c.execute("attach database ? as abl", (str(path),))
        c.execute("begin immediate")
        for i, expected in chosen.items():
            bid = all_ids[i]
            title, meta = c.execute(
                "select book_name,meta_data from book where book_id=?", (bid,)
            ).fetchone()
            data = json.loads(meta)
            check(
                [bid, title] == expected and data.get("abl2s") == i and not data.get("custom_ext"),
                "تغيّر الكتاب " + str(i),
            )
        purge_rows(c, ids)
        c.execute("delete from abl.entries where bid in (select id from victims)")
        c.execute("delete from abl.mapping where kind='book' and native in (select id from victims)")
        for typ, col, used in [
            (
                "author",
                "author_id",
                "select author_id from author_book union select author_id from coauthor_book union select main_author from book",
            ),
            ("category", "category_id", "select book_category from book"),
        ]:
            obsolete = set(
                i for i, in c.execute("select native from abl.mapping where kind=?", (typ,))
            ) - {r[0] for r in c.execute(used)}
            if typ == "author":
                for (raw,) in c.execute("select authors from book"):
                    obsolete.difference_update(int(k) for k in (raw or "").split(",") if k.strip())
            if typ == "category":
                for (raw,) in c.execute("select raw from abl.entries"):
                    for cat in json.loads(raw)["categories"]:
                        obsolete.discard(
                            c.execute(
                                "select native from abl.mapping where kind='category' and sid=?",
                                (cat["id"],),
                            ).fetchone()[0]
                        )
            c.executemany("delete from " + typ + " where " + col + "=?", [(i,) for i in obsolete])
            c.executemany(
                "delete from abl.mapping where kind=? and native=?", [(typ, i) for i in obsolete]
            )
        c.commit()
        check({i for i, in c.execute("select book_id from book")} == original - ids, "قائمة الكتب")
        for table in ("author_book", "coauthor_book"):
            check(
                not c.execute(
                    "select 1 from " + table + " where book_id in (select id from victims)"
                ).fetchone(),
                table,
            )
        check(
            not c.execute(
                "select 1 from covers.cover where id in (select id from victims)"
            ).fetchone(),
            "أغلفة",
        )
        for table in ("entries", "pages", "toc"):
            check(
                not c.execute(
                    "select 1 from abl." + table + " where bid in (select id from victims)"
                ).fetchone(),
                table,
            )
    for p in (path, stage / "master.db", stage / "cover.db"):
        with conn(p, True) as c:
            c.execute("vacuum")
            integrity(c)
    purge_files(stage, ids)
    for bid in ids:
        p = stage / "abl/pdf" / (str(bid) + ".pdf")
        if p.exists():
            p.unlink()
        check(not pagepath(stage, bid).exists(), bid)
    write_versions(stage, [r for r in version_rows(stage) if r[0] not in ids])
    check(not ids.intersection(i for i, _ in read(stage / "catalogue.json")["books"]), "الفهرس")
    reset_index(stage)
    validate_protected(before, stage, personal)
    unchanged(home, b)
    switch(home, stage)
    return b.name


def worker():
    home = HOME
    request = home / "ABL-delete.json"
    check(Path(__file__).resolve().parent == (home / UI / "abl_bridge").resolve(), "مسار الإضافة")
    job = read(request)
    check(job["job"] == sys.argv[1], "طلب قديم")
    print("أغلق التطبيقين لإتمام الحذف ثم انتظر انتهاء هذه النافذة.", flush=True)
    for _ in range(900):
        if closed():
            break
        time.sleep(1)
    stopcheck()
    with lock(home):
        check(read(request) == job, "تغيّر الطلب")
        back = remove(home, {int(i): v for i, v in job["books"].items()})
        request.unlink()
        log(home, "اكتمل الحذف. النسخة " + back + " . أعد تشغيل الشاملة للفهرسة.")


if __name__ == "__main__":
    try:
        worker()
    except Exception:
        import traceback

        log(HOME, "فشل الحذف " + traceback.format_exc())
        time.sleep(10)
        sys.exit(1)

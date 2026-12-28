"""Staging only. No live library path is accepted as a migration destination."""

import sys
import shutil
import tempfile
import traceback
from pathlib import Path
from abl_bridge.core import *
from abl_bridge.model import *
from source_data import inspect_source, describe, content
from patches import prepare

OUT = Path(__file__).resolve().parent / "reports"


def classify(root, master):
    cat = read(root / "catalogue.json")
    orig = dict(cat["books"])
    people = dict(cat["authors"])
    check(
        len(orig) == cat["books_count"] == len(cat["books"])
        and sum(orig) == cat["books_sum"]
        and orig,
        "بيانات الفهرس",
    )
    check(
        len(people) == cat["authors_count"] == len(cat["authors"])
        and sum(people) == cat["authors_sum"],
        "فهرس المؤلفين",
    )
    with conn(master) as c:
        rows = {
            i: (name, meta)
            for i, name, meta in c.execute("select book_id,book_name,meta_data from book")
        }
        names = dict(c.execute("select author_id,author_name from author"))
        check(all(names.get(k) == v and k < FLOOR for k, v in people.items()), "تعارض المؤلفين")
        check(
            all(
                i in rows
                and rows[i][0] == n
                and i < FLOOR
                and '"custom_ext"' not in (rows[i][1] or "")
                for i, n in orig.items()
            ),
            "تعارض الكتب",
        )
        check(not {i for i in names if i < FLOOR} - people.keys(), "معرف مؤلف غير محسوم")
        local = sorted(rows.keys() - orig.keys())
        check(
            all(
                i >= FLOOR and json.loads(rows[i][1] or "{}").get("custom_ext") is True for i in local
            ),
            "كتاب غير محسوم",
        )
        check(all(i in rows for i, _, _ in version_rows(root)), "إصدار لا يقابله كتاب")
        check(
            not any(
                bid not in rows for i, bid in c.execute("select author_id,book_id from author_book")
            ),
            "مرجع كتاب غير معروف",
        )
    return dict(original=sorted(orig), personal=local, official_authors=sorted(people))


def inspect(home, src, out):
    root = home / "database"
    books, info = inspect_source(src)
    with tempfile.TemporaryDirectory() as tmp:
        m = snapshot(root / "master.db", Path(tmp))
        v = snapshot(root / "cover.db", Path(tmp))
        info.update(target={"master": describe(m), "cover": describe(v)}, **classify(root, m))
        with conn(m) as c:
            info["installed"] = c.execute(
                "select count(*) from book where major_ondisk>0"
            ).fetchone()[0]
    ids = layers(root, info["personal"])
    check(not ids.intersection(info["original"]), "كتاب شخصي داخل الفهرس")
    for sample in sorted((root / "book").glob("*/*.db")):
        if sample.stem.isdecimal() and int(sample.stem) in info["personal"]:
            with tempfile.TemporaryDirectory() as tmp:
                info["target"][sample.name] = describe(snapshot(sample, Path(tmp)))
    info.update(
        reserved=sorted(ids),
        count=len(books),
        source_signature=signature(books),
        local=[],
        no_text=[],
        errors=[],
        decision="STAGE",
    )
    for b in books.values():
        kind, p, t, err = content(b, src)
        if kind or "pdf" in b["local"]:
            info["local"].append([b["id"], kind, len(p), len(t), status(kind, b)])
        if not kind:
            info["no_text"].append(b["id"])
        if err:
            info["errors"].append([b["id"], err])
        if not kind and err:
            info["decision"] = "STOP"
        if "pdf" in b["local"]:
            with (src / b["local"]["pdf"][0]).open("rb") as f:
                check(f.read(5) == b"%PDF-", b["id"])
    if info["unmatched"]:
        info["decision"] = "STOP"
    report(out / "inspect_report.json", info)
    log(
        out,
        "الفهرس الأصلي {}، الشخصي {}، المنشور {}، بلا نص {}".format(
            len(info["original"]), len(info["personal"]), len(books), len(info["no_text"])
        ),
    )
    return info


class Run:
    def __init__(self, home=HOME, src=SOURCE, out=OUT):
        self.home, self.src, self.out = home, src, out
        self.state = home / "ABL2-state.json"
        self.stage = home / "database.staging"
        self.live = home / "database"
        self.ext = home / "ABL-extensions.staging"
        self.plan = out / "inspect_report.json"

    def save_state(self, phase, **kw):
        if phase == "backup":
            data = {}
        else:
            data = read(self.state)
        data.update(kw, phase=phase)
        save(self.state, data)

    def get(self, *phases):
        s = read(self.state)
        check(s["phase"] in phases, "مرحلة غير مطابقة " + s["phase"])
        check(Path(s["backup"]).parent == self.home / "upgrade-backups", "مسار النسخة")
        if "plan" in s:
            check(s["plan"] == digest(self.plan), "تغيّر تقرير الفحص")
        return s

    def start(self):
        check(not (self.home / "ABL-switch.json").exists(), "Restore.cmd")
        check(not (self.live / "abl").exists(), "الحزمة مثبّتة")
        check(
            not self.stage.exists() and not self.ext.exists(),
            "توجد مرحلة سابقة. استخدم Resume.cmd أو أرشف المجلدين المرحليين",
        )
        b = backup(self.home)
        self.save_state("backup", backup=str(b))
        log(self.out, "تم التحقق من النسخة " + str(b))

    def purge(self):
        s = self.get("backup")
        check(not self.stage.exists() and not self.ext.exists(), "مرحلة موجودة")
        info = read(self.plan)
        check(info["decision"] == "STAGE", "راجع تقرير الفحص")
        b = Path(s["backup"])
        unchanged(self.home, b)
        check(not self.live.is_symlink(), "مسار غير آمن")
        with tempfile.TemporaryDirectory(dir=self.home) as tmp:
            tmp = Path(tmp)
            stage = tmp / "database"
            shutil.copytree(b / "database", stage)
            prepared(stage)
            check(not (stage / "abl").exists(), "مكتبة مستوردة مسبقاً")
            cur = classify(stage, stage / "master.db")
            check(all(info[k] == v for k, v in cur.items()), "تغيّر الفهرس")
            reserved = layers(stage, cur["personal"])
            check(
                sorted(reserved) == info["reserved"] and not reserved.intersection(cur["original"]),
                "تعارض شخصي",
            )
            ids = set(cur["original"])
            with conn(stage / "master.db", True) as c:
                c.execute("attach database ? as covers", (str(stage / "cover.db"),))
                c.execute("begin immediate")
                purge_rows(c, ids)
                kept = {
                    i
                    for i, in c.execute(
                        "select author_id from author_book union select author_id from coauthor_book union select main_author from book"
                    )
                }
                for (raw,) in c.execute("select authors from book"):
                    kept.update(int(k) for k in raw.split(",") if k.strip())
                c.executemany(
                    "delete from author where author_id=?",
                    [(i,) for i in set(cur["official_authors"]) - kept],
                )
                c.commit()
                c.execute("detach database covers")
            for n in ("master.db", "cover.db"):
                with conn(stage / n, True) as c:
                    integrity(c)
                    c.execute("vacuum")
                    integrity(c)
            purge_files(stage, ids)
            write_versions(stage, [r for r in version_rows(stage) if r[0] not in ids])
            catalog(stage, read(stage / "catalogue.json"))
            reset_index(stage)
            validate_protected(b / "database", stage, cur["personal"])
            diff = prepare(b / "shamela_ext", tmp / "ui")
            atom(self.out / "CHANGES.diff", diff)
            stage.rename(self.stage)
            (tmp / "ui").rename(self.ext)
        self.save_state(
            "purged",
            plan=digest(self.plan),
            ui=signature(hashes(self.ext)),
            schema_guard=signature({n: info["target"][n]["schema"] for n in ("master", "cover")}),
        )

    def source(self):
        books, info = inspect_source(self.src)
        check(
            not info["unmatched"] and signature(books) == read(self.plan)["source_signature"],
            "تغيّرت بيانات المصدر",
        )
        return books

    def ingest(self):
        s = self.get("purged", "importing", "imported")
        stopcheck()
        root = self.stage
        check(
            root.is_dir()
            and root.resolve() == root.absolute()
            and root.resolve() != self.live.resolve(),
            "مسار المرحلة",
        )
        for p in (root, root / "book", root / "abl", root / "master.db"):
            no_link(p)
        info = read(self.plan)
        books = self.source()
        bridge = root / "abl/bridge.db"
        sys.dont_write_bytecode = True
        sys.path.insert(0, str(self.home / UI.parent))
        from shamela_ext import shamela_sync, txt_ingestor

        check(
            Path(shamela_sync.__file__).resolve().parent == (self.home / UI).resolve(), "مسار الإضافة"
        )
        if s["phase"] == "purged":
            with conn(root / "master.db") as c:
                occupied = [int(p.stem) for p in (root / "book").rglob("*.db") if p.stem.isdecimal()]
                m = plan(books, c, info["reserved"] + occupied)
            temp = bridge.with_suffix(".new")
            if temp.exists():
                temp.unlink()
            with conn(temp, new=True) as c:
                c.executescript("begin;" + DDL)
                c.executemany(
                    "insert into mapping values(?,?,?)",
                    [(k, i, n) for k, v in m.items() for i, n in v.items()],
                )
            temp.replace(bridge)
            self.save_state("importing")
        with conn(root / "master.db", True) as c:
            c.execute("attach database ? as abl", (str(bridge),))
            m = mappings(c)
            aa, cc = lookups(books, m)
            done = {i for i, in c.execute("select sid from abl.entries")}
            if not done:
                c.execute("begin immediate")
                c.executemany("insert into author values(?,?,?,?,?)", aa.values())
                c.executemany("insert into category values(?,?,?)", cc.values())
            for i, b in books.items():
                if i in done:
                    continue
                if not c.in_transaction:
                    c.execute("begin immediate")
                kind, pages, toc, errors = content(b, self.src)
                check(kind or not errors, errors)
                row, aids = native(b, m, kind)
                bid = row[0]
                if kind:
                    if not toc:
                        headings = txt_ingestor.extract_toc_from_pages([p[2] for p in pages])
                        toc = [
                            [j, t["page_no"], 0, t["title_text"]] for j, t in enumerate(headings, 1)
                        ]
                    rendered = [
                        dict(page_no=n, part_label=volume(b) or "1", printed_label=label)
                        for n, label, *_ in pages
                    ]
                    titles = [
                        dict(entry_order=j, page_no=n, parent_order=parent) for j, n, parent, _ in toc
                    ]
                    path = pagepath(root, bid)
                    if path.exists():
                        check(not pagepath(self.live, bid).exists(), "تعارض في ملف الكتاب")
                    shamela_sync._write_book_sqlite_atomic(str(path), rendered, titles, False)
                if "pdf" in b["local"]:
                    name, sha = b["local"]["pdf"]
                    dst = root / "abl/pdf" / (str(bid) + ".pdf")
                    dst.parent.mkdir(exist_ok=True)
                    tmp = dst.with_suffix(".part")
                    shutil.copyfile(self.src / name, tmp)
                    check(digest(tmp) == sha, "PDF")
                    tmp.replace(dst)
                c.execute(
                    "insert into book (" + COLUMNS + ") values(" + ",".join("?" * len(row)) + ")", row
                )
                c.executemany("insert into author_book values(?,?)", [(a, bid) for a in aids])
                c.execute(
                    "insert into abl.entries values(?,?,?,?,?,?,?)",
                    (i, bid, dump(b["key"]), dump(b), kind, status(kind, b), dump(errors)),
                )
                c.executemany("insert into abl.pages values(?,?,?,?,?,?)", [(bid, *p) for p in pages])
                c.executemany("insert into abl.toc values(?,?,?,?,?)", [(bid, *t) for t in toc])
                done.add(i)
                if len(done) % 400 == 0:
                    c.commit()
                    self.save_state("importing", done=len(done))
            c.commit()
            versions = list(
                c.execute(
                    "select book_id,major_ondisk,minor_ondisk from book where major_ondisk>0 order by book_id"
                )
            )
        write_versions(root, versions)
        self.save_state("imported", done=len(books))
        log(self.out, "اكتمل التسجيل المرحلي " + str(len(books)))

    def verify(self):
        s = self.get("imported", "verified")
        from verify_stage import verify

        try:
            result = verify(self, self.source(), read(self.plan), Path(s["backup"]))
        except Exception as error:
            report(self.out / "Catalog_Parity_Report.json", dict(passed=False, error=str(error)))
            raise
        report(self.out / "Catalog_Parity_Report.json", result)
        check(result["passed"], "فشل الفحص. راجع تقرير المطابقة")
        self.save_state(
            "verified",
            stage=signature(hashes(self.stage)),
            parity=digest(self.out / "Catalog_Parity_Report.json"),
        )

    def swap(self):
        s = self.get("verified")
        unchanged(self.home, Path(s["backup"]))
        check(not (self.home / "ABL-delete.json").exists(), "طلب حذف معلّق")
        check(s["parity"] == digest(self.out / "Catalog_Parity_Report.json"), "تغيّر التقرير")
        check(
            signature(hashes(self.stage)) == s["stage"] and signature(hashes(self.ext)) == s["ui"],
            "تغيّرت المرحلة",
        )
        self.source()
        switch(self.home, self.stage, self.ext)
        self.save_state("installed")
        log(self.out, "تم التبديل. افتح الشاملة لإكمال فهرسة Lucene")


def main(action):
    args = sys.argv[1:]
    try:
        stopcheck()
        with lock(HOME):
            r = Run()
            log(OUT, "بدء الإجراء " + action)
            if action == "restore":
                restored = restore(HOME, args[0] if args else None)
                save(r.state, dict(phase="restored", backup=str(restored)))
                log(OUT, "تمت الاستعادة من " + str(restored))
                return
            if action == "inspect" or (action == "purge" and args == ["--dry-run"]):
                check(inspect(HOME, SOURCE, OUT)["decision"] == "STAGE", "راجع تقرير الفحص")
                return
            check(not args, "خيار غير معروف")
            if action == "resume":
                phase = read(r.state)["phase"]
                if phase == "backup":
                    inspect(HOME, SOURCE, OUT)
                    r.purge()
                if read(r.state)["phase"] in ("purged", "importing"):
                    r.ingest()
                if read(r.state)["phase"] == "imported":
                    r.verify()
                r.swap()
            else:
                getattr(r, action)()
            log(OUT, "اكتمل الإجراء " + action)
    except Exception:
        log(OUT, "خطأ: " + traceback.format_exc())
        raise SystemExit(1)

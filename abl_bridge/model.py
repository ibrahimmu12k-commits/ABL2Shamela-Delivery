"""Native rows, sidecar metadata and protection of unrelated material."""

import json
from pathlib import Path
import tempfile
from .core import check, conn, pagepath, snapshot, integrity, dump, FLOOR

DDL = """
CREATE TABLE entries(sid INTEGER PRIMARY KEY,bid INTEGER UNIQUE NOT NULL,
 identity TEXT UNIQUE NOT NULL,raw TEXT NOT NULL,kind TEXT NOT NULL,
 state TEXT NOT NULL,notes TEXT NOT NULL);
CREATE TABLE pages(bid INTEGER REFERENCES entries(bid) ON DELETE CASCADE,
 n INTEGER,label TEXT,body TEXT,foot TEXT,attachment TEXT,PRIMARY KEY(bid,n));
CREATE TABLE toc(bid INTEGER REFERENCES entries(bid) ON DELETE CASCADE,
 id INTEGER,n INTEGER,parent INTEGER,title TEXT,PRIMARY KEY(bid,id));
CREATE TABLE mapping(kind TEXT,sid INTEGER,native INTEGER,PRIMARY KEY(kind,sid),UNIQUE(kind,native));
"""


def display(a):
    return a.get("display_name") or a["name"]


def authors(b):
    return [a for a in b["people"] if a["role"] == "author"]


def details(b):
    aa = authors(b)
    return [
        "، ".join(display(a) for a in aa),
        "، ".join(a["era"] or "—" for a in aa),
        "، ".join(display(a) for a in b["people"] if "research" in a["role"]),
        b["printing_batch_no"] or "",
        volume(b),
        "، ".join(a["name"] for a in b["categories"]),
    ]


def volume(b):
    return b["volume_label"] or str(b["volume_number"] or "")


def death(a):
    s = (a.get("era") or "").strip()
    return int(s) if s.isdecimal() and len(s) <= 4 else 99999


def status(kind, b):
    if kind:
        return "نص محلي" + (" وPDF" if "pdf" in b["local"] else "")
    return "PDF فقط، بلا نص محلي" if "pdf" in b["local"] else "بلا محتوى محلي"


def plan(books, c, reserved):
    # Allocate above existing native and Layer 1 IDs. Preserve every source ID separately.
    book_base = max(
        [FLOOR]
        + list(reserved)
        + [c.execute("select coalesce(max(book_id),0) from book").fetchone()[0]]
    )
    author_base = (
        max(FLOOR, c.execute("select coalesce(max(author_id),0) from author").fetchone()[0]) + 1
    )
    cat_base = c.execute("select coalesce(max(category_id),0) from category").fetchone()[0] + 1
    out = {"author": {}, "category": {}, "book": {}}
    for b in books.values():
        out["book"][b["id"]] = book_base + b["id"]
        for a in authors(b) or [{"id": 0}]:
            out["author"][a["id"]] = author_base + a["id"]
        for a in b["categories"] or [{"id": 0}]:
            out["category"][a["id"]] = cat_base + a["id"]
    for data in out.values():
        check(max(data.values()) < 2147483647, "تجاوز سعة المعرف")
    return out


def lookups(books, m):
    aa, cc = {}, {}
    for b in books.values():
        for a in authors(b) or [dict(id=0, name="مؤلف غير محدد", era=None)]:
            aid = m["author"][a["id"]]
            aa[aid] = (aid, a["name"], death(a), a["era"] or "", 1)
        for cat in b["categories"] or [dict(id=0, name="بلا تصنيف", category_order=99999)]:
            cid = m["category"][cat["id"]]
            cc[cid] = (cid, cat["name"], cat["category_order"])
    return aa, cc


def native(b, m, kind):
    i = b["id"]
    bid = m["book"][i]
    aa = authors(b) or [dict(id=0)]
    aids = [m["author"][a["id"]] for a in aa]
    catid = m["category"][b["categories"][0]["id"] if b["categories"] else 0]
    meta = dump(
        dict(
            abl2s=i,
            edition=b["printing_batch_no"],
            volume=volume(b),
            state=status(kind, b),
            source_order=b["order"],
            research=details(b)[2],
        )
    )
    return (
        bid,
        b["title"],
        catid,
        1,
        death(aa[0]),
        ", ".join(map(str, aids)),
        aids[0],
        1,
        bid,
        0,
        1 if kind else 0,
        0,
        int(bool(kind)),
        0,
        None,
        None,
        None,
        None,
        None,
        meta,
        None,
        1,
        b["order"],
        0,
    ), aids


COLUMNS = "book_id,book_name,book_category,book_type,book_date,authors,main_author,printed,group_id,hidden,major_online,minor_online,major_ondisk,minor_ondisk,pdf_links,pdf_ondisk,pdf_online,cover_ondisk,cover_online,meta_data,parent,alpha,group_order,book_up"


def mappings(c):
    m = {k: {} for k in ("author", "book", "category")}
    for k, i, n in c.execute("select kind,sid,native from mapping"):
        m[k][i] = n
    return m


def layers(root, personal, required=True):
    path = root / "user/custom_books_ext.db"
    if not path.exists():
        check(not personal or not required, "تنقص قاعدة الكتب الشخصية " + str(path))
        return set()
    with tempfile.TemporaryDirectory() as d:
        copy = snapshot(path, Path(d))
        with conn(copy) as c:
            integrity(c)
            index = {
                bid: (uid, count)
                for bid, uid, count in c.execute(
                    "select shamela_book_id,book_uid,total_pages from layer1_sources where shamela_book_id is not null"
                )
            }
            for bid in personal:
                check(bid in index, "معرّف شخصي غير مرتبط " + str(bid))
                uid, count = index[bid]
                with conn(pagepath(root, bid)) as p:
                    integrity(p)
                    pages = list(p.execute("select id from page order by id"))
                ready = list(
                    c.execute(
                        "select page_no from layer4_rendered_pages where book_uid=? order by page_no",
                        (uid,),
                    )
                )
                check(
                    ready == pages and pages and (not count or len(pages) == count),
                    "صفحات شخصية غير مكتملة " + str(bid),
                )
            return set(index)


def purge_rows(c, ids):
    c.execute("create temp table victims(id integer primary key)")
    c.executemany("insert into victims values(?)", [(i,) for i in ids])
    for table in ("author_book", "coauthor_book", "book"):
        c.execute("delete from " + table + " where book_id in (select id from victims)")
    c.execute("delete from covers.cover where id in (select id from victims)")


def purge_files(root, ids):
    for p in (root / "book").rglob("*"):
        if p.is_file() and p.name.split(".")[0].isdecimal() and int(p.name.split(".")[0]) in ids:
            bid = int(p.name.split(".")[0])
            check(p.name in [str(bid) + ".db" + ext for ext in ("", "-wal", "-shm", "-journal")], p)
            p.unlink()


def validate_protected(before, after, personal):
    from .core import FIXED, hashes, digest

    for n in FIXED:
        check(hashes(before / n) == hashes(after / n), "تغيّر " + n)
    for i in personal:
        check(digest(pagepath(before, i)) == digest(pagepath(after, i)), i)
    for root in [before, after]:
        with tempfile.TemporaryDirectory() as tmp:
            p = snapshot(root / "master.db", Path(tmp))
            with conn(p) as c:
                rows = [
                    tuple(
                        c.execute("select * from " + table + " where book_id=? order by 1,2", (bid,))
                    )
                    for bid in sorted(personal)
                    for table in ("book", "author_book", "coauthor_book")
                ]
                if root == before:
                    original = rows
                else:
                    check(original == rows, "اختلاف بيانات الكتب الشخصية")

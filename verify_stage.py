"""Compare all active source records with the physical staging directory."""

import tempfile
import csv
from pathlib import Path
from abl_bridge.core import *
from abl_bridge.model import *
from abl_bridge.export import export, HEAD
from source_data import content


def verify(run, books, info, backup):
    root = run.stage
    before = backup / "database"
    personal = set(info["personal"])
    old = set(info["original"])
    unchanged(run.home, backup)
    validate_protected(before, root, personal)
    result = dict(
        passed=False,
        source=len(books),
        original=len(old),
        protected=sorted(personal),
        missing=[],
        extra=[],
        differences=[],
        errors=[],
        unavailable=[],
        readable=[],
        excluded=info["excluded"],
        manual=["Windows / JVM / Lucene", "PySide2", "PDF / OCR", "MCP"],
    )
    for file, key in [("master.db", "master"), ("cover.db", "cover")]:
        with conn(root / file) as c:
            integrity(c)
            check(schema(c) == info["target"][key]["schema"], "تغيّر المخطط " + file)
    for p in (root / "book").rglob("*"):
        if p.is_file() and p.name.split(".")[0].isdecimal():
            check(int(p.name.split(".")[0]) not in old, p)
    for n in INDEXES:
        check(not list((root / "store" / n).iterdir()), n)
    with conn(root / "cover.db") as c:
        check(not old.intersection(i for i, in c.execute("select id from cover")), "أغلفة أصلية")
    with conn(root / "abl/bridge.db") as a, conn(root / "master.db") as c:
        integrity(a)
        m = mappings(a)
        got = dict(a.execute("select sid,bid from entries"))
        result["missing"] = sorted(books.keys() - got.keys())
        result["extra"] = sorted(got.keys() - books.keys())
        check(got == m["book"] and len(set(got.values())) == len(got), "ربط المعرّفات")
        native_ids = {i for i, in c.execute("select book_id from book")}
        check(
            not old.intersection(native_ids) and native_ids == set(got.values()) | personal,
            "كتب زائدة",
        )
        check(not set(got.values()).intersection(personal), "تعارض شخصي")
        check(not set(info["official_authors"]).intersection(m["author"].values()), "تعارض مؤلف")
        check(not (old & {x[0] for x in version_rows(root)}), "إصدار أصلي")
        check(not (old & {x[0] for x in read(root / "catalogue.json")["books"]}), "عنوان أصلي")
        for table in ("author_book", "coauthor_book"):
            check(
                not c.execute(
                    "select 1 from "
                    + table
                    + " x left join author a using(author_id) left join book b using(book_id) where b.book_id is null or a.author_id is null limit 1"
                ).fetchone(),
                "علاقة يتيمة " + table,
            )
        aa, cc = lookups(books, m)
        for data, query in [
            (aa, "select * from author where author_id=?"),
            (cc, "select * from category where category_id=?"),
        ]:
            for i, want in data.items():
                check(c.execute(query, (i,)).fetchone() == want, "اسم أو تصنيف " + str(i))
        cat = read(root / "catalogue.json")
        for table in ("book", "author"):
            k = table + "s"
            pairs = list(
                c.execute(
                    "select {0}_id,{0}_name from {0} where {0}_id<? order by 1".format(table),
                    (FLOOR,),
                )
            )
            check(
                cat[k] == [list(x) for x in pairs]
                and len(pairs) == cat[k + "_count"]
                and sum(x[0] for x in pairs) == cat[k + "_sum"],
                k,
            )
        check(
            version_rows(root)
            == [
                list(r)
                for r in c.execute(
                    "select book_id,major_ondisk,minor_ondisk from book where major_ondisk>0 order by book_id"
                )
            ],
            "إصدارات",
        )
        for i, b in books.items():
            if i not in got:
                continue
            bid = got[i]
            key, raw, kind, state = a.execute(
                "select identity,raw,kind,state from entries where sid=?", (i,)
            ).fetchone()
            actual = c.execute("select " + COLUMNS + " from book where book_id=?", (bid,)).fetchone()
            expected, aids = native(b, m, kind)
            if (
                key != dump(b["key"])
                or raw != dump(b)
                or state != status(kind, b)
                or actual != expected
                or sorted(aids)
                != [
                    x
                    for x, in c.execute(
                        "select author_id from author_book where book_id=? order by 1", (bid,)
                    )
                ]
            ):
                result["differences"].append(i)
            fmt, pages, toc, errors = content(b, run.src)
            check(fmt == kind and (kind or not errors), i)
            if "pdf" in b["local"]:
                check(digest(root / "abl/pdf" / (str(bid) + ".pdf")) == b["local"]["pdf"][1], i)
            path = pagepath(root, bid)
            if kind:
                result["readable"].append([i, bid, len(pages)])
                check(
                    tuple(tuple(x) for x in pages)
                    == tuple(
                        a.execute(
                            "select n,label,body,foot,attachment from pages where bid=? order by n",
                            (bid,),
                        )
                    ),
                    i,
                )
                titles = list(
                    a.execute("select id,n,parent,title from toc where bid=? order by id", (bid,))
                )
                if toc:
                    check(titles == sorted(map(tuple, toc)), i)
                with conn(path) as p:
                    integrity(p)
                    check(
                        list(p.execute("select id,part,page,number from page order by id"))
                        == [
                            (n, volume(b) or "1", int(l.strip()) if l.strip().isdigit() else n, n)
                            for n, l, *_ in pages
                        ],
                        i,
                    )
                    check(
                        list(p.execute("select id,page,parent from title order by id"))
                        == [x[:3] for x in titles],
                        i,
                    )
            else:
                result["unavailable"].append(i)
                check(
                    not path.exists()
                    and not a.execute("select 1 from pages where bid=?", (bid,)).fetchone(),
                    i,
                )
    check(result["unavailable"] == info["no_text"], "تغير المحتوى")
    selected = {r[0] for r in result["readable"][:5]}
    if selected:
        with tempfile.TemporaryDirectory() as temp:
            dst = Path(temp)
            for subset in [{min(selected)}, selected, selected]:
                s = export(root, dst, subset)
                check(not s["failed"] and s["processed"] == len(subset), s)
                data = (dst / "index.csv").read_bytes()
                rows = list(csv.reader(data.decode("utf-8-sig").splitlines()))
                check(
                    data.startswith(b"\xef\xbb\xbf")
                    and len(rows) == len(subset) + 1
                    and rows[0] == HEAD,
                    "CSV",
                )
                for f in dst.glob("*.txt"):
                    check("=== الجزء " in f.read_text(encoding="utf8"), "TXT")
            check(s["resumed"] == len(selected) == len(list(dst.glob("*.txt"))), "استئناف")
            result["export_test"] = sorted(selected)
    result["passed"] = not any(result[k] for k in ("missing", "extra", "differences", "errors"))
    result.update(
        integrity="ok",
        foreign_key_errors=0,
        protected_hashes=True,
        schema_equal=True,
        pages=sum(r[2] for r in result["readable"]),
        native_index="pending",
    )
    return result

"""Read a consistent local snapshot. No source database is opened in place."""

from collections import defaultdict, Counter
from pathlib import Path
import json
import re
import sqlite3
import tempfile
import zstandard
from abl_bridge.core import check, conn, digest, dump, integrity, schema, snapshot, no_link


def describe(path):
    with conn(path) as c:
        bad = integrity(c, False)
        tables = {}
        for typ, name, _, sql in schema(c):
            if typ != "table":
                continue
            key = '"' + name.replace('"', '""') + '"'
            tables[name] = {
                "rows": c.execute("select count(*) from " + key).fetchone()[0],
                "columns": c.execute("pragma table_xinfo(" + key + ")").fetchall(),
                "foreign_keys": c.execute("pragma foreign_key_list(" + key + ")").fetchall(),
                "indexes": c.execute("pragma index_list(" + key + ")").fetchall(),
            }
        return dict(
            schema=schema(c),
            tables=tables,
            integrity="ok",
            foreign_key_errors=dict(Counter(r[0] + " -> " + r[2] for r in bad)),
        )


def collect(src, tmp):
    root = tmp / "db"
    paths = {p.name: snapshot(p, root) for p in sorted((src / "db").glob("*.db"))}
    check("app.db" in paths, "app.db")
    return paths


def asdict(c, q):
    cur = c.execute(q)
    names = [x[0] for x in cur.description]
    for row in cur:
        yield dict(zip(names, row))


def records(db, src):
    with conn(db) as c:
        excluded = list(
            c.execute(
                "select id,status,deleted_at from books where status is not 'published' or deleted_at is not null order by id"
            )
        )
        books = {}
        for b in asdict(
            c,
            """select b.id,b.v3_id,b.page_count,b.isbn,b.volume_number,b.printing_batch_no,
            b.print_year,b.publisher_id,p.name as publisher,t.title,t.volume_label,t.printery
            from books b left join book_translations t on b.id=t.book_id and t.language_id='ar'
            left join publisher_translations p on p.publisher_id=b.publisher_id and p.language_id='ar'
            where b.status='published' and b.deleted_at is null order by b.id""",
        ):
            i = b["id"]
            check(i not in books and i > 0 and b["title"], "عنوان أو معرّف غير صالح " + str(i))
            b.update(
                order=len(books) + 1, people=[], categories=[], translations=[], files=[], local={}
            )
            b["key"] = [i, b["printing_batch_no"], b["volume_number"], b["volume_label"]]
            books[i] = b
        check(
            books
            and len(books) + len(excluded) == c.execute("select count(*) from books").fetchone()[0],
            "عدد الكتب",
        )
        for t in asdict(
            c,
            "select book_id,title,language_id,volume_label,printery from book_translations where language_id!='ar' order by 1,3",
        ):
            if t["book_id"] in books:
                books[t["book_id"]]["translations"].append(t)
        for a in asdict(
            c,
            """select x.book_id,x.id as link,x.contributor_id as id,x.display_name,x.weight,
             r.slug as role,rt.name as role_name,t.name,t.era,y.died_at
             from book_contributors x left join contributors y on y.id=x.contributor_id
             left join contributor_translations t on t.contributor_id=y.id and t.language_id=(
             select language_id from contributor_translations where contributor_id=y.id
             order by language_id='ar' desc,language_id limit 1)
             left join contributions r on r.id=x.contribution_id
             left join contribution_translations rt on rt.contribution_id=r.id and rt.language_id='ar'
             where x.deleted_at is null order by x.book_id,x.weight,x.id""",
        ):
            i = a.pop("book_id")
            if i in books:
                check(a["name"] and a["role"], "مرجع مساهم ناقص " + str(i))
                books[i]["people"].append(a)
        for a in asdict(
            c,
            """select x.book_id,x.category_id as id,x.weight,y.weight as category_order,
            y.parent_id,t.name from book_categories x left join categories y on y.id=x.category_id
            left join category_translations t on t.category_id=y.id and t.language_id='ar'
            order by x.book_id,x.weight,y.weight,x.category_id""",
        ):
            i = a.pop("book_id")
            if i in books:
                check(a["name"], "تصنيف ناقص " + str(i))
                books[i]["categories"].append(a)
        local = {}
        for folder, ext in [("book", "zstd"), ("abx", "abx"), ("pdf", "pdf")]:
            for p in (src / folder).glob("*." + ext):
                no_link(p.parent)
                no_link(p)
                local[folder + "/" + p.name] = p
        used = set()
        for f in asdict(
            c,
            """select a.book_id,a.context,a.weight,a.file_id,f.filename,f.size,f.hash
            from book_attachments a join files f on f.id=a.file_id where f.deleted_at is null
            order by a.book_id,a.weight,a.file_id""",
        ):
            i = f.pop("book_id")
            if i not in books:
                continue
            b = books[i]
            b["files"].append(f)
            name = f["filename"]
            if name in local:
                check(name in ("book/%s.zstd" % i, "abx/%s.abx" % i, "pdf/%s.pdf" % i), name)
                p = local[name]
                if f["size"] == p.stat().st_size:
                    b["local"][p.suffix[1:]] = [name, digest(p)]
                    used.add(name)
        unmatched = sorted(set(local) - used)
    return books, excluded, unmatched


def zpages(path, temp):
    dest = temp / "pages.db"
    with path.open("rb") as f, dest.open("wb") as out:
        zstandard.ZstdDecompressor().copy_stream(f, out)
    with conn(dest) as c:
        integrity(c)
        data = list(
            c.execute("select id,number,label,attachment_page_label from pages order by number,id")
        )
        seq = {r[0]: i for i, r in enumerate(data, 1)}
        nodes = {}
        groups = defaultdict(list)
        for i, page, parent, raw in c.execute(
            "select id,page_id,parent_id,properties from page_contents order by page_id,weight,id"
        ):
            obj = json.loads(raw)
            check(
                obj["_type"] in ("heading", "text", "ref", "poem", "footnote"),
                "نوع محتوى غير مدعوم " + str(obj["_type"]),
            )
            check(page in seq, page)
            nodes[i] = (page, parent, obj)
            groups[page].append(i)
        pages = []
        for page, num, label, attachment in data:
            body, foot = [], []
            for i in groups[page]:
                _, parent, obj = nodes[i]
                if obj["_type"] != "text":
                    continue
                isfoot = False
                visits = set()
                while parent is not None:
                    check(parent not in visits, "حلقة في النص")
                    visits.add(parent)
                    pid, parent, ancestor = nodes[parent]
                    check(pid == page, "مرجع صفحة")
                    isfoot |= ancestor["_type"] == "footnote"
                (foot if isfoot else body).append(obj["Content"])
            pages.append([seq[page], label or str(num), "\n".join(body), "\n".join(foot), attachment])
        toc = [
            [i, seq[p], par or 0, title]
            for i, p, par, title in c.execute(
                "select id,page_id,parent_id,title from page_content_references order by weight,id"
            )
        ]
    return pages, toc


def abxpages(path):
    s = path.read_text(encoding="utf-8-sig")
    check(re.search(r"<\s*/\s*الكتاب\s*>\s*$", s), "ملف ABX مبتور")
    parts = re.split(r"<\s*صفحة\s*>\s*([^<>]*)\s*<\s*/\s*صفحة\s*>", s)
    pages, toc = [], []

    def clean(x):
        return re.sub(
            r"<\s*/?\s*(?:لغة النص|ملحق|شعر|الكتاب|فهرس الموضوعات)\s*(?:=[^<>]*)?>", "", x
        ).strip()

    for label, x in zip(parts[1::2], parts[2::2]):
        n = len(pages) + 1
        note = r"<\s*هامش\s*>(.*?)<\s*/\s*هامش\s*>"
        foot = "\n".join(clean(y) for y in re.findall(note, x, re.S))
        body = clean(re.sub(note, "", x, flags=re.S))
        for t in re.findall(r"<\s*فهرس الموضوعات[^>]*>(.*?)<\s*/\s*فهرس الموضوعات\s*>", x, re.S):
            toc.append([len(toc) + 1, n, 0, clean(t)])
        pages.append([n, label.strip(), body, foot, None])
    return pages, toc


def content(b, src):
    errors = []
    for kind in ("zstd", "abx"):
        if kind not in b["local"]:
            continue
        rel, sha = b["local"][kind]
        path = src / rel
        try:
            check(digest(path) == sha, rel)
            with tempfile.TemporaryDirectory() as tmp:
                pages, toc = zpages(path, Path(tmp)) if kind == "zstd" else abxpages(path)
            check(
                len(pages) == b["page_count"] and any((r[2] + r[3]).strip() for r in pages),
                "عدد الصفحات أو النص",
            )
            return kind, pages, toc, errors
        except Exception as e:
            errors.append(kind + " " + str(e))
    return "", [], [], errors


def inspect_source(src):
    with tempfile.TemporaryDirectory() as tmp:
        paths = collect(src, Path(tmp))
        dbs = {k: describe(v) for k, v in paths.items()}
        books, excluded, unmatched = records(paths["app.db"], src)
    return books, dict(databases=dbs, excluded=excluded, unmatched=unmatched)

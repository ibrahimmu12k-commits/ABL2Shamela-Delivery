"""Only called by the embedded runtime after engine initialization."""

from .core import check, conn, read, save, pagepath, signature
from .model import details
import json
import sqlite3
from contextlib import closing


def card(b, state):
    desc = details(b)
    fields = [
        ("الكتاب", b["title"]),
        ("المؤلف", desc[0]),
        ("الوفاة أو العصر", desc[1]),
        ("المحقق", desc[2]),
        ("الطبعة", desc[3]),
        ("الجزء", desc[4]),
        ("التصنيف", desc[5]),
        ("الناشر", b["publisher"]),
        ("سنة الطبع", b["print_year"]),
        ("المحتوى", state),
    ]
    return "\n".join(k + ": " + str(v) for k, v in fields if v)


def ro(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30))


def build(root, engine, progress, stopped):
    config = root / "abl/index.json"
    state = read(config)
    if state["complete"]:
        return
    importer = engine.Importer
    with ro(root / "master.db") as master, conn(root / "abl/bridge.db") as data:
        authors = list(
            master.execute(
                "select author_id,author_name,death_number,death_text from author order by author_id"
            )
        )
        books = list(
            master.execute(
                "select book_id,book_name,book_date,main_author,major_ondisk,group_order,meta_data from book order by book_id"
            )
        )
        names = {i: name for i, name, _, _ in authors}
        expected = {bid for bid, in data.execute("select bid from entries")}
        check(expected.issubset({r[0] for r in books}), "تغيّر الفهرس أثناء التشغيل")
        version = signature([[r[0] for r in authors], [r[0] for r in books]])
        check(state.get("version", version) == version, "تغيّرت قائمة الفهرسة. راجع تقرير التشغيل")
        state["version"] = version
        full = len(books) + len(authors)
        for start in range(state["authors"], len(authors), 250):
            if stopped():
                return
            batch = authors[start : start + 250]
            for i, name, death, era in batch:
                importer.addAuthor(dict(id=i, name=name, date=death or 99999, biography=era or name))
            importer.commitAuthors()
            state["authors"] = start + len(batch)
            save(config, state)
            progress(state["authors"], full)
        while state["books"] < len(books):
            if stopped():
                return
            start = state["books"]
            batch = books[start : start + 200]
            texts = []
            for bid, title, date, aid, on_disk, order, meta in batch:
                name = names.get(aid) or ""
                hint = ""
                info = title + "\n" + name
                if bid in expected:
                    raw, label, kind = data.execute(
                        "select raw,state,kind from entries where bid=?", (bid,)
                    ).fetchone()
                    b = json.loads(raw)
                    check(
                        b["title"] == title
                        and bool(kind) == bool(on_disk)
                        and json.loads(meta)["abl2s"] == b["id"],
                        title,
                    )
                    name = details(b)[0] or name
                    hint = " • ".join(filter(None, [b["printing_batch_no"], details(b)[4], label]))
                    info = card(b, label)
                if on_disk:
                    check(pagepath(root, bid).exists(), bid)
                    texts.append((bid, meta))
                importer.addBook(
                    {
                        "id": bid,
                        "name": title,
                        "author_names": name,
                        "bibliography": info,
                        "hint": hint,
                        "date": date or 99999,
                        "author": aid,
                        "book_up": 0,
                        "group": bid,
                        "group_order": order or 1,
                    },
                    False,
                )
            importer.commitBookMeta()
            for bid, meta in texts:
                if bid in expected:
                    pages = list(
                        data.execute("select n,body,foot from pages where bid=? order by n", (bid,))
                    )
                    titles = list(
                        data.execute(
                            "select id,parent,title from toc where bid=? order by id", (bid,)
                        )
                    )
                else:
                    with ro(root / "user/custom_books_ext.db") as layers:
                        uid = json.loads(meta)["book_uid"]
                        pages = list(
                            layers.execute(
                                "select page_no,rendered_body,rendered_foot from layer4_rendered_pages where book_uid=? order by page_no",
                                (uid,),
                            )
                        )
                        titles = list(
                            layers.execute(
                                "select entry_order,parent_order,title_text from book_toc_entries where book_uid=? order by entry_order",
                                (uid,),
                            )
                        )
                with conn(pagepath(root, bid)) as page_db:
                    check(
                        pages
                        and [x[0] for x in pages]
                        == [x[0] for x in page_db.execute("select id from page order by id")],
                        bid,
                    )
                engine.deleteBooks([bid])
                obj = engine.Book(bid)
                for n, body, foot in pages:
                    text = {}
                    if body:
                        text["body"] = body
                    if foot:
                        text["foot"] = foot
                    obj.updatePage(n, text or {"body": " "})
                for i, parent, title in titles:
                    obj.updateTitle(i, {"body": title, "parent": parent or 0})
                obj.commitBook()
                importer.commitBooks()
            state["books"] += len(batch)
            save(config, state)
            progress(len(authors) + state["books"], full)
        state["complete"] = True
        save(config, state)

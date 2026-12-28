"""Local UTF-8 export with content-verified restart."""

from pathlib import Path
import csv
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
from .core import atom, save, read, check, digest, conn
from .model import details, volume

HEAD = [
    "المعرف",
    "العنوان",
    "المؤلف",
    "الوفاة أو العصر",
    "المحقق",
    "الطبعة",
    "الجزء/المجلد",
    "التصنيف",
    "الترتيب",
    "اسم الملف",
    "الحالة",
    "الناشر",
    "سنة الطبع",
    "رقم المجلد",
    "معرف الشاملة",
]


def units(s):
    return len(str(s).encode("utf-16-le")) // 2


def basename(folder, title, sid):
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', " ", title)
    text = " ".join(text.split()).strip(". ")
    if re.match(r"^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", text, re.I):
        text = "_" + text
    suffix = " [" + str(sid) + "]"
    left = 239 - units(folder.resolve()) - 1 - units(suffix + ".txt")
    check(left > 0, "مسار التصدير طويل")
    text = (text or "_")[:left]
    while units(text) > left:
        text = text[:-1]
    return text.rstrip(". ") + suffix


def safe(x):
    if isinstance(x, str) and x.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + x
    return x


def writefile(p, sha, src=None, data=None):
    check(not p.is_symlink(), "مسار مرتبط")
    if p.exists():
        check(digest(p) == sha, "ملف موجود بمحتوى مختلف " + p.name)
        return False
    if data is not None:
        atom(p, data)
    else:
        with tempfile.NamedTemporaryFile(dir=str(p.parent), delete=False) as f:
            temp = Path(f.name)
        try:
            shutil.copyfile(str(src), str(temp))
            check(digest(temp) == sha, "بصمة PDF مختلفة")
            os.replace(str(temp), str(p))
        finally:
            if temp.exists():
                temp.unlink()
    check(digest(p) == sha, "فشل فحص الملف")
    return True


def export(root, folder, ids=None, progress=lambda a, b: None, stop=lambda: False):
    folder = Path(folder).resolve()
    check(
        root.parent.resolve() != folder and root.parent.resolve() not in folder.parents,
        "اختر مجلداً خارج الشاملة",
    )
    from .core import SOURCE

    check(
        SOURCE.parent.resolve() != folder and SOURCE.parent.resolve() not in folder.parents,
        "اختر مجلداً خارج المصدر",
    )
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / "index.csv"
    record = folder / "ABL-export.json"
    check(units(record) < 240, "مسار طويل")
    check(
        not record.exists() or read(record).get("format") == "ABL2S-1", "ملف تقرير موجود خارج الحزمة"
    )
    check(
        not out.exists()
        or (
            record.exists()
            and read(record).get("format") == "ABL2S-1"
            and digest(out) in (read(record).get("csv"), read(record).get("previous"))
        ),
        "اختر مجلداً بلا فهرس خارجي أو معدّل",
    )
    state = dict(
        format="ABL2S-1", written=0, resumed=0, unavailable=0, failed=[], paused=False, processed=0
    )
    buf = io.StringIO(newline="")
    w = csv.writer(buf)
    w.writerow(HEAD)
    with conn(root / "abl/bridge.db") as c:
        rows = [
            (i, bid)
            for i, bid in c.execute("select sid,bid from entries order by sid")
            if ids is None or i in ids
        ]
        check(ids is None or len(rows) == len(ids), "تغيّر الاختيار")
        state["total"] = len(rows)
        for k, (i, bid) in enumerate(rows, 1):
            if stop():
                state["paused"] = True
                break
            raw, kind, label = c.execute(
                "select raw,kind,state from entries where sid=?", (i,)
            ).fetchone()
            b = json.loads(raw)
            names = []
            try:
                if not kind and "pdf" not in b["local"]:
                    state["unavailable"] += 1
                else:
                    base = basename(folder, b["title"], i)
                    changed = False
                    if kind:
                        text = []
                        for n, printed, body, foot in c.execute(
                            "select n,label,body,foot from pages where bid=? order by n", (bid,)
                        ):
                            text.append(
                                "=== الجزء {} — صفحة {} ===\n{}".format(
                                    volume(b) or "1", printed or n, body
                                )
                            )
                            if foot:
                                text.append("الحواشي\n" + foot)
                        check(len(text) > 0, "النص مفقود")
                        data = ("\n\n".join(text) + "\n").encode("utf-8")
                        name = base + ".txt"
                        changed = writefile(
                            folder / name, hashlib.sha256(data).hexdigest(), data=data
                        )
                        names.append(name)
                    if "pdf" in b["local"]:
                        name = base + ".pdf"
                        changed = (
                            writefile(
                                folder / name,
                                b["local"]["pdf"][1],
                                src=root / "abl/pdf" / (str(bid) + ".pdf"),
                            )
                            or changed
                        )
                        names.append(name)
                    state["written" if changed else "resumed"] += 1
                    label += " — " + ("تم" if changed else "سبق التحقق")
            except Exception as e:
                label = "تعذر: " + str(e)
                state["failed"].append([i, label])
            w.writerow(
                [
                    safe(x)
                    for x in [i, b["title"]]
                    + details(b)
                    + [
                        b["order"],
                        " | ".join(names),
                        label,
                        b["publisher"],
                        b["print_year"],
                        b["volume_number"],
                        bid,
                    ]
                ]
            )
            state["processed"] = k
            if k % 50 == 0 or k == len(rows):
                progress(k, len(rows))
    data = buf.getvalue().encode("utf-8-sig")
    state["csv"] = hashlib.sha256(data).hexdigest()
    previous = digest(out) if out.exists() else None
    save(record, dict(state, previous=previous))
    atom(out, data)
    save(record, state)
    return state

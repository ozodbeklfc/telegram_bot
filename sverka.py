"""
Сверка базы бота с CRM.

Берёт выгрузку из CRM (Excel или CSV: Агент | Код контрагента | День визита)
и сравнивает её с базой бота напрямую по адресу базы — JSON больше не нужен.
Сравнение по тройке: агент + код + день.

    python sverka.py --db "АДРЕС_БАЗЫ" agents_db.xlsx

АДРЕС_БАЗЫ — DATABASE_PUBLIC_URL из Railway (Variables). База только читается.
Результат: sverka_ДАТА.xlsx рядом со скриптом.
Нужно: pip install asyncpg openpyxl
"""
import argparse, asyncio, collections, csv, os, sys
from datetime import datetime

W = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
DAYS = {d.lower(): d for d in W}
DAYS.update({"pazartesi": "Понедельник", "sali": "Вторник", "salı": "Вторник",
             "carsamba": "Среда", "çarşamba": "Среда", "persembe": "Четверг",
             "perşembe": "Четверг", "cuma": "Пятница", "cumartesi": "Суббота", "pazar": "Воскресенье"})
wk = lambda d: W.index(d) if d in W else 99


def norm(a, c, d):
    a = str(a or "").strip().upper()
    c = str(c or "").strip()
    d = str(d or "").strip()
    return a, c, DAYS.get(d.lower(), d)


def read_crm(path):
    if path.lower().endswith(".csv"):
        with open(path, encoding="utf-8-sig") as f:
            rows = list(csv.reader(f, delimiter=";"))
    else:
        import openpyxl
        ws = openpyxl.load_workbook(path, read_only=True, data_only=True).active
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
    return {norm(*r[:3]) for r in rows[1:] if r and len(r) >= 3 and r[0] and r[1]}


async def read_bot(url):
    import asyncpg
    for i in range(3):
        try:
            conn = await asyncpg.connect(url, timeout=60)
            break
        except Exception as e:
            print(f"Не подключился ({e}), попытка {i + 2} из 3...")
            await asyncio.sleep(3)
    else:
        sys.exit("Не удалось подключиться к базе. Проверьте адрес (DATABASE_PUBLIC_URL).")
    try:
        rows = await conn.fetch("SELECT agent, point_code, visit_day FROM attachments WHERE agent IS NOT NULL")
    finally:
        await conn.close()
    return {norm(r["agent"], r["point_code"], r["visit_day"]) for r in rows if r["point_code"]}


def build(cs, bs, out):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    both, onlyc, onlyb = cs & bs, cs - bs, bs - cs
    cd, bd = collections.defaultdict(set), collections.defaultdict(set)
    cag, bag = collections.defaultdict(set), collections.defaultdict(set)
    for a, c, d in cs: cd[(a, c)].add(d); cag[c].add(a)
    for a, c, d in bs: bd[(a, c)].add(d); bag[c].add(a)

    def why(a, c, other_days, other_agents, where):
        if (a, c) in other_days: return "Агент есть и там и там, дни разные"
        o = sorted(other_agents.get(c, set()) - {a})
        return f"Точка в {where} у другого агента: {', '.join(o)}" if o else f"Точки нет в {where} ни у кого"

    key = lambda r: (r[0], wk(r[2]), r[1])
    rc = [(a, c, d, why(a, c, bd, bag, "боте")) for a, c, d in sorted(onlyc, key=key)]
    rb = [(a, c, d, why(a, c, cd, cag, "CRM")) for a, c, d in sorted(onlyb, key=key)]
    diff = [(k[0], k[1], ", ".join(sorted(cd[k], key=wk)), ", ".join(sorted(bd[k], key=wk)))
            for k in sorted(set(cd) & set(bd)) if cd[k] != bd[k]]

    cnt = lambda s: collections.Counter(a for a, _, _ in s)
    cc, bc, mc, oc, ob = cnt(cs), cnt(bs), cnt(both), cnt(onlyc), cnt(onlyb)
    agents = []
    for a in sorted(set(cc) | set(bc)):
        u = cc[a] + bc[a] - mc[a]
        st = ("Совпадает" if not oc[a] and not ob[a] else "Нет в боте" if not ob[a]
              else "Нет в CRM" if not oc[a] else "Расходится")
        agents.append((a, cc[a], bc[a], mc[a], oc[a], ob[a], mc[a] / u if u else 1, st))
    br = collections.defaultdict(lambda: [0] * 5)
    for i, s in enumerate((cs, bs, both, onlyc, onlyb)):
        for a, _, _ in s: br[a[:2]][i] += 1

    wb = Workbook()
    H, HF, A = Font(name="Arial", bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F3A5F"), Font(name="Arial")

    def head(ws, r, names):
        for j, h in enumerate(names, 1):
            c = ws.cell(r, j, h); c.font = H; c.fill = HF
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    def sheet(title, names, data, widths, pct=None, text_col=None):
        ws = wb.create_sheet(title); head(ws, 1, names)
        for r in data: ws.append(list(r))
        for row in ws.iter_rows(min_row=2):
            for c in row: c.font = A
        for i, w in enumerate(widths, 1): ws.column_dimensions[get_column_letter(i)].width = w
        ws.freeze_panes = "A2"; ws.auto_filter.ref = f"A1:{get_column_letter(len(names))}{max(ws.max_row, 2)}"
        for col, fmt in ((pct, "0.0%"), (text_col, "@")):
            if col:
                for row in ws.iter_rows(min_row=2, min_col=col, max_col=col): row[0].number_format = fmt

    ws = wb.active; ws.title = "Сводка"
    ws["A1"] = f"Сверка CRM и базы бота · {datetime.now():%d.%m.%Y %H:%M}"
    ws["A1"].font = Font(name="Arial", bold=True, size=14)
    ws["A2"] = "Сравнение по тройке: агент + код контрагента + день визита"
    ws["A2"].font = Font(name="Arial", italic=True, color="666666")
    tot = [("Строк в CRM", len(cs)), ("Строк в базе бота", len(bs)), ("Совпадает полностью", len(both)),
           ("Есть только в CRM (нет в боте)", len(onlyc)), ("Есть только в боте (нет в CRM)", len(onlyb)),
           ("Совпадение, %", len(both) / len(cs | bs) if cs | bs else 1),
           ("Агентов всего", len(agents)), ("Агентов, у которых всё совпадает", sum(r[7] == "Совпадает" for r in agents)),
           ("Агентов с расхождениями", sum(r[7] != "Совпадает" for r in agents)),
           ("Пар агент+точка с разными днями", len(diff))]
    for i, (k, v) in enumerate(tot, 4):
        ws.cell(i, 1, k).font = A
        c = ws.cell(i, 2, v); c.font = Font(name="Arial", bold=True)
        c.number_format = "0.0%" if isinstance(v, float) else "#,##0"
    r0 = 4 + len(tot) + 2
    ws.cell(r0, 1, "По брендам").font = Font(name="Arial", bold=True, size=12)
    head(ws, r0 + 1, ["Бренд", "CRM", "Бот", "Совпало", "Только в CRM", "Только в боте", "Совпадение %"])
    for i, b in enumerate(sorted(br), r0 + 2):
        v = br[b]; ws.cell(i, 1, b).font = A
        for j, x in enumerate(v, 2): c = ws.cell(i, j, x); c.number_format = "#,##0"; c.font = A
        u = v[0] + v[1] - v[2]
        c = ws.cell(i, 7, v[2] / u if u else 1); c.number_format = "0.0%"; c.font = A
    ws.column_dimensions["A"].width = 40
    for l in "BCDEFG": ws.column_dimensions[l].width = 15

    sheet("По агентам", ["Агент", "В CRM", "В боте", "Совпало", "Только в CRM", "Только в боте", "Совпадение %", "Статус"],
          sorted(agents, key=lambda r: (r[7] == "Совпадает", -(r[4] + r[5]), r[0])), [12, 10, 10, 10, 14, 14, 14, 16], pct=7)
    sheet("Только в CRM", ["Агент", "Код контрагента", "День визита", "Что с точкой в боте"], rc, [12, 22, 16, 60], text_col=2)
    sheet("Только в боте", ["Агент", "Код контрагента", "День визита", "Что с точкой в CRM"], rb, [12, 22, 16, 60], text_col=2)
    sheet("Разные дни", ["Агент", "Код контрагента", "Дни в CRM", "Дни в боте"], diff, [12, 22, 34, 34], text_col=2)
    wb.save(out)
    return tot


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("crm", help="выгрузка из CRM: xlsx или csv (Агент | Код | День)")
    ap.add_argument("--db", default=os.environ.get("DATABASE_URL"), help="адрес базы (DATABASE_PUBLIC_URL)")
    ap.add_argument("--out")
    a = ap.parse_args()
    if not a.db:
        sys.exit('Укажите адрес базы: --db "postgresql://..."')
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    print("Читаю CRM..."); cs = read_crm(a.crm)
    print("Читаю базу бота..."); bs = asyncio.run(read_bot(a.db))
    out = a.out or f"sverka_{datetime.now():%Y-%m-%d_%H%M}.xlsx"
    tot = build(cs, bs, out)
    print(f"\nГотово: {out}")
    for k, v in tot[:6] + tot[8:]:
        print(f"  {k}: {v:.1%}" if isinstance(v, float) else f"  {k}: {v}")


if __name__ == "__main__":
    main()

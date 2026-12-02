"""回溯對照組的比較表：把 result.json 印成終端機可以直接貼的表格（`twradar compare`）。"""
from __future__ import annotations

import unicodedata


def _w(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in s)


def _l(s: str, n: int) -> str:
    return s + " " * max(0, n - _w(s))


def _r(s: str, n: int) -> str:
    return " " * max(0, n - _w(s)) + s


def _n(v, fmt: str = "{:+.1f}") -> str:
    return "—" if v is None else fmt.format(v)


def render(r: dict, slots: tuple = ("20排序", "30排序")) -> str:
    c = r.get("config") or {}
    res = r.get("results") or []
    out = [f"回溯 {c.get('start')}～{c.get('end')}，樣本外從 {c.get('split')} 起；第一組是目前設定，其餘是對照組", ""]
    nw = max([_w(x["name"]) for x in res] + [8]) + 2

    # 一、投資組合（挑最強 N 份）
    for k in slots:
        out.append(f"── {k[:2]} 份挑最強（總報酬、最大回落、樣本內／外報酬、持股比例、兩因子 α 的 t 值）──")
        out.append(_l("", nw) + "".join(_r(h, w) for h, w in
                                         (("總報酬%", 10), ("回落%", 9), ("內%", 9), ("外%", 9), ("持股%", 8), ("全期t", 7), ("外t", 7))))
        base = None
        for x in res:
            p = (x.get("portfolio") or {}).get(k) or {}
            a = (x.get("alpha") or {}).get(k) or {}
            tf = ((a.get("全期") or {}).get("multi") or {}).get("tAlpha")
            to = ((a.get("樣本外") or {}).get("multi") or {}).get("tAlpha")
            row = (_n(p.get("total")), _n(p.get("maxDD")), _n(p.get("in")), _n(p.get("out")),
                   _n(p.get("exposure"), "{:.0f}"), _n(tf, "{:.2f}"), _n(to, "{:.2f}"))
            mark = ""
            if base is None:
                base = p
            elif p and base:
                win = all((p.get(m) or -1e9) > (base.get(m) or -1e9) for m in ("in", "out"))
                mark = "  ← 內外都贏" if win else ""
            out.append(_l(x["name"], nw) + "".join(_r(v, w) for v, w in zip(row, (10, 9, 9, 9, 8, 7, 7))) + mark)
        out.append("")

    # 二、每筆交易（不管資金限制）
    out.append("── 每筆交易（不管資金限制）：筆數、勝率、平均報酬、獲利因子；樣本內｜樣本外 ──")
    hdr = (("筆", 6), ("勝%", 7), ("均%", 7), ("PF", 6))
    out.append(_l("", nw) + "".join(_r(h, w) for h, w in hdr) + "  ｜" + "".join(_r(h, w) for h, w in hdr))
    for x in res:
        t = x.get("trades") or {}
        cells = []
        for s in ("樣本內", "樣本外"):
            b = t.get(s) or {}
            cells.append("".join(_r(v, w) for v, w in zip(
                (_n(b.get("n"), "{}"), _n(b.get("win"), "{:.1f}"), _n(b.get("meanRet"), "{:+.2f}"), _n(b.get("profitFactor"), "{:.2f}")),
                (6, 7, 7, 6))))
        out.append(_l(x["name"], nw) + cells[0] + "  ｜" + cells[1])
    out.append("")
    out.append("看法：對照組要在 20、30 份的樣本內和樣本外都贏過第一組（標「內外都贏」），相鄰門檻也一致，才值得改預設；"
               "|t| ≥ 2 才算有證據。")
    return "\n".join(out)

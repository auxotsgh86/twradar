"""實盤追蹤（紙上投資組合）：從上線那天起，每天收盤後照目前的規則下單，事後不能改。

為什麼要有這個
- 回溯分析再怎麼小心，規則都是看過那段歷史才定的；只有「上線之後」的成績完全沒有被調參數污染。
- 這裡記下的每一筆都是當天收盤時就決定、隔天開盤成交，之後不會重算、不會因為規則改版而改寫。

做法（和回溯分析的投資組合模擬相同）
- 資金分成 10／20／30 份三本帳，各自獨立；起始資產都是 1。
- 每天收盤後（判定日 d，只用 d 以前的資料）：
  1. 持有中的股票照目前規則判定，出現「出場」→ 隔天開盤賣出（不做減碼與加碼，每檔一次買進、一次賣出）。
  2. 股票池（與模型追蹤相同：每季依成交金額排名的大型、中型、上櫃，另加觀察清單）中未持有、燈號「上車」的股票，
     依分數（法人 5 日累計買超 ÷ 成交量）由高到低，填滿空出的份數 → 隔天開盤買進，每份＝當時總資產 ÷ 份數。
- 隔天開盤成交：賣出先、買進後；停牌沒有開盤價的，賣單留到下一個有成交的日子，買單取消。
- 計價用還原股價（除權息不會讓資產憑空減少）；手續費、證交稅依設定扣除。
- 對照：同一天開始持有 0050（還原股息）。
- 熔斷：每本帳從高點回落 ≥ 15% 時不下新的買單（持有中的照規則出場）；同步維護一條「假設無熔斷、照常買賣」的影子資金曲線，
  當影子曲線回到它自己高點的 −10% 以內（或組合本身回到 −10% 以內）即恢復上車並重設高點，避免出清成現金後永久死鎖。
- 處置股：收盤判定時若標的於次一開盤日處於處置期間（分盤撮合、預收款券），直接自買單與候補剔除；注意股保留並加警示。
- 只從「上線後」的日子往後記錄：補抓歷史資料時不記（見 jobs.Crawler.track）。
"""
from __future__ import annotations

from datetime import timedelta

from .analysis import DEFAULT_RULES, evaluate
from .backtest import BREAKER, BTConfig, History, breaker_step, rank_universe
from .dates import to_date
from .db import DB
from .tracking import WARMUP, _back, _quarter_start, _trading, rules_version

BOOKS = (10, 20, 30, 1020)
# 帳本編號 ≥ 1000 是對照帳本：份數＝編號 % 1000，另外不上車某些股票組（股票組剛好是這些組合時跳過）
# cap：某股票組（持股＋新買單）最多佔幾成
VARIANTS = {1020: {"label": "20 份・不上中型", "skip": [("中型",)]},
            2020: {"label": "20 份・中型最多 1/3", "cap": [("中型", 1 / 3)]}}


def slots_of(book: int) -> int:
    return book % 1000


def label_of(book: int) -> str:
    return (VARIANTS.get(book) or {}).get("label") or f"{slots_of(book)} 份"


def _pick(book: int, ordered: list, keep: set, uni: dict, free: int) -> tuple[list, list]:
    """依序挑 free 檔；有股票組上限的帳本，持股（keep）＋已挑的該組檔數不能超過上限。回傳 (挑中, 其餘)。"""
    caps = {g: max(1, int(slots_of(book) * f + 1e-9)) for g, f in (VARIANTS.get(book) or {}).get("cap", [])}
    if not caps:
        return ordered[:max(0, free)], ordered[max(0, free):]
    cnt = {g: sum(g in (uni.get(cd) or ()) for cd in keep) for g in caps}
    took, rest = [], []
    for it in ordered:
        tags = uni.get(it[1]) or ()
        if len(took) < free and all(not (g in tags and cnt[g] >= n) for g, n in caps.items()):
            took.append(it)
            for g in caps:
                cnt[g] += g in tags
        else:
            rest.append(it)
    return took, rest


def _skipped(book: int, tags) -> bool:
    ts = set(tags or ())
    return any(ts == set(k) for k in (VARIANTS.get(book) or {}).get("skip", []))
BENCH = "0050"
BACKUP_N = 3              # 每日每本帳保留前 3 檔候補上車股（清單買不到時照順序遞補）


def _score(rec: dict) -> float | None:
    f5, t5, v5 = rec.get("foreign5d"), rec.get("trust5d"), rec.get("vol5")
    if not v5 or (f5 is None and t5 is None):
        return None
    return ((f5 or 0) + (t5 or 0)) / (v5 * 5) * 100


def _universe(db: DB, S: dict, trading: list[str], d: str) -> dict[str, set[str]]:
    u = {c: set(t) for c, t in rank_universe(db, _quarter_start(trading, d), BTConfig("", "", "")).items()}
    for w in S.get("watchlist") or []:
        u.setdefault(w["code"], set()).add("觀察清單")
    return u


def _next_weekday(d: str) -> str:
    x = to_date(d) + timedelta(days=1)
    while x.weekday() >= 5:
        x += timedelta(days=1)
    return x.strftime("%Y%m%d")


def _disposals_for_next_open(db: DB, codes: list[str], d: str) -> dict[str, dict]:
    """回傳截至 d（含）已公告、且涵蓋次一開盤日的處置股（date <= d 避免未來資訊）。"""
    if not codes:
        return {}
    nwd = _next_weekday(d)
    hor = (to_date(d) + timedelta(days=5)).strftime("%Y%m%d")
    ph = ",".join("?" * len(codes))
    out: dict[str, dict] = {}
    for r in db.q(f"SELECT code, start, end, count, measure, reason FROM alerts "
                  f"WHERE kind='處置' AND date<=? AND start<=? AND end>=? AND code IN ({ph}) ORDER BY date",
                  (d, hor, nwd, *codes)):
        out[r["code"]] = {"start": r["start"], "end": r["end"], "count": r["count"],
                          "measure": r["measure"], "reason": r["reason"]}
    return out


def _last(hist: History, code: str, d: str, key: str = "close") -> float | None:
    """code 在 d（含）以前最近一個有成交日的還原價。"""
    a = hist.adj.get(code) or {}
    b = a.get(d)
    if b and b.get(key):
        return b[key]
    for x in reversed(hist.qd.get(code) or []):
        if x <= d and a.get(x) and a[x].get("close"):
            return a[x]["close"]
    return None


def _units(hist: History, pos, fee: float) -> float | None:
    """持股（以還原價計的單位數）。每天用當天載入的還原價重算：兩個日子之間的還原比例不會因為之後的除權息而改變。"""
    b = (hist.adj.get(pos["code"]) or {}).get(pos["entry_date"])
    px = b and (b.get("open") or b.get("close"))
    return pos["alloc"] / (px * (1 + fee)) if px else None


def started(db: DB) -> bool:
    return bool(db.one("SELECT 1 AS x FROM paper_nav LIMIT 1"))


def step(db: DB, S: dict, d: str, books=BOOKS) -> int:
    """處理到 d（含）為止還沒處理的交易日；第一次執行時從 d 開始。回傳處理的天數。已處理過的日子不會重算。"""
    trading = _trading(db)
    if d not in trading:
        return 0
    last = {r["book"]: r["d"] for r in db.q("SELECT book, MAX(date) AS d FROM paper_nav GROUP BY book")}
    todo = sorted({x for b in books for x in ([y for y in trading if last[b] < y <= d] if b in last else [d])})
    for x in todo:
        _day(db, S, trading, x, [b for b in books if last.get(b, "") < x])
    return len(todo)


def _eval_hold(hist: History, rec_fn, P: dict, S: dict, fee: float, d: str, cd: str, p: dict) -> dict | None:
    """收盤判定單一持有中部位；回傳 hold 結果（若當日無資料回傳 None）。"""
    r = rec_fn(cd)
    if r is None:
        return None
    f = hist.factor(cd, d) or 1.0
    u = _units(hist, p, fee)
    # 還原價買進成交價（不含手續費，profit_pct 會再計入買進手續費）
    cost = p["alloc"] / (u * (1 + fee)) if u else None
    a = hist.adj[cd]
    peak = max((a[x]["close"] for x in hist.qd[cd] if p["entry_date"] <= x <= d and a.get(x) and a[x].get("close")),
               default=r["close"])
    stock = {"code": cd, "holding": True, "cost": cost / f if cost else None, "buyDate": p["entry_date"]}
    sig = evaluate(dict(r, peakClose=peak / f), stock, P, S)
    return sig.get("hold") or {}


def _step_shadow(c, db: DB, book: int, d: str, prev: str | None, hist: History, rec_fn, P: dict, S: dict,
                 fee: float, tax: float, uni: dict, entry_fn, disp_next: dict,
                 s_pos_rows: list[dict], s_ord_rows: list[dict],
                 real_prev_nav, real_pos: dict, real_orders: list[dict]) -> tuple[float, float, float]:
    """推進單一帳本的無熔斷影子曲線（假設照常買賣），回傳 (s_eq, s_peak, s_dd)。"""
    s_prev = db.one("SELECT * FROM paper_shadow_nav WHERE book=? ORDER BY date DESC LIMIT 1", (book,))
    if s_prev is None:
        if real_prev_nav is not None:
            # 舊資料庫升級：以真實帳前一日狀態作為影子帳起點
            s_cash = real_prev_nav["cash"]
            s_base_peak = real_prev_nav["peak"] or real_prev_nav["equity"] or 1.0
            s_pos = {cd: {"book": book, "code": cd, "entry_date": p["entry_date"], "entry_px": p["entry_px"], "alloc": p["alloc"]}
                     for cd, p in real_pos.items()}
            s_orders = [{"book": book, "code": o["code"], "side": o["side"], "sig_date": o["sig_date"], "score": o["score"]}
                        for o in real_orders]
            for p in s_pos.values():
                c.execute("INSERT OR REPLACE INTO paper_shadow_pos(book,code,entry_date,entry_px,alloc) "
                          "VALUES(:book,:code,:entry_date,:entry_px,:alloc)", p)
            for o in s_orders:
                c.execute("INSERT OR REPLACE INTO paper_shadow_order(book,code,side,sig_date,score) "
                          "VALUES(:book,:code,:side,:sig_date,:score)", o)
        else:
            s_cash, s_base_peak, s_pos, s_orders = 1.0, 1.0, {}, []
    else:
        s_cash = s_prev["cash"]
        s_base_peak = s_prev["peak"] or s_prev["equity"] or 1.0
        s_pos = {r["code"]: dict(r) for r in s_pos_rows if r["book"] == book}
        s_orders = [dict(r) for r in s_ord_rows if r["book"] == book and r["sig_date"] < d]
    # 1. 影子開盤成交：賣出先、買進後
    s_open_px: dict[str, float] = {}
    for o in sorted(s_orders, key=lambda o: (o["side"] != "sell", -(o["score"] if o["score"] is not None else -1e9), o["code"])):
        raw = (hist.raw.get(o["code"]) or {}).get(d)
        bar = (hist.adj.get(o["code"]) or {}).get(d)
        ok = raw and bar and raw.get("close")
        if o["side"] == "sell":
            p = s_pos.get(o["code"])
            if p is None:
                c.execute("DELETE FROM paper_shadow_order WHERE book=? AND code=?", (book, o["code"]))
                continue
            if not ok:
                continue
            u = _units(hist, p, fee)
            s_cash += u * (bar["open"] or bar["close"]) * (1 - fee - tax) if u else 0.0
            c.execute("DELETE FROM paper_shadow_pos WHERE book=? AND code=?", (book, o["code"]))
            del s_pos[o["code"]]
        else:
            if ok and len(s_pos) < slots_of(book) and o["code"] not in s_pos:
                s_eq_open = s_cash + sum((_units(hist, p, fee) or 0) * (s_open_px[cd] if cd in s_open_px else (_last(hist, cd, prev or d) or 0))
                                         for cd, p in s_pos.items())
                alloc = min(s_cash, s_eq_open / slots_of(book))
                if alloc > 0:
                    s_cash -= alloc
                    p = {"book": book, "code": o["code"], "entry_date": d, "entry_px": raw["open"] or raw["close"], "alloc": alloc}
                    c.execute("INSERT OR REPLACE INTO paper_shadow_pos(book,code,entry_date,entry_px,alloc) "
                              "VALUES(:book,:code,:entry_date,:entry_px,:alloc)", p)
                    s_pos[o["code"]] = p
                    s_open_px[o["code"]] = bar["open"] or bar["close"]
        c.execute("DELETE FROM paper_shadow_order WHERE book=? AND code=? AND side=?", (book, o["code"], o["side"]))
    # 2. 影子收盤判定：持有中出場
    s_sells = 0
    s_pending = {r["code"] for r in db.q("SELECT code FROM paper_shadow_order WHERE book=?", (book,))}
    s_selling = set(s_pending)
    for cd, p in s_pos.items():
        if cd in s_pending:
            continue
        h = _eval_hold(hist, rec_fn, P, S, fee, d, cd, p)
        if h and h.get("light") == "exit":
            c.execute("INSERT OR REPLACE INTO paper_shadow_order(book,code,side,sig_date,score) VALUES(?,?,?,?,?)",
                      (book, cd, "sell", d, None))
            s_sells += 1
            s_selling.add(cd)
    # 3. 影子收盤計價
    s_held = sum((_units(hist, p, fee) or 0) * (_last(hist, cd, d) or 0) for cd, p in s_pos.items())
    s_eq = s_cash + s_held
    s_peak = max(s_base_peak, s_eq)
    s_dd = (s_eq / s_peak - 1) * 100 if s_peak else 0.0
    # 4. 影子收盤買單（無熔斷、同樣剔除次日處置股）
    s_free = slots_of(book) - len(s_pos) + s_sells
    s_cands = []
    for cd in uni:
        if cd in s_pos or cd in disp_next or _skipped(book, uni.get(cd)):
            continue
        sig, sc = entry_fn(cd)
        if sig and sig["light"] == "go" and sig.get("rule") != "加碼":
            s_cands.append((-(sc if sc is not None else -1e9), cd, sc))
    s_take, _ = _pick(book, sorted(s_cands), set(s_pos) - s_selling, uni, s_free)
    for _, cd, sc in s_take:
        c.execute("INSERT OR REPLACE INTO paper_shadow_order(book,code,side,sig_date,score) VALUES(?,?,?,?,?)",
                  (book, cd, "buy", d, sc))
    c.execute("INSERT OR REPLACE INTO paper_shadow_nav(book,date,equity,cash,npos,peak) VALUES(?,?,?,?,?,?)",
              (book, d, s_eq, s_cash, len(s_pos), s_peak))
    return s_eq, s_peak, s_dd


def _day(db: DB, S: dict, trading: list[str], d: str, books: list[int]) -> None:
    P = {**DEFAULT_RULES, **{p["id"]: p["value"] for p in S["params"]}}
    fee, tax = P.get("feePct", 0.1425) / 100, P.get("taxPct", 0.3) / 100
    ver = rules_version(S)
    uni = _universe(db, S, trading, d)
    pos_rows = [dict(r) for r in db.q("SELECT * FROM paper_pos")]
    ord_rows = [dict(r) for r in db.q("SELECT * FROM paper_order")]
    s_pos_rows = [dict(r) for r in db.q("SELECT * FROM paper_shadow_pos")]
    s_ord_rows = [dict(r) for r in db.q("SELECT * FROM paper_shadow_order")]
    since = min([_back(trading, d, WARMUP), *(r["entry_date"] for r in pos_rows), *(r["entry_date"] for r in s_pos_rows)])
    i = trading.index(d)
    prev = trading[i - 1] if i else None
    codes = sorted(set(uni) | {r["code"] for r in pos_rows} | {r["code"] for r in ord_rows}
                   | {r["code"] for r in s_pos_rows} | {r["code"] for r in s_ord_rows} | {BENCH})
    hist = History(db, codes, d, since=min(since, prev or d))
    recs: dict[str, dict] = {}

    def rec(code):
        if code not in recs:
            r = hist.rec(code, d, P) if (hist.raw.get(code) or {}).get(d) else None
            recs[code] = r if r and r.get("close") is not None else None
        return recs[code]
    entry_sig: dict[str, tuple] = {}

    def entry(code):   # 未持有時的判定（三本帳共用）
        if code not in entry_sig:
            r = rec(code)
            sig = evaluate(r, {"code": code}, P, S) if r else None
            entry_sig[code] = (sig, _score(r) if r else None)
        return entry_sig[code]

    names = {r["code"]: r["name"] for r in db.q(f"SELECT code, name FROM quotes WHERE date=? AND code IN ({','.join('?' * len(codes))})",
                                                (d, *codes))}
    disp_next = _disposals_for_next_open(db, list(uni), d)
    for cd in uni:      # 先算好（不佔資料庫鎖）
        entry(cd)
    nav_rows, logs, book_backups = [], [], {}
    with db.tx() as c:
        for book in books:
            pos = {r["code"]: r for r in pos_rows if r["book"] == book}
            orders = [r for r in ord_rows if r["book"] == book and r["sig_date"] < d]
            prev_nav = db.one("SELECT * FROM paper_nav WHERE book=? ORDER BY date DESC LIMIT 1", (book,))
            # 先推進影子資金曲線（假設無熔斷、照常買賣），供今日收盤熔斷解除判斷
            _, _, s_dd = _step_shadow(c, db, book, d, prev, hist, rec, P, S, fee, tax, uni, entry, disp_next,
                                      s_pos_rows, s_ord_rows, prev_nav, pos, orders)
            cash = prev_nav["cash"] if prev_nav else 1.0
            # 1. 開盤成交：賣出先
            open_px: dict[str, float] = {}
            for o in sorted(orders, key=lambda o: (o["side"] != "sell", -(o["score"] if o["score"] is not None else -1e9), o["code"])):
                raw = (hist.raw.get(o["code"]) or {}).get(d)
                bar = (hist.adj.get(o["code"]) or {}).get(d)
                ok = raw and bar and raw.get("close")
                if o["side"] == "sell":
                    p = pos.get(o["code"])
                    if p is None:
                        c.execute("DELETE FROM paper_order WHERE book=? AND code=?", (book, o["code"]))
                        continue
                    if not ok:
                        continue          # 停牌：留到下一個有成交的日子
                    u = _units(hist, p, fee)
                    got = u * (bar["open"] or bar["close"]) * (1 - fee - tax) if u else 0.0
                    cash += got
                    logs.append((book, d, o["code"], "賣出", raw["open"] or raw["close"], got, round((got / p["alloc"] - 1) * 100, 2),
                                 o["rule"], o["why"], o["sig_date"], ver))
                    c.execute("DELETE FROM paper_pos WHERE book=? AND code=?", (book, o["code"]))
                    del pos[o["code"]]
                else:
                    if not ok or len(pos) >= slots_of(book) or o["code"] in pos:
                        logs.append((book, d, o["code"], "未成交", None, 0.0, None, o["rule"],
                                     "停牌或無開盤價" if not ok else "沒有空的份數", o["sig_date"], ver))
                    else:
                        eq = cash + sum((_units(hist, p, fee) or 0) * (open_px[cd] if cd in open_px else (_last(hist, cd, prev or d) or 0))
                                        for cd, p in pos.items())
                        alloc = min(cash, eq / slots_of(book))
                        if alloc > 0:
                            cash -= alloc
                            p = {"book": book, "code": o["code"], "entry_date": d, "entry_px": raw["open"] or raw["close"],
                                 "alloc": alloc, "score": o["score"], "rule": o["rule"], "why": o["why"], "sig_date": o["sig_date"]}
                            c.execute("INSERT INTO paper_pos(book,code,entry_date,entry_px,alloc,score,rule,why,sig_date) "
                                      "VALUES(:book,:code,:entry_date,:entry_px,:alloc,:score,:rule,:why,:sig_date)", p)
                            pos[o["code"]] = p
                            open_px[o["code"]] = bar["open"] or bar["close"]
                            logs.append((book, d, o["code"], "買進", p["entry_px"], alloc, None, o["rule"], o["why"], o["sig_date"], ver))
                c.execute("DELETE FROM paper_order WHERE book=? AND code=? AND side=?", (book, o["code"], o["side"]))
            # 2. 收盤判定：持有中的股票
            sells = 0
            pending = {r["code"] for r in db.q("SELECT code FROM paper_order WHERE book=?", (book,))}
            selling = set(pending)
            for cd, p in pos.items():
                if cd in pending:        # 賣單還沒成交（停牌）
                    continue
                h = _eval_hold(hist, rec, P, S, fee, d, cd, p)
                if h and h.get("light") == "exit":
                    c.execute("INSERT OR REPLACE INTO paper_order(book,code,side,sig_date,rule,why,score) VALUES(?,?,?,?,?,?,?)",
                              (book, cd, "sell", d, h.get("rule") or "", "、".join((h.get("reasons") or [])[:3]), None))
                    sells += 1
                    selling.add(cd)
            # 3. 收盤計價與熔斷（回落 ≥ 15% 停買；影子資金曲線或組合本身回到高點 −10% 以內即恢復）
            held = sum((_units(hist, p, fee) or 0) * (_last(hist, cd, d) or 0) for cd, p in pos.items())
            eq = cash + held
            if prev_nav and prev_nav["peak"]:
                base_peak = prev_nav["peak"]
            else:   # 舊紀錄沒有 peak：用歷史最高資產
                hi = db.one("SELECT MAX(equity) AS m FROM paper_nav WHERE book=?", (book,))["m"]
                base_peak = hi or eq
            prev_halted = bool(prev_nav and prev_nav["halted"])
            halted, peak = breaker_step(prev_halted, eq, base_peak, s_dd)
            # 4. 收盤判定：上車候選（次日處置股直接剔除，改由候補遞補），依分數填滿空出的份數（熔斷時不下新的買單）
            free = 0 if halted else slots_of(book) - len(pos) + sells
            cands, excluded = [], []
            for cd in uni:
                if cd in pos or _skipped(book, uni.get(cd)):
                    continue
                sig, sc = entry(cd)
                if sig and sig["light"] == "go" and sig.get("rule") != "加碼":
                    if cd in disp_next:
                        excluded.append((-(sc if sc is not None else -1e9), cd, sig, sc))
                    else:
                        cands.append((-(sc if sc is not None else -1e9), cd, sig, sc))
            took, rest = _pick(book, sorted(cands), set(pos) - selling, uni, max(0, free))
            for _, cd, sig, sc in took:
                c.execute("INSERT OR REPLACE INTO paper_order(book,code,side,sig_date,rule,why,score) VALUES(?,?,?,?,?,?,?)",
                          (book, cd, "buy", d, sig.get("rule") or "", "、".join((sig.get("entryReasons") or [])[:3]), sc))
            book_backups[str(book)] = {
                "date": d,
                "rows": [{"code": cd, "sig_date": d, "rule": sig.get("rule") or "",
                          "why": "、".join((sig.get("entryReasons") or [])[:3]), "score": sc}
                         for _, cd, sig, sc in _pick(book, rest, set(pos) - selling | {x[1] for x in took}, uni, BACKUP_N)[0]],
                "excluded": [{"code": cd, "sig_date": d, "rule": sig.get("rule") or "", "score": sc}
                             for _, cd, sig, sc in sorted(excluded)],
            }
            b0, b1 = _last(hist, BENCH, prev) if prev else None, _last(hist, BENCH, d)
            if prev_nav is None:
                bench = 1.0 if b1 else None
            elif prev_nav["bench"] is not None and b0 and b1:
                bench = prev_nav["bench"] * b1 / b0
            else:
                bench = prev_nav["bench"]
            nav_rows.append((book, d, eq, cash, len(pos), bench, ver, len(cands), int(halted), peak))
        c.executemany("INSERT OR REPLACE INTO paper_nav(book,date,equity,cash,npos,bench,version,cands,halted,peak) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?)", nav_rows)
        c.executemany("INSERT INTO paper_log(book,date,code,side,px,amount,ret,rule,why,sig_date,version) VALUES(?,?,?,?,?,?,?,?,?,?,?)", logs)
    if names:
        db.set_setting("paperNames", {**(db.get_setting("paperNames") or {}), **{k: v for k, v in names.items() if v}})
    if book_backups:
        cur_b = db.get_setting("paperBackups") or {}
        for k, v in book_backups.items():
            if not cur_b.get(k) or v["date"] >= cur_b[k].get("date", ""):
                cur_b[k] = v
        db.set_setting("paperBackups", cur_b)


def _dd(xs: list[float]) -> float | None:
    peak, dd = None, 0.0
    for v in xs:
        if v is None:
            continue
        peak = v if peak is None else max(peak, v)
        dd = min(dd, v / peak - 1)
    return round(dd * 100, 2) if peak else None


def summary(db: DB, books=BOOKS, log_n: int = 40, S: dict | None = None) -> dict:
    P = {**DEFAULT_RULES, **({p["id"]: p["value"] for p in S.get("params") or []} if S else {})}
    fee, tax = P.get("feePct", 0.1425) / 100, P.get("taxPct", 0.3) / 100
    names = db.get_setting("paperNames") or {}
    backups_all = db.get_setting("paperBackups") or {}
    out = {"books": [], "started": started(db)}
    navs = {b: [dict(r) for r in db.q("SELECT * FROM paper_nav WHERE book=? ORDER BY date", (b,))] for b in books}
    all_pos = {b: [dict(r) for r in db.q("SELECT * FROM paper_pos WHERE book=? ORDER BY entry_date, code", (b,))] for b in books}
    active = [b for b in books if navs[b]]
    held_codes = sorted({r["code"] for b in active for r in all_pos[b]})
    hist = None
    if held_codes:
        since = min(r["entry_date"] for b in active for r in all_pos[b])
        until = max(navs[b][-1]["date"] for b in active)
        hist = History(db, held_codes, until, since=since)
    for book in active:
        nav = navs[book]
        last = nav[-1]["date"]
        px = {r["code"]: r["close"] for r in db.q("SELECT code, close FROM quotes WHERE date=?", (last,))}
        raw_orders = [dict(r) for r in db.q("SELECT * FROM paper_order WHERE book=?", (book,))]
        raw_orders.sort(key=lambda o: (o["side"] != "sell", -(o["score"] if o["score"] is not None else -1e9), o["code"]))
        bk_rec = backups_all.get(str(book)) or {}
        raw_backups = list(bk_rec.get("rows") or []) if bk_rec.get("date") == last else []
        raw_excluded = list(bk_rec.get("excluded") or []) if bk_rec.get("date") == last else []
        all_codes = sorted({r["code"] for r in all_pos[book]} | {r["code"] for r in raw_orders}
                           | {r["code"] for r in raw_backups} | {r["code"] for r in raw_excluded})
        alerts = db.alerts_for(all_codes, last) if all_codes else {}
        for cd, disp in _disposals_for_next_open(db, all_codes, last).items():
            alerts.setdefault(cd, {})["disposal"] = disp
        pos_by_code = {r["code"]: r for r in all_pos[book]}
        pos = []
        for r in all_pos[book]:
            now = px.get(r["code"])
            f = hist.factor(r["code"], r["entry_date"]) if hist is not None else None
            np = _last(hist, r["code"], last) if hist is not None else None
            if f and np and r["entry_px"]:
                ret = round((np / (r["entry_px"] * f) - 1) * 100, 2)
            elif now and r["entry_px"]:
                ret = round((now / r["entry_px"] - 1) * 100, 2)
            else:
                ret = None
            pos.append({"code": r["code"], "name": names.get(r["code"], ""), "entry": r["entry_date"], "entryPx": r["entry_px"],
                        "close": now, "retPct": ret, "rule": r["rule"], "alert": alerts.get(r["code"])})
        eq = nav[-1]["equity"]
        # 推估明日開盤可用現金（賣出先、買進後）與每筆買單實際配置權重
        avail_cash = nav[-1]["cash"]
        for o in raw_orders:
            if o["side"] == "sell" and o["code"] in pos_by_code and hist is not None:
                u = _units(hist, pos_by_code[o["code"]], fee)
                np = _last(hist, o["code"], last)
                if u and np:
                    avail_cash += u * np * (1 - fee - tax)
        rem_cash = avail_cash
        orders = []
        for o in raw_orders:
            w = None
            if o["side"] == "buy":
                if eq:
                    alloc = min(max(0.0, rem_cash), eq / slots_of(book))
                    rem_cash = max(0.0, rem_cash - alloc)
                    w = round(alloc / eq, 6)
                else:
                    w = round(1 / slots_of(book), 6)
            orders.append({**o, "name": names.get(o["code"], ""), "close": px.get(o["code"]),
                           "alert": alerts.get(o["code"]), "weight": w})
        backups = [{**r, "name": names.get(r["code"], ""), "close": px.get(r["code"]),
                    "alert": alerts.get(r["code"]), "weight": round(1 / slots_of(book), 6)} for r in raw_backups]
        excluded = [{**r, "name": names.get(r["code"], ""), "close": px.get(r["code"]),
                     "alert": alerts.get(r["code"])} for r in raw_excluded]
        logs = [dict(r, name=names.get(r["code"], "")) for r in
                db.q("SELECT * FROM paper_log WHERE book=? ORDER BY date DESC, id DESC LIMIT ?", (book, log_n))]
        sold = [r["ret"] for r in db.q("SELECT ret FROM paper_log WHERE book=? AND side='賣出'", (book,)) if r["ret"] is not None]
        pk = nav[-1].get("peak") or max(r["equity"] for r in nav)
        s_last = db.one("SELECT equity, peak FROM paper_shadow_nav WHERE book=? ORDER BY date DESC LIMIT 1", (book,))
        s_dd = round((s_last["equity"] / s_last["peak"] - 1) * 100, 2) if s_last and s_last["peak"] else None
        s_tot = round((s_last["equity"] - 1) * 100, 2) if s_last and s_last["equity"] is not None else None
        out["books"].append({
            "book": book, "label": label_of(book), "slots": slots_of(book), "start": nav[0]["date"], "latest": last, "days": len(nav),
            "totalPct": round((eq - 1) * 100, 2),
            "halted": bool(nav[-1].get("halted")),
            "ddPct": round((eq / pk - 1) * 100, 2) if pk else None,
            "shadowDdPct": s_dd, "shadowTotalPct": s_tot,
            "breaker": list(BREAKER),
            "feePct": round(fee * 100, 4),
            "availCashPct": round(avail_cash / eq * 100, 1) if eq else None,
            "benchPct": round((nav[-1]["bench"] - 1) * 100, 2) if nav[-1]["bench"] is not None else None,
            "maxDD": _dd([r["equity"] for r in nav]), "benchMaxDD": _dd([r["bench"] for r in nav]),
            "cashPct": round(nav[-1]["cash"] / eq * 100, 1) if eq else None, "npos": nav[-1]["npos"],
            "closed": len(sold), "winPct": round(sum(x > 0 for x in sold) / len(sold) * 100, 1) if sold else None,
            "avgRet": round(sum(sold) / len(sold), 2) if sold else None,
            "versions": sorted({r["version"] for r in nav}),
            "curve": [[r["date"], round(r["equity"], 5), round(r["bench"], 5) if r["bench"] is not None else None] for r in nav],
            "positions": pos, "orders": orders, "backups": backups, "excluded": excluded, "log": logs})
    return out


def reset(db: DB) -> None:
    with db.tx() as c:
        for t in ("paper_nav", "paper_pos", "paper_order", "paper_log",
                  "paper_shadow_nav", "paper_shadow_pos", "paper_shadow_order"):
            c.execute(f"DELETE FROM {t}")
    db.set_setting("paperBackups", {})

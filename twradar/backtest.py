"""回溯分析：用資料庫裡的歷史資料，逐日重播判定規則，檢驗訊號出現後的實際走勢。

原則
- 不偷看未來：每一天只用「當天以前」的資料計算指標與訊號。
- 盤後系統：訊號隔一個交易日以開盤價成交，扣手續費與證交稅。
- 價格一律用還原股價（除權息、減資），報酬才不會被除息跳空扭曲。
- 股票池不用「今天的成份股名單」（倖存者偏差），而是每季依「當時」前 60 日平均成交金額排名：
    上市前 50 名＝大型、上市 51～150 名＝中型、上櫃前 50 名＝上櫃；另加觀察清單。
- 依大盤環境（多頭／空頭／盤整）、樣本內／樣本外、每半年分段統計，檢查規則是否穩定。

限制
- 集保股權分散表只有接入後的資料，大戶／散戶週增減在回溯期間多半為「資料不足」。
- 不模擬「連續 N 日確認」（預設規則的停損等都是當日執行）。
"""
from __future__ import annotations

import bisect
import copy
import itertools
import json
import math
import statistics
import dataclasses
from dataclasses import dataclass, field
from datetime import timedelta

from .analysis import DEFAULT_RULES, HOLDER_WEEKS, _holders, _indicators, adjust_prices, evaluate, whale_level
from .dates import to_date
from .db import DB

HORIZONS = (5, 10, 20)
# 指標計算用到的參數：改了要重算指標，不能放進參數組合
INDICATOR_PARAMS = ("pullbackDays", "whaleLots", "whaleAmount", "retailMaxLots")


@dataclass
class BTConfig:
    start: str                      # YYYYMMDD（含）
    end: str                        # YYYYMMDD（含）
    split: str                      # 此日（含）之後為樣本外
    universe: str = "auto"          # auto | watchlist | 檔案路徑（CSV：code[,group]）
    top_large: int = 50
    top_mid: int = 150
    top_otc: int = 50
    max_adds: int = 2
    variants: list[tuple[str, dict]] = field(default_factory=lambda: [("目前設定", {})])
    study: bool = False             # 條件研究（每個條件的區分力）
    scan: bool = False              # 全市場掃描的排序驗證
    score_mode: str = "flow"        # 排序分數：flow＝法人 5 日買超 ÷ 5 日量；flow60＝÷ 60 日均量；mom＝收盤 ÷ 季線 − 1
    group_cap: tuple = ()           # 投資組合裡某股票組最多佔幾成，例如 (("中型", 0.34),)
    skip_tags: tuple = ()           # 對照組用：股票組剛好是這些組合（例如 ("中型",)＝不在觀察清單的中型股）就不上車


# ---------------- 股票池 ----------------

def _is_stock(code: str) -> bool:
    """一般股票：4 碼數字，排除 ETF（00 開頭）與存託憑證（91 開頭）。"""
    return len(code) == 4 and code.isdigit() and not code.startswith("00") and not code.startswith("91")


def is_financial(code: str) -> bool:
    return code[:2] in ("28", "58")


def quarter_starts(dates: list[str]) -> list[str]:
    """每季第一個交易日（含第一天）。"""
    out, seen = [], set()
    for d in dates:
        q = (d[:4], (int(d[4:6]) - 1) // 3)
        if q not in seen:
            seen.add(q)
            out.append(d)
    return out


def rank_universe(db: DB, d: str, cfg: BTConfig) -> dict[str, set[str]]:
    """以 d 之前 60 個交易日的平均成交金額排名（時點正確）。回傳 {代號: {標籤}}。"""
    ds = [r["date"] for r in db.q("SELECT date FROM market WHERE date<? AND taiex IS NOT NULL ORDER BY date DESC LIMIT 60", (d,))]
    if not ds:
        return {}
    rows = db.q("SELECT code, market, AVG(value) AS v, COUNT(*) AS n FROM quotes WHERE date>=? AND date<=? AND value IS NOT NULL "
                "GROUP BY code, market", (min(ds), max(ds)))
    need = max(20, len(ds) // 2)
    tw = sorted([r for r in rows if r["market"] == "TWSE" and _is_stock(r["code"]) and r["n"] >= need], key=lambda r: -r["v"])
    otc = sorted([r for r in rows if r["market"] == "TPEx" and _is_stock(r["code"]) and r["n"] >= need], key=lambda r: -r["v"])
    out: dict[str, set[str]] = {}
    for i, r in enumerate(tw[: cfg.top_mid]):
        out.setdefault(r["code"], set()).add("大型" if i < cfg.top_large else "中型")
    for r in otc[: cfg.top_otc]:
        out.setdefault(r["code"], set()).add("上櫃")
    return out


def build_universe(db: DB, dates: list[str], cfg: BTConfig, watchlist: list[dict]) -> dict[str, dict[str, set[str]]]:
    """每個交易日的股票池 {日期: {代號: {標籤}}}。"""
    fixed: dict[str, set[str]] = {}
    if cfg.universe == "watchlist":
        fixed = {w["code"]: {"觀察清單"} for w in watchlist}
    elif cfg.universe != "auto":
        with open(cfg.universe, encoding="utf-8-sig") as f:
            for line in f:
                parts = [x.strip() for x in line.split(",")]
                if parts and parts[0] and parts[0][0].isdigit():
                    fixed.setdefault(parts[0], set()).add(parts[1] if len(parts) > 1 and parts[1] else "自訂")
    out: dict[str, dict[str, set[str]]] = {}
    if cfg.universe == "auto":
        cur: dict[str, set[str]] = {}
        qs = set(quarter_starts(dates))
        for d in dates:
            if d in qs or not cur:
                cur = rank_universe(db, d, cfg)
                for w in watchlist:
                    cur.setdefault(w["code"], set()).add("觀察清單")
            out[d] = cur
    else:
        for d in dates:
            out[d] = fixed
    return out


# ---------------- 歷史資料（一次載入記憶體） ----------------

class History:
    def __init__(self, db: DB, codes: list[str], until: str, since: str = ""):
        """載入 codes 在 since～until（含）之間的資料；since 留空＝從頭載入。"""
        self.q: dict[str, list[dict]] = {c: [] for c in codes}
        self.ins: dict[str, list[dict]] = {c: [] for c in codes}
        self.mh: dict[str, list[dict]] = {c: [] for c in codes}
        ph = ",".join("?" * len(codes)) or "''"
        rng = (since, until)
        for r in db.q(f"SELECT code, date, open, high, low, close, change, volume, value, src FROM quotes "
                      f"WHERE code IN ({ph}) AND date>=? AND date<=? ORDER BY code, date", (*codes, *rng)):
            self.q[r["code"]].append(dict(r))
        for r in db.q(f"SELECT code, date, foreign_net, trust_net, dealer_net FROM inst WHERE code IN ({ph}) AND date>=? "
                      f"AND date<=? ORDER BY code, date", (*codes, *rng)):
            self.ins[r["code"]].append(dict(r))
        for r in db.q(f"SELECT code, date, margin_prev, margin_bal, short_prev, short_bal FROM margin WHERE code IN ({ph}) "
                      f"AND date>=? AND date<=? ORDER BY code, date", (*codes, *rng)):
            self.mh[r["code"]].append(dict(r))
        self.qd = {c: [r["date"] for r in v] for c, v in self.q.items()}
        self.raw = {c: {r["date"]: r for r in v} for c, v in self.q.items()}
        self.id_ = {c: [r["date"] for r in v] for c, v in self.ins.items()}
        self.md = {c: [r["date"] for r in v] for c, v in self.mh.items()}
        # 集保：每週一筆；回溯時只用「判定日之前」公布的週別（週五的資料週六才公布）
        self.hw: dict[tuple, dict] = {}
        self.hd: dict[str, list[str]] = {c: [] for c in codes}
        hsince = (to_date(since) - timedelta(days=70)).strftime("%Y%m%d") if since else ""
        for r in db.q(f"SELECT code, date, level, people, shares, pct FROM holders WHERE code IN ({ph}) AND date>=? AND date<=? "
                      f"ORDER BY code, date", (*codes, hsince, until)):
            w = self.hw.get((r["code"], r["date"]))
            if w is None:
                w = self.hw[(r["code"], r["date"])] = {}
                self.hd[r["code"]].append(r["date"])
            w[r["level"]] = {"date": r["date"], "people": r["people"], "shares": r["shares"], "pct": r["pct"]}
        self._hcache: dict[tuple, dict] = {}
        from .macro import Macro
        self.macro = Macro(db, until, (to_date(since) - timedelta(days=40)).strftime("%Y%m%d") if since else "")
        self.trading = [r["date"] for r in db.q("SELECT date FROM market WHERE taiex IS NOT NULL AND date>=? AND date<=? "
                                                "ORDER BY date", rng)]
        self.taiex = {r["date"]: r["taiex"] for r in db.q("SELECT date, taiex FROM market WHERE taiex IS NOT NULL "
                                                          "AND date>=? AND date<=?", rng)}
        # 全期間還原價（只供計算報酬；指標仍用「當時」的資料計算）
        self.adj: dict[str, dict[str, dict]] = {}
        for c, rows in self.q.items():
            adj, _ = adjust_prices(list(reversed(rows)), self.trading)
            self.adj[c] = {r["date"]: r for r in adj}

    def _tail(self, rows, dates, d, n):
        i = bisect.bisect_right(dates, d)
        return list(reversed(rows[max(0, i - n):i]))

    def rec(self, code: str, d: str, P: dict) -> dict:
        q = self._tail(self.q[code], self.qd[code], d, 61)
        ins = self._tail(self.ins[code], self.id_[code], d, 30)
        mh = self._tail(self.mh[code], self.md[code], d, 60)
        m = mh[0] if mh and mh[0]["date"] == d else None
        i = bisect.bisect_right(self.trading, d)
        trading = self.trading[max(0, i - 90):i]
        src = {r["src"] for r in q[:1] if r.get("src") and r["date"] == d}
        rec = _indicators(q, ins, m, src or None, d, mh, P, trading or None)
        if rec:
            rec.update(self.market(d))
            rec.update(self.holders(code, d, P, q))
        return rec

    def holders(self, code: str, d: str, P: dict, q: list) -> dict:
        ds = self.hd.get(code) or []
        i = bisect.bisect_left(ds, d)          # 只取 d 之前的週別
        if i == 0:
            return {}
        closes = [r["close"] for r in q if r.get("close") is not None]
        avg = sum(closes) / len(closes) if closes else None
        lvl = whale_level(P, {}, avg)[0]
        key = (code, ds[i - 1], lvl)
        if key not in self._hcache:
            weeks = [self.hw[(code, x)] for x in reversed(ds[max(0, i - HOLDER_WEEKS):i])]
            self._hcache[key] = _holders(weeks, P, {}, avg)
        return self._hcache[key]

    def market(self, d: str) -> dict:
        i = bisect.bisect_right(self.trading, d)
        xs = [self.taiex[x] for x in reversed(self.trading[max(0, i - 61):i])]
        out = {}
        if xs:
            out["mktClose"] = xs[0]
        if len(xs) >= 20:
            out["mktMa20"] = sum(xs[:20]) / 20
        if len(xs) >= 21:
            out["mktMa20Prev"] = sum(xs[1:21]) / 20
        if len(xs) >= 61:   # 季線（只給大盤進出的對照用）
            out["mktMa60"] = sum(xs[:60]) / 60
            out["mktMa60Prev"] = sum(xs[1:61]) / 60
        out.update(self.macro.fields(d))
        return out

    def regime(self, d: str) -> str:
        m = self.market(d)
        if "mktMa20Prev" not in m:
            return "未知"
        up = m["mktMa20"] >= m["mktMa20Prev"]
        if m["mktClose"] >= m["mktMa20"] and up:
            return "多頭"
        if m["mktClose"] < m["mktMa20"] and not up:
            return "空頭"
        return "盤整"

    def factor(self, code: str, d: str) -> float | None:
        """還原價 ÷ 原始價（當日）：把成本換算成「當日原始價」時使用。"""
        r, raw = self.adj[code].get(d), self.raw[code].get(d)
        if not r or not raw or not raw["close"]:
            return None
        return r["close"] / raw["close"]

    def fwd(self, code: str, d: str) -> dict[int, float]:
        """訊號日 d 之後：隔日開盤買進，持有 h 個交易日後收盤的報酬（%，還原價，未扣費用）。"""
        ds = self.qd[code]
        i = bisect.bisect_right(ds, d)
        if i >= len(ds):
            return {}
        a = self.adj[code]
        entry = a[ds[i]]["open"] or a[ds[i]]["close"]
        out = {}
        for h in HORIZONS:
            j = i + h - 1
            if j < len(ds) and entry and a[ds[j]]["close"]:
                out[h] = (a[ds[j]]["close"] / entry - 1) * 100
        return out


# ---------------- 交易模擬 ----------------

@dataclass
class Position:
    entry_date: str
    tags: list[str]
    shares: float = 0.0
    bought: float = 0.0        # 累計買進股數（還原價計）
    invested: float = 0.0
    proceeds: float = 0.0
    adds: int = 0
    reduced: bool = False
    peak: float = 0.0          # 還原價
    low: float = math.inf      # 還原價
    entry_rule: str = ""
    events: list = field(default_factory=list)   # [{date, kind: 買進／加碼／減碼／賣出, rule, why}]
    score: float | None = None                    # 進場訊號當天的法人 5 日累計買超佔成交量 %（投資組合排序用）

    @property
    def avg(self) -> float:
        """平均買進成本（還原價，含手續費）。減碼不改變成本。"""
        return self.invested / self.bought if self.bought else 0.0


def simulate(hist: History, code: str, dates: list[str], universe: dict, P: dict, S: dict, cfg: BTConfig,
             rec_cache: dict, events: list | None, regimes: dict, daily: list | None = None) -> list[dict]:
    """daily：給個股頁用，記下每天的判定（燈號、規則、主要原因）。"""
    fee, tax = P.get("feePct", 0.1425) / 100, P.get("taxPct", 0.3) / 100
    trades: list[dict] = []
    pos: Position | None = None
    pending: tuple | None = None
    sig_day = ""            # 訊號出現的日子（隔天開盤才執行）
    adj = hist.adj[code]
    for d in dates:
        bar = adj.get(d)
        if bar is None or bar.get("close") is None:
            continue  # 沒有資料或當日無成交（暫停交易、處置停牌）：訊號留到下一個有成交的日子執行
        # 執行前一日的訊號（開盤價）
        if pending:
            px = bar["open"] or bar["close"]
            kind = pending[0]
            if kind in ("buy", "add"):
                if kind == "buy":
                    pos = Position(d, pending[1], entry_rule=pending[2], score=pending[4])
                    pos.events.append({"date": d, "kind": "買進", "rule": pending[2], "why": pending[3], "signal": sig_day})
                else:
                    pos.adds += 1
                    pos.events.append({"date": d, "kind": "加碼", "rule": "加碼", "why": pending[1], "signal": sig_day})
                pos.shares += 1 / (px * (1 + fee))
                pos.bought += 1 / (px * (1 + fee))
                pos.invested += 1
                pos.peak = max(pos.peak, px)
            elif kind in ("reduce", "exit") and pos:
                sell = pos.shares / 2 if kind == "reduce" else pos.shares
                pos.proceeds += sell * px * (1 - fee - tax)
                pos.shares -= sell
                pos.events.append({"date": d, "kind": "減碼" if kind == "reduce" else "賣出", "rule": pending[1], "why": pending[2], "signal": sig_day})
                if kind == "reduce":
                    pos.reduced = True
                else:
                    trades.append(_close(pos, d, pending[1]))
                    pos = None
            pending = None
        tags = universe.get(d, {}).get(code)
        if pos is None and not tags:
            continue
        rec = rec_cache.get((code, d))
        if rec is None:
            rec = rec_cache[(code, d)] = hist.rec(code, d, P)
        if not rec or rec.get("close") is None:
            continue
        stock: dict = {"code": code}
        r2 = rec
        if pos:
            pos.peak = max(pos.peak, bar["close"])
            pos.low = min(pos.low, bar["low"] or bar["close"])
            f = hist.factor(code, d) or 1.0
            # pos.avg 已含買進手續費，profit_pct 會再乘 (1 + fee)，此處還原為不含手續費的買進均價
            stock.update(holding=True, cost=pos.avg / (f * (1 + fee)), buyDate=pos.entry_date)
            r2 = dict(rec, peakClose=pos.peak / f)
        sig = evaluate(r2, stock, P, S)
        light, rule = sig["light"], sig.get("rule", "")
        if daily is not None:
            if pos:
                h = sig.get("hold") or {}
                daily.append({"date": d, "state": "hold-" + (h.get("light") or "na"), "rule": h.get("rule") or "續抱",
                              "note": "、".join((h.get("reasons") or [])[:3])})
            else:
                why = (sig.get("entryReasons") if light == "go" else sig.get("warnings") if light == "stop"
                       else sig.get("needs") if light == "wait" else sig.get("missing")) or []
                why = [x for x in dict.fromkeys(why) if x not in ("未持有", "持有中")]
                daily.append({"date": d, "state": light, "rule": rule, "note": "、".join(str(x) for x in why[:3])})
        if events is not None:
            base = {"code": code, "date": d, "tags": sorted(tags or []), "regime": regimes[d]}
            if light == "go":
                events.append({**base, "kind": rule, **_f(hist.fwd(code, d))})
            elif light == "stop" and not pos:
                events.append({**base, "kind": "否決（未持有）", **_f(hist.fwd(code, d))})
            elif light == "wait" and rule == "大盤逆風":
                events.append({**base, "kind": "大盤逆風（被擋）", **_f(hist.fwd(code, d))})
            h = sig.get("hold")
            if h and h["light"] in ("exit", "reduce"):
                events.append({**base, "kind": ("退場：" if h["light"] == "exit" else "減碼：") + h["rule"], **_f(hist.fwd(code, d))})
        sig_day = d
        if pos is None:
            if light == "go" and tags and not any(set(tags) == set(k) for k in cfg.skip_tags):
                score = rank_score(cfg.score_mode, r2, hist, code, d)
                pending = ("buy", sorted(tags), rule, sig.get("entryReasons") or [], score)
        else:
            h = sig.get("hold") or {}
            if h.get("light") == "exit":
                pending = ("exit", h["rule"], h.get("reasons") or [])
            elif h.get("light") == "reduce" and not pos.reduced:
                pending = ("reduce", h["rule"], h.get("reasons") or [])
            elif light == "go" and rule == "加碼" and pos.adds < cfg.max_adds:
                pending = ("add", sig.get("entryReasons") or [])
    if pos:  # 期末未平倉：以最後收盤計價
        last = max((d for d in dates if adj.get(d) and adj[d].get("close") is not None), default=None)
        if last:
            px = adj[last]["close"]
            pos.proceeds += pos.shares * px * (1 - fee - tax)
            pos.shares = 0
            trades.append(_close(pos, last, "期末未平倉"))
    for t in trades:
        t["code"] = code
    return trades


SLOTS = (5, 10, 20, 30, 50)   # 投資組合模擬：資金分成幾份
RANKED = (10, 20, 30, 50)     # 另外試「同一天訊號太多時，挑法人買超最強的」


def _curve_stats(curve: list[tuple[str, float]], split: str) -> dict:
    """總報酬、年化、最大回落（逐日市值）、樣本內／外各自的報酬。"""
    from .dates import to_date
    if len(curve) < 2:
        return {}
    v0, v1 = curve[0][1], curve[-1][1]
    yrs = max((to_date(curve[-1][0]) - to_date(curve[0][0])).days / 365.25, 1e-9)
    peak, dd = -math.inf, 0.0
    for _, v in curve:
        peak = max(peak, v)
        dd = min(dd, v / peak - 1)
    at = next((v for d, v in curve if d >= split), None)
    before = [v for d, v in curve if d < split]
    return {"total": round((v1 / v0 - 1) * 100, 2), "cagr": round(((v1 / v0) ** (1 / yrs) - 1) * 100, 2),
            "maxDD": round(dd * 100, 2),
            "in": round((before[-1] / v0 - 1) * 100, 2) if before else None,
            "out": round((v1 / before[-1] - 1) * 100, 2) if before and at is not None else None}


RISK_PCT = 0.8          # 風險部位：每筆停損時最多虧總資產的 %
RISK_STOP = (3.0, 10.0)  # 停損距離（%）＝ 2 × 近 20 日平均真實波幅，限制在 3%～10%（10% 是規則的虧損停損）
RISK_CAP = 1.5          # 單筆最多「總資產 ÷ 份數」的 1.5 倍
BREAKER = (15.0, 10.0)  # 熔斷：組合從高點回落 ≥ 15% 停止新的上車，影子曲線（或組合本身）回到高點 −10% 以內恢復


def breaker_step(halted: bool, eq: float, peak: float, shadow_dd: float | None = None) -> tuple[bool, float]:
    """依當日收盤淨值與影子資金曲線回落更新熔斷狀態，回傳 (halted, peak)。

    - 觸發：真實組合自高點回落 ≥ BREAKER[0]%（−15%）。
    - 解除：真實組合回到 −BREAKER[1]%（−10%）以內（保留原高點 peak），
      或影子資金曲線（假設無熔斷、照常買賣）回到它自己高點的 −BREAKER[1]% 以內
      （解除同時將真實組合的 peak 重設為當日淨值，避免全現金時永遠無法恢復而死鎖）。
    """
    peak = max(peak, eq) if peak else eq
    dd = (eq / peak - 1) * 100 if peak else 0.0
    if halted:
        if dd > -BREAKER[1]:
            return False, peak
        if shadow_dd is not None and shadow_dd > -BREAKER[1]:
            return False, eq
        return True, peak
    if dd <= -BREAKER[0]:
        return True, peak
    return False, peak


def stop_distance(hist: History, code: str, d: str, n: int = 20) -> float | None:
    """d 之前（不含 d）近 n 日的平均真實波幅 ×2，換成 %（還原價）；限制在 RISK_STOP 之間。"""
    qd = hist.qd.get(code) or []
    i = bisect.bisect_left(qd, d)
    if i < n + 1:
        return None
    a = hist.adj[code]
    trs = []
    for k in range(i - n, i):
        b, pb = a.get(qd[k]) or {}, a.get(qd[k - 1]) or {}
        h, lo, pc = b.get("high"), b.get("low"), pb.get("close")
        if h and lo and pc:
            trs.append(max(h - lo, abs(h - pc), abs(lo - pc)) / pc * 100)
    if len(trs) < n * 0.8:
        return None
    return min(max(2 * sum(trs) / len(trs), RISK_STOP[0]), RISK_STOP[1])


def rank_score(mode: str, r: dict, hist: "History", code: str, d: str) -> float | None:
    """投資組合挑股的排序分數（越大越優先）。"""
    if mode == "mom":
        c, m = r.get("close"), r.get("ma60")
        return (c / m - 1) * 100 if c and m else None
    f5, t5 = r.get("foreign5d"), r.get("trust5d")
    if f5 is None and t5 is None:
        return None
    if mode == "flow60":
        q = hist._tail(hist.q[code], hist.qd[code], d, 61)[1:]     # 跟 vol5 一樣不含當日、以張計
        vs = [x["volume"] / 1000 for x in q if x.get("volume")]
        v = sum(vs) / len(vs) if len(vs) >= 40 else None
    else:
        v = r.get("vol5")
    return ((f5 or 0) + (t5 or 0)) / (v * 5) * 100 if v else None


def portfolio(trades: list[dict], hist: History, dates: list[str], split: str, slots: int, fee: float, tax: float,
              rank: bool = False, sizing: str = "equal", breaker: bool = False, group_cap: tuple = ()) -> dict:
    """把交易放進一個真實的投資組合：資金分成 slots 份，訊號來時有空位才買（同一天多檔時依代號順序），
    每次買進用「當時總資產 ÷ slots」；開盤成交、逐日以收盤計價，沒用到的錢放現金（不計利息）。
    簡化：不含加碼與減碼（每筆一次買進、一次賣出）。
    sizing="risk"：每筆金額＝總資產 × RISK_PCT% ÷ 停損距離（波動大的買少、波動小的買多），上限 RISK_CAP 份。
    breaker=True：組合從高點回落達 BREAKER[0]% 時不再上車，影子曲線（假設無熔斷、照常買賣）或組合本身回到高點 BREAKER[1]% 以內才恢復。"""
    s_curve = dict(portfolio(trades, hist, dates, split, slots, fee, tax, rank=rank, sizing=sizing, breaker=False,
                             group_cap=group_cap)["full"]) if breaker else {}
    caps = {g: max(1, int(slots * f + 1e-9)) for g, f in group_cap}
    by_in: dict[str, list] = {}
    by_out: dict[str, list] = {}
    key = (lambda t: (t["entry"], -(t.get("score") if t.get("score") is not None else -1e9), t["code"])) if rank \
        else (lambda t: (t["entry"], t["code"]))
    trades_by_k = {}
    for k, t in enumerate(sorted(trades, key=key)):
        trades_by_k[k] = t
        by_in.setdefault(t["entry"], []).append((k, t))
        if t["reason"] != "期末未平倉":
            by_out.setdefault(t["exit"], []).append(k)
    cash, pos, last = 1.0, {}, {}
    curve, taken, skipped, expo = [], 0, 0, []
    peak, s_peak, halted, halt_days, halted_skips = 1.0, 1.0, False, 0, 0

    def px(code, d, key):
        b = hist.adj.get(code, {}).get(d)
        v = b and (b.get(key) or b.get("close"))
        if v:
            last[code] = v
        return v or last.get(code)
    for d in dates:
        for k in by_out.get(d, []):
            if k in pos:
                code, sh = pos.pop(k)
                p = px(code, d, "open")
                cash += sh * p * (1 - fee - tax) if p else 0
        for k, t in by_in.get(d, []):
            if halted:
                halted_skips += 1
                continue
            if len(pos) >= slots:
                skipped += 1
                continue
            if caps and any(g in t["tags"] and sum(g in trades_by_k[j]["tags"] for j in pos) >= n for g, n in caps.items()):
                skipped += 1
                continue
            p = px(t["code"], d, "open")
            if not p:
                continue
            eq = cash + sum(sh * (last.get(c) or 0) for c, sh in pos.values())
            alloc = min(cash, eq / slots)
            if sizing == "risk":
                sd = stop_distance(hist, t["code"], d)
                alloc = min(cash, eq * RISK_PCT / sd if sd else eq / slots, eq / slots * RISK_CAP)
            if alloc <= 0:
                continue
            pos[k] = (t["code"], alloc / (p * (1 + fee)))
            cash -= alloc
            taken += 1
        held = sum(sh * (px(c, d, "close") or 0) for c, sh in pos.values())
        curve.append((d, cash + held))
        expo.append(held / (cash + held) if cash + held else 0)
        if breaker:     # 收盤判定，隔天開盤生效；用無熔斷影子曲線判斷策略是否恢復有效
            sv = s_curve.get(d)
            s_dd = None
            if sv is not None:
                s_peak = max(s_peak, sv)
                s_dd = (sv / s_peak - 1) * 100 if s_peak else 0.0
            halted, peak = breaker_step(halted, cash + held, peak, s_dd)
            halt_days += halted
    out = _curve_stats(curve, split)
    out.update(slots=slots, taken=taken, skipped=skipped, exposure=round(sum(expo) / len(expo) * 100, 1) if expo else None,
               curve=_sample(curve), full=curve, sizing=sizing, breaker=breaker, haltDays=halt_days, haltedSkips=halted_skips)
    return out


def _sample(curve: list) -> list:
    return [[d, round(v, 4)] for d, v in curve[::5]] + ([[curve[-1][0], round(curve[-1][1], 4)]] if curve else [])


def timed_0050(db: DB, hist: History, dates: list[str], split: str, P: dict, out_when) -> dict:
    """平常抱 0050（還原股息），out_when(當日大盤欄位, 大盤環境) 成立時隔日開盤賣出換現金，不成立時隔日開盤買回。
    ETF 證交稅 0.1%、手續費 0.1425%。"""
    h = History(db, ["0050"], dates[-1])
    bars = h.adj["0050"]
    fee, tax = P.get("feePct", 0.1425) / 100, 0.001
    cash, sh, want, curve, switches, last, days_in = 1.0, 0.0, True, [], 0, None, 0
    for d in dates:
        b = bars.get(d)
        if b and b.get("close"):
            px = b.get("open") or b["close"]
            if want and sh == 0 and cash > 0:
                sh, cash = cash / (px * (1 + fee)), 0.0
                switches += 1
            elif not want and sh > 0:
                cash, sh = sh * px * (1 - fee - tax), 0.0
                switches += 1
            last = b["close"]
        if last is None:
            continue
        curve.append((d, cash + sh * last))
        days_in += sh > 0
        want = not out_when(hist.market(d), hist.regime(d))
    o = _curve_stats(curve, split)
    o.update(switches=switches, exposure=round(days_in / len(curve) * 100, 1) if curve else None, curve=_sample(curve), full=curve)
    return o


def mix(a: list, b: list, w: float, split: str) -> dict:
    """兩條逐日曲線（起點都是 1）按 w : 1−w 一開始分配、之後不再平衡。"""
    bm = dict(b)
    curve = [(d, w * v / a[0][1] + (1 - w) * bm[d] / b[0][1]) for d, v in a if d in bm]
    o = _curve_stats(curve, split)
    o["curve"] = _sample(curve)
    return o


def equal_weight(hist: History, dates: list[str], universe: dict) -> dict[str, float]:
    """股票池等權：每天把當天股票池裡每一檔的還原收盤報酬平均（每天重新平衡，不計成本）。
    單日漲跌超過 11% 的視為資料錯誤略過（台股漲跌幅限制 10%）。"""
    out = {}
    for i in range(1, len(dates)):
        d0, d = dates[i - 1], dates[i]
        rs = []
        for code in universe.get(d, {}):
            a = hist.adj.get(code) or {}
            p0, p1 = (a.get(d0) or {}).get("close"), (a.get(d) or {}).get("close")
            if p0 and p1:
                r = p1 / p0 - 1
                if abs(r) <= 0.11:
                    rs.append(r)
        if rs:
            out[d] = sum(rs) / len(rs)
    return out


def benchmarks(db: DB, hist: History, dates: list[str], split: str) -> dict:
    """對照：加權指數（價格指數，不含股息）、0050（還原股息，含 0.1425% 買進手續費）。"""
    out = {}
    tx = [(d, hist.taiex.get(d)) for d in dates if hist.taiex.get(d)]
    if len(tx) >= 2:
        out["加權指數"] = {**_curve_stats(tx, split), "curve": [[d, round(v / tx[0][1], 4)] for d, v in tx[::5] + [tx[-1]]]}
    h = History(db, ["0050"], dates[-1])
    e = [(d, h.adj["0050"][d]["close"]) for d in dates if h.adj["0050"].get(d) and h.adj["0050"][d].get("close")]
    if len(e) >= 2:
        out["0050（含息）"] = {**_curve_stats(e, split), "curve": [[d, round(v / e[0][1], 4)] for d, v in e[::5] + [e[-1]]]}
    return out


def equity_curve(trades: list[dict]) -> list[list]:
    """累積損益（依出場日加總；每次買進投入 1 單位）：[[日期, 累積損益], ...]。"""
    by: dict[str, float] = {}
    for t in trades:
        by[t["exit"]] = by.get(t["exit"], 0.0) + t["pnl"]
    out, acc = [], 0.0
    for d in sorted(by):
        acc += by[d]
        out.append([d, round(acc, 3)])
    return out


def _close(pos: Position, d: str, reason: str) -> dict:
    from .dates import to_date
    ret = (pos.proceeds / pos.invested - 1) * 100 if pos.invested else 0.0
    if reason == "停損" and ret >= 0:
        reason = "移動停利"   # 停損類規則（跌破月線、獲利回吐…）觸發，但整筆是賺的
    return {"entry": pos.entry_date, "exit": d, "days": (to_date(d) - to_date(pos.entry_date)).days,
            "tags": pos.tags, "rule": pos.entry_rule, "reason": reason, "invested": pos.invested,
            "pnl": pos.proceeds - pos.invested, "ret": round(ret, 3), "adds": pos.adds, "reduced": pos.reduced,
            "mae": round((pos.low / pos.avg - 1) * 100, 2) if pos.low < math.inf and pos.avg else None,
            "events": pos.events, "score": None if pos.score is None else round(pos.score, 2)}


def _f(fw: dict) -> dict:
    return {f"f{h}": round(v, 3) for h, v in fw.items()}


# ---------------- 統計 ----------------

def _stats(xs: list[float]) -> dict:
    if not xs:
        return {"n": 0}
    return {"n": len(xs), "mean": round(statistics.fmean(xs), 2), "median": round(statistics.median(xs), 2),
            "win": round(sum(1 for x in xs if x > 0) / len(xs) * 100, 1)}


def half_year(d: str) -> str:
    return f"{d[:4]}{'上' if int(d[4:6]) <= 6 else '下'}"


def summarize_events(events: list[dict], baseline: dict, split: str) -> list[dict]:
    """依（種類 × 標籤 × 環境 × 樣本）分組：筆數、平均／中位數報酬、勝率、相對基準的超額報酬。"""
    groups: dict[tuple, list[dict]] = {}
    for e in events:
        sample = "樣本外" if e["date"] >= split else "樣本內"
        for tag in ["全部"] + e["tags"]:
            for reg in ("全部", e["regime"]):
                groups.setdefault((e["kind"], tag, reg, sample), []).append(e)
                groups.setdefault((e["kind"], tag, reg, "全期"), []).append(e)
    out = []
    for (kind, tag, reg, sample), es in sorted(groups.items()):
        row = {"kind": kind, "tag": tag, "regime": reg, "sample": sample}
        for h in HORIZONS:
            s = _stats([e[f"f{h}"] for e in es if f"f{h}" in e])
            row[f"f{h}"] = s
            b = baseline.get((tag, reg, sample), {}).get(h)
            if s["n"] and b and b["n"]:
                row[f"f{h}"]["excess"] = round(s["mean"] - b["mean"], 2)
        out.append(row)
    return out


def summarize_trades(trades: list[dict], split: str) -> dict:
    def block(ts):
        if not ts:
            return {"n": 0}
        rets = [t["ret"] for t in ts]
        wins = [t["pnl"] for t in ts if t["pnl"] > 0]
        loss = [-t["pnl"] for t in ts if t["pnl"] < 0]
        eq, peak, mdd = 0.0, 0.0, 0.0  # 依出場日累計損益（單位：每筆投入 1 單位資金）
        for t in sorted(ts, key=lambda t: t["exit"]):
            eq += t["pnl"]
            peak = max(peak, eq)
            mdd = max(mdd, peak - eq)
        return {"n": len(ts), "win": round(len(wins) / len(ts) * 100, 1), "meanRet": round(statistics.fmean(rets), 2),
                "medianRet": round(statistics.median(rets), 2), "pnl": round(sum(t["pnl"] for t in ts), 3),
                "profitFactor": round(sum(wins) / sum(loss), 2) if loss else None, "maxDD": round(mdd, 3),
                "avgDays": round(statistics.fmean(t["days"] for t in ts), 1),
                "worstMae": min((t["mae"] for t in ts if t["mae"] is not None), default=None)}
    return {"全期": block(trades), "樣本內": block([t for t in trades if t["entry"] < split]),
            "樣本外": block([t for t in trades if t["entry"] >= split])}


# ---------------- 主流程 ----------------

def run(db: DB, settings: dict, cfg: BTConfig, progress=None) -> dict:
    P0 = {**DEFAULT_RULES, **{p["id"]: p["value"] for p in settings["params"]}}
    from .conditions import BUILTIN as _CONDS
    for name, over in cfg.variants:
        for cid in [*(over.get("_drop") or []), *(over.get("_replace") or {}).values()]:
            if cid not in _CONDS and cid not in {c["id"] for c in settings.get("conditions", [])}:
                raise ValueError(f"未知的條件：{cid}")
        over = {k: v for k, v in over.items() if not k.startswith("_")}
        unknown = [k for k in over if k not in P0]
        if unknown:
            raise ValueError(f"未知的參數：{', '.join(unknown)}")
    all_dates = [r["date"] for r in db.q("SELECT date FROM market WHERE taiex IS NOT NULL ORDER BY date")]
    dates = [d for d in all_dates if cfg.start <= d <= cfg.end]
    if len(dates) < 20:
        raise ValueError(f"{cfg.start}～{cfg.end} 只有 {len(dates)} 個交易日的資料，請先執行 twradar backfill")
    warm = all_dates.index(dates[0])
    universe = build_universe(db, dates, cfg, settings["watchlist"])
    codes = sorted({c for u in universe.values() for c in u})
    hist = History(db, codes, all_dates[-1])
    regimes = {d: hist.regime(d) for d in dates}
    coverage = {"tradingDays": len(dates), "warmupDays": warm, "stocks": len(codes),
                "holdersWeeks": db.one("SELECT COUNT(DISTINCT date) AS n FROM holders WHERE date<=?", (cfg.end,))["n"],
                "regimeDays": {k: sum(1 for v in regimes.values() if v == k) for k in ("多頭", "空頭", "盤整", "未知")}}

    # 基準：股票池內每一天的未來報酬
    base_raw: dict[tuple, dict[int, list]] = {}
    for d in dates:
        reg = regimes[d]
        sample = "樣本外" if d >= cfg.split else "樣本內"
        for code, tags in universe[d].items():
            fw = hist.fwd(code, d)
            for tag in ["全部"] + sorted(tags):
                for r in ("全部", reg):
                    for s in (sample, "全期"):
                        b = base_raw.setdefault((tag, r, s), {h: [] for h in HORIZONS})
                        for h, v in fw.items():
                            b[h].append(v)
    baseline = {k: {h: _stats(v) for h, v in hs.items()} for k, hs in base_raw.items()}

    rec_caches: dict = {}    # 指標參數（例如回測天數）不同的組別各用一份快取
    rec_cache: dict = rec_caches.setdefault(tuple(P0.get(k) for k in INDICATOR_PARAMS), {})
    results = []
    from .alpha import decompose
    _h0 = History(db, ["0050"], dates[-1])
    bench0050 = [(d, _h0.adj["0050"][d]["close"]) for d in dates if (_h0.adj.get("0050") or {}).get(d)
                 and _h0.adj["0050"][d].get("close")]
    if len(bench0050) < 20:     # 沒有 0050（測試資料）就用加權指數
        bench0050 = [(d, hist.taiex[d]) for d in dates if hist.taiex.get(d)]
    eqw = equal_weight(hist, dates, universe)
    for vi, (name, over) in enumerate(cfg.variants):
        S, pover = apply_variant(settings, over)
        P = {**P0, **pover}
        rcache = rec_caches.setdefault(tuple(P.get(k) for k in INDICATOR_PARAMS), {})
        vcfg = dataclasses.replace(cfg, max_adds=over["_maxAdds"]) if "_maxAdds" in over else cfg
        if "_score" in over:
            vcfg = dataclasses.replace(vcfg, score_mode=over["_score"])
        if "_groupCap" in over:
            vcfg = dataclasses.replace(vcfg, group_cap=tuple((g, f) for g, f in over["_groupCap"]))
        if "_skipTags" in over:
            vcfg = dataclasses.replace(vcfg, skip_tags=tuple(tuple(k) for k in over["_skipTags"]))
        events: list | None = [] if vi == 0 else None   # 事件研究只對目前設定做
        trades: list[dict] = []
        for ci, code in enumerate(codes):
            trades += simulate(hist, code, dates, universe, P, S, vcfg, rcache, events, regimes)
            if progress:
                progress(vi, len(cfg.variants), ci + 1, len(codes))
        res = {"name": name, "params": over, "trades": summarize_trades(trades, cfg.split), "equity": equity_curve(trades),
               "byMonth": {m: summarize_trades([t for t in trades if t["entry"][:6] == m], "99999999")["全期"]
                           for m in sorted({t["entry"][:6] for t in trades})},
               "byTag": {tag: summarize_trades([t for t in trades if tag in t["tags"]], cfg.split)
                         for tag in sorted({x for t in trades for x in t["tags"]})}}
        fee_, tax_ = P.get("feePct", 0.1425) / 100, P.get("taxPct", 0.3) / 100
        gc = vcfg.group_cap
        pf = {str(n): portfolio(trades, hist, dates, cfg.split, n, fee_, tax_, group_cap=gc) for n in SLOTS}
        pf.update({f"{n}排序": portfolio(trades, hist, dates, cfg.split, n, fee_, tax_, rank=True, group_cap=gc) for n in RANKED})
        # 報酬拆解：扣掉跟著 0050 動的部分（β）之後，還剩多少 α（見 alpha.py）
        res["alpha"] = {k: decompose(pf[k]["full"], bench0050, cfg.split, extra={"股票池等權": eqw})
                        for k in ("10排序", "20排序", "30排序") if k in pf}
        if vi == 0:   # 部位大小與熔斷（只算目前設定）
            for n in (20, 30):
                pf[f"{n}排序·風險部位"] = portfolio(trades, hist, dates, cfg.split, n, fee_, tax_, rank=True, sizing="risk")
                pf[f"{n}排序·熔斷"] = portfolio(trades, hist, dates, cfg.split, n, fee_, tax_, rank=True, breaker=True)
                pf[f"{n}排序·風險＋熔斷"] = portfolio(trades, hist, dates, cfg.split, n, fee_, tax_, rank=True,
                                                   sizing="risk", breaker=True)
            res["alpha"].update({k: decompose(pf[k]["full"], bench0050, cfg.split, extra={"股票池等權": eqw})
                                 for k in pf if "·" in k})
        if vi == 0:
            full0 = {k: v.pop("full") for k, v in pf.items()}
            res["portfolio"] = pf
        else:     # 對照組只留 10 份（代號順序）與 10／20／30 份排序的數字，不留曲線
            res["portfolio"] = {k: {x: y for x, y in pf[k].items() if x not in ("curve", "full")}
                                for k in ("10", "10排序", "20排序", "30排序")}
        if vi == 0 and cfg.study:
            from .study import condition_study
            res["conditions"] = condition_study(hist, dates, universe, P, S, cfg.split, rcache, regimes)
        if rcache is not rec_cache:     # 非預設指標參數的快取用完就丟，省記憶體
            rec_caches.pop(tuple(P.get(k) for k in INDICATOR_PARAMS), None)
        if events is not None:
            res["events"] = summarize_events(events, baseline, cfg.split)
            res["eventCount"] = len(events)
            res["tradeList"] = trades
            res["byHalfYear"] = {hy: summarize_trades([t for t in trades if half_year(t["entry"]) == hy], "99999999")["全期"]
                                 for hy in sorted({half_year(t["entry"]) for t in trades})}
            res["byTag"] = {tag: summarize_trades([t for t in trades if tag in t["tags"]], cfg.split)
                            for tag in sorted({x for t in trades for x in t["tags"]})}
            res["byReason"] = {r: summarize_trades([t for t in trades if t["reason"] == r], cfg.split)["全期"]
                               for r in sorted({t["reason"] for t in trades})}
        results.append(res)
    scan_res = None
    if cfg.scan:
        from .scan import study as scan_study
        scan_res = scan_study(db, dates, cfg.split, progress=(lambda i, n: progress(len(cfg.variants), len(cfg.variants) + 1, i, n))
                              if progress else None)
    bench = benchmarks(db, hist, dates, cfg.split)
    # 抱 0050、只用大盤條件決定進出
    from .macro import foreign_signals
    P1 = {**P0, **{k: v for k, v in (cfg.variants[0][1] or {}).items() if not k.startswith("_")}}

    def fexit(n):
        return lambda m, reg: (lambda h: h[1] >= n and h[0] >= n)(foreign_signals(m, P1))
    def ok(m, *ks):
        return all(m.get(k) is not None for k in ks)

    def bear(m, ma="20", tol=0.0):
        """加權指數在均線下（扣 tol%）且均線下彎。"""
        c, a, b = m.get("mktClose"), m.get(f"mktMa{ma}"), m.get(f"mktMa{ma}Prev")
        return ok(m, "mktClose", f"mktMa{ma}", f"mktMa{ma}Prev") and c < a * (1 - tol / 100) and a < b

    def days2(f):
        """要連 2 天成立才空手；空手後要連 2 天不成立才買回。"""
        st = {"prev": False, "out": False}

        def g(m, reg):
            now = f(m, reg)
            if now and st["prev"]:
                st["out"] = True
            elif not now and not st["prev"]:
                st["out"] = False
            st["prev"] = now
            return st["out"]
        return g
    timing_rules = {
        "0050＋外資撤出（3 項）時空手": fexit(3),
        "0050＋外資撤出（2 項）時空手": fexit(2),
        "0050＋大盤非多頭時空手": lambda m, reg: reg in ("盤整", "空頭"),
        "0050＋大盤空頭時空手": lambda m, reg: reg == "空頭",
        "0050＋外資撤出（2 項）且大盤非多頭時空手": lambda m, reg: fexit(2)(m, reg) and reg in ("盤整", "空頭"),
        # 「大盤空頭空手」的穩健性：相鄰的定義
        "空頭（連 2 日）時空手": days2(lambda m, reg: bear(m)),
        "空頭（跌破月線 1% 且下彎）時空手": lambda m, reg: bear(m, tol=1),
        "空頭（跌破月線 2% 且下彎）時空手": lambda m, reg: bear(m, tol=2),
        "季線空頭（跌破下彎季線）時空手": lambda m, reg: bear(m, "60"),
        "只要跌破月線就空手": lambda m, reg: ok(m, "mktClose", "mktMa20") and m["mktClose"] < m["mktMa20"],
        "只要月線下彎就空手": lambda m, reg: ok(m, "mktMa20", "mktMa20Prev") and m["mktMa20"] < m["mktMa20Prev"],
    }
    timing = {k: timed_0050(db, hist, dates, cfg.split, P1, f) for k, f in timing_rules.items()}
    combo = {}
    h50 = History(db, ["0050"], dates[-1]).adj["0050"]
    hold = [(d, h50[d]["close"]) for d in dates if h50.get(d) and h50[d].get("close")]
    sig = full0.get("30排序") if results else None
    if hold and sig:
        combo["一半抱 0050、一半照訊號（30 份排序）"] = mix(hold, sig, .5, cfg.split)
        tb = timing["0050＋大盤空頭時空手"].get("full")
        if tb:
            for w in (.3, .5, .7):
                combo[f"{w * 100:.0f}% 0050＋空頭空手、{100 - w * 100:.0f}% 照訊號（30 份排序）"] = mix(tb, sig, w, cfg.split)
    for v in timing.values():
        v.pop("full", None)
    bh = {}
    for tag in sorted({x for u in universe.values() for tags in u.values() for x in tags}):
        rets = []
        for code in codes:
            ds = [d for d in dates if code in universe[d] and tag in universe[d][code] and d in hist.adj[code]]
            if len(ds) >= 2:
                a, b = hist.adj[code][ds[0]]["close"], hist.adj[code][ds[-1]]["close"]
                if a and b:
                    rets.append((b / a - 1) * 100)
        bh[tag] = _stats(rets)
    return {"config": {"start": cfg.start, "end": cfg.end, "split": cfg.split, "universe": cfg.universe,
                       "maxAdds": cfg.max_adds, "horizons": list(HORIZONS)},
            "coverage": coverage, "baseline": {"|".join(k): v for k, v in baseline.items()},
            "buyHold": bh, "benchmarks": bench, "timing": timing, "combo": combo, "results": results, "scan": scan_res}


def parse_grid(items: list[str]) -> list[tuple[str, dict]]:
    """["profitTargetPct=8,10,15", "stopLossPct=8,10"] → 笛卡兒積（最多 60 組），第一組永遠是目前設定。"""
    axes = []
    for it in items or []:
        k, _, vs = it.partition("=")
        vals = [float(v) if "." in v else int(v) for v in vs.split(",") if v.strip()]
        if not k or not vals:
            raise ValueError(f"參數組合格式錯誤：{it}（例：profitTargetPct=8,10,15）")
        axes.append([(k.strip(), v) for v in vals])
    combos = [dict(c) for c in itertools.product(*axes)] if axes else []
    if len(combos) > 60:
        raise ValueError(f"參數組合 {len(combos)} 組太多（上限 60）")
    return [("目前設定", {})] + [("、".join(f"{k}={v}" for k, v in c.items()), c) for c in combos]


# ---------------- 規則對照 ----------------
# 對照組＝（名稱, 覆寫）。覆寫除了參數，還可以有：
#   "_drop": [條件 id...]       從規則中拿掉這些條件（any／all 清單裡的項目；整條規則只剩它時，整條規則拿掉）
#   "_replace": {舊 id: 新 id}  把條件換成另一個（例如單日法人 → 5 日累計）
VETO_RULE = "否決"


def _veto_ids(settings: dict) -> list[str]:
    for r in settings["playbooks"]["entry"]:
        if r.get("label") == VETO_RULE and isinstance(r.get("when"), dict) and "any" in r["when"]:
            return [x for x in r["when"]["any"] if isinstance(x, str)]
    return []


def preset_variants(names: list[str], settings: dict) -> list[tuple[str, dict]]:
    """內建的規則對照組：
    flatturn 月線由下彎轉平＋5 日線向上的上車：另開路線（含帶量紅K、相鄰門檻）、只用這條
    giveback 保本線高原（曾賺 12／15／20% × 回吐到 3／5／7%）、大戶減碼 1.0、保本線＋大戶減碼合併
    rank 排序改用 60 日均量、股價強度；中型股最多佔 1/3、一半
    review 外部健檢建議：量縮豁免限月線未下彎、外資撤出門檻、加碼前提、保本線、大戶減碼
    sens 關鍵參數各 ±20%（約 16 組，跑比較久）
    midcap 不上中型股（不在清單的／含清單）、不上上櫃、兩者都不上、只上大型
    bias 月線乖離上限（8／10／12／15%）、回測月線限近 3／5 日、兩者合併
    quiet   量縮不停損的穩健性：門檻 0.7～1.0 倍、只套停損／獲利出場、＋法人剛開始連買、不加碼
    accel   斜率變化×成交量變化×法人慣性（出場：減速＋量增、只看減速、慣性中斷；減碼；量縮不停損；上車：剛開始連買、持續買超）
    v07     v0.7（前一版：沒有量縮不停損）
    v08     v0.8 候選：v0.7 不加碼、A＋B 含／不加碼、A＋乾淨紅K、A＋不追高
    audit   個股訊號修復稽核（v0.6 為底）：v0.6 含／不加碼、Fix A～D、全修復含／不加碼
    neon    外部建議：不加碼、法人只看 5 日、轉買須力道、不追高、實體紅K、出貨警訊拿掉爆量長黑、多頭獲利出場放寬、全上
    largecap 大型權值股：停損放寬（3%、5%、不因法人賣超、連 2 日）、不追高（距月線 4%、6%）、盤整不進場（月線 10 日 1%、2%）
    climate-grid  v0.6 穩健性：v0.5、外資撤出 2 項、3 項但期貨空單 1000／4000 口、新台幣貶 0.2／0.5%
    v05     前一版規則
    climate 大盤環境（以 v0.5 為底）：市場廣度 30／40／50%、指數漲廣度跌、外資撤出（3 項、2 項）、外資撤出＋廣度
    tdcc    集保籌碼集中（大戶連升＋股東人數連降）：試單、試單須集中、上車須集中、上車須大戶連升
    settled 起漲前籌碼沉澱：試單、試單須沉澱、上車須沉澱
    trial   加「試單」規則（另一組同時拿掉大盤逆風）
    bullhold／bullstop／bull  大盤多頭時不因警訊減碼／放寬月線停損／兩者都做
    v04／v03  前幾版規則（整套換掉）
    veto    否決條件逐條拿掉（每條一組），再加「全部拿掉」
    inst1d  法人條件改回看單日
    market  拿掉「大盤逆風」"""
    out: list[tuple[str, dict]] = []
    for n in [x.strip() for x in names for x in x.split(",") if x.strip()]:
        if n == "veto":
            ids = _veto_ids(settings)
            out += [(f"不用否決：{i}", {"_drop": [i]}) for i in ids]
            if ids:
                out.append(("不用任何否決", {"_drop": ids}))
        elif n == "inst1d":
            out.append(("法人看單日", {"_replace": {"inst5dBuy": "instBuy", "trustBuyConflict5d": "trustBuyConflict"}}))
        elif n == "v04":
            from .rules import v04_playbooks
            out.append(("v0.4（前一版）", {"_playbooks": v04_playbooks()}))
        elif n == "v03":
            from .rules import v03_playbooks
            out.append(("v0.3", {"_playbooks": v03_playbooks()}))
        elif n == "trial":
            from .rules import trial_playbooks
            out.append(("加試單", {"_playbooks": trial_playbooks()}))
            out.append(("加試單＋不用大盤逆風", {"_playbooks": trial_playbooks(), "_drop": ["marketWeak"]}))
        elif n == "settled":
            from .rules import settled_playbooks, trial_playbooks
            out.append(("加試單", {"_playbooks": trial_playbooks()}))
            out.append(("加試單（須籌碼沉澱）", {"_playbooks": trial_playbooks(settled=True)}))
            out.append(("上車須籌碼沉澱", {"_playbooks": settled_playbooks()}))
        elif n == "tdcc":
            from .rules import settled_playbooks, trial_playbooks, trial_with
            out.append(("加試單", {"_playbooks": trial_playbooks()}))
            out.append(("加試單（須籌碼集中）", {"_playbooks": trial_with("chipsGathering")}))
            out.append(("上車須籌碼集中", {"_playbooks": settled_playbooks("chipsGathering")}))
            out.append(("上車須大戶連升（不看股東人數）", {"_playbooks": settled_playbooks("chipsGathering"), "holdersDownWeeksMin": 0}))
        elif n in ("bullhold", "bullstop", "bull"):
            from .rules import bull_playbooks
            name = {"bullhold": "多頭不因警訊減碼", "bullstop": "多頭放寬月線停損", "bull": "多頭不減碼＋放寬停損"}[n]
            out.append((name, {"_playbooks": bull_playbooks(hold=n != "bullstop", stop=n != "bullhold")}))
        elif n == "bullstop-grid":   # 穩健性：放寬幅度換成相鄰數值，以及只放寬幅度（保留「跌破月線＋法人賣超」停損）
            from .rules import bull_playbooks, v04_playbooks
            for v in (2, 2.5, 3, 4, 5):
                out.append((f"多頭放寬月線停損 {v}%", {"_playbooks": bull_playbooks(stop=True), "breakMaBullPct": v}))
            pb = bull_playbooks(stop=True)
            base = next(r for r in v04_playbooks()["hold"] if r.get("label") == "停損")["when"]["any"]
            for r in pb["hold"]:
                if r.get("label") == "停損":
                    r["when"]["any"] = [x if not (isinstance(x, dict) and "instNetSell" in (x.get("all") or [])) else
                                        next(y for y in base if isinstance(y, dict) and "instNetSell" in (y.get("all") or []))
                                        for x in r["when"]["any"]]
            out.append(("多頭只放寬幅度 3%（法人賣超停損照舊）", {"_playbooks": pb}))
        elif n == "climate":   # 大盤環境：市場廣度、外資態度（現貨＋期貨＋匯率）
            from .rules import veto_with
            for v in (30, 40, 50):
                out.append((f"廣度 < {v}% 不上車", {"_playbooks": veto_with("breadthWeak"), "breadthMinPct": v}))
            out.append(("指數漲、廣度跌不上車", {"_playbooks": veto_with("breadthDiverge")}))
            out.append(("外資撤出（3 項）不上車", {"_playbooks": veto_with("foreignExit")}))
            out.append(("外資撤出（2 項）不上車", {"_playbooks": veto_with("foreignExit"), "foreignExitSignals": 2}))
            out.append(("外資撤出＋廣度 < 40% 不上車", {"_playbooks": veto_with("foreignExit", "breadthWeak")}))
        elif n == "v07":
            from .rules import v07_playbooks
            out.append(("v0.7（前一版）", {"_playbooks": v07_playbooks()}))
        elif n == "v06":
            from .rules import v06_playbooks
            out.append(("v0.6（前一版）", {"_playbooks": v06_playbooks()}))
        elif n == "audit":   # Neon 的個股訊號修復稽核（以 v0.6 為底；目前預設 v0.7 ＝ v0.6＋Fix A）
            from .rules import neon_playbooks as nb, v06_playbooks
            fa = dict(inst="5d")
            fb = dict(entry_extra=("biasMa5Ok",), quality="clean")
            fc = dict(no_blowoff=True)
            fd = dict(bull_profit=True)
            allf = {**fa, **fb, **fc, **fd}
            out.append(("v0.6（含加碼）", {"_playbooks": v06_playbooks()}))
            out.append(("v0.6（不加碼）", {"_playbooks": v06_playbooks(), "_maxAdds": 0}))
            out.append(("Fix A：上車強制 5 日法人買超", {"_playbooks": nb(**fa)}))
            out.append(("Fix B：上車不追高＋乾淨紅K", {"_playbooks": nb(**fb)}))
            out.append(("Fix C：移除無差別爆量長黑減碼", {"_playbooks": nb(**fc)}))
            out.append(("Fix D：多頭同步放寬獲利出場", {"_playbooks": nb(**fd)}))
            out.append(("全修復（不加碼）", {"_playbooks": nb(**allf), "_maxAdds": 0}))
            out.append(("全修復（含加碼）", {"_playbooks": nb(**allf)}))
        elif n == "v08":   # v0.8 候選：v0.7（Fix A）再加 Fix B（不追高＋乾淨紅K）
            from .rules import neon_playbooks as nb
            ab = dict(inst="5d", entry_extra=("biasMa5Ok",), quality="clean")
            from .rules import v07_playbooks
            out.append(("v0.7（不加碼）", {"_playbooks": v07_playbooks(), "_maxAdds": 0}))
            out.append(("A＋B（含加碼）", {"_playbooks": nb(**ab)}))
            out.append(("A＋B（不加碼）", {"_playbooks": nb(**ab), "_maxAdds": 0}))
            out.append(("A＋乾淨紅K（不加不追高）", {"_playbooks": nb(inst="5d", quality="clean")}))
            out.append(("A＋不追高（不加乾淨紅K）", {"_playbooks": nb(inst="5d", entry_extra=("biasMa5Ok",))}))
        elif n == "flatturn":   # 月線由下彎轉平＋5 日線向上的上車
            from .rules import flatturn_playbooks as ft
            out.append(("另開路線：月線轉平＋5 日線向上", {"_playbooks": ft("extra")}))
            out.append(("另開路線＋帶量紅K", {"_playbooks": ft("extra", red_k=True)}))
            out.append(("另開路線（前 10 日下彎 ≥ 1%）", {"_playbooks": ft("extra"), "flatPriorPct": 1}))
            out.append(("另開路線（前 10 日下彎 ≥ 3%）", {"_playbooks": ft("extra"), "flatPriorPct": 3}))
            out.append(("另開路線（近 10 日 ±1%）", {"_playbooks": ft("extra"), "flatNowPct": 1}))
            out.append(("只用月線轉平上車（取代趨勢向上）", {"_playbooks": ft("only")}))
        elif n == "giveback":   # review 裡保本線 15%→3%／5% 內外都贏：確認是一片高原、不是剛好碰到的尖峰
            for pk in (12, 15, 20):
                for fl in (3, 5, 7):
                    out.append((f"保本線：曾賺 {pk}% 回吐到 {fl}%", {"givebackPeak": pk, "givebackFloor": fl}))
            out.append(("大戶減碼：週減 ≥ 1.0 百分點", {"whaleDropPts": 1.0}))
            out.append(("保本線 15%→5%＋大戶減碼 0.5", {"givebackPeak": 15, "givebackFloor": 5, "whaleDropPts": 0.5}))
            out.append(("保本線 15%→3%＋大戶減碼 0.5", {"givebackPeak": 15, "givebackFloor": 3, "whaleDropPts": 0.5}))
        elif n == "rank":   # 投資組合挑股的排序方式、股票組上限（不改買賣訊號，只改訊號太多時挑哪些）
            out.append(("排序：法人買超 ÷ 60 日均量", {"_score": "flow60"}))
            out.append(("排序：股價強度（收盤 ÷ 季線）", {"_score": "mom"}))
            out.append(("中型股最多佔 1/3", {"_groupCap": [("中型", 1 / 3)]}))
            out.append(("中型股最多佔一半", {"_groupCap": [("中型", 0.5)]}))
        elif n == "review":   # 外部健檢建議（2026-12-07）
            from .rules import default_playbooks, replace_cond
            out.append(("量縮豁免：月線下彎時不適用", {"_playbooks": replace_cond(
                default_playbooks(), "notVolQuiet", {"any": ["notVolQuiet", "ma20Down"]})}))
            out.append(("外資撤出：期貨 5000 口、台幣 0.8%", {"foreignFutChgLots": 5000, "foreignFxPct": 0.8}))
            out.append(("外資撤出：期貨 8000 口、台幣 1.0%", {"foreignFutChgLots": 8000, "foreignFxPct": 1.0}))
            out.append(("加碼前提：獲利 ≥ 5%", {"addMinProfit": 5}))
            out.append(("加碼前提：獲利 ≥ 8%", {"addMinProfit": 8}))
            out.append(("保本線：曾賺 15% 回吐到 3%", {"givebackPeak": 15, "givebackFloor": 3}))
            out.append(("保本線：曾賺 15% 回吐到 5%", {"givebackPeak": 15, "givebackFloor": 5}))
            out.append(("大戶減碼：週減 ≥ 0.2 百分點", {"whaleDropPts": 0.2}))
            out.append(("大戶減碼：週減 ≥ 0.5 百分點", {"whaleDropPts": 0.5}))
        elif n == "sens":   # 參數敏感度：關鍵參數各 ±20%，看績效會不會突然崩掉
            from .analysis import DEFAULT_RULES
            for k, lab in (("stopLossPct", "停損"), ("profitTargetPct", "獲利目標"), ("volQuietRatio", "量縮門檻"),
                           ("inst5dPct", "法人 5 日買超"), ("volRatio", "帶量紅 K 量比"), ("pullbackPct", "回測月線距離"),
                           ("breakMaPct", "跌破月線幅度"), ("biasHighPct", "乖離過大")):
                v0 = {p["id"]: p["value"] for p in (settings or {}).get("params") or []}.get(k, DEFAULT_RULES[k])
                for f in (0.8, 1.2):
                    v = round(v0 * f, 4)
                    out.append((f"{lab} {v:g}（{'−' if f < 1 else '+'}20%）", {k: v}))
        elif n == "midcap":   # 中型股（不在觀察清單）樣本內每半年都賠：不上車，空出的位子讓其他股票遞補
            out.append(("不上中型（清單內的照上）", {"_skipTags": [("中型",)]}))
            out.append(("不上中型（含清單內的）", {"_skipTags": [("中型",), ("中型", "觀察清單")]}))
            out.append(("不上上櫃（清單內的照上）", {"_skipTags": [("上櫃",)]}))
            out.append(("不上中型、上櫃（清單內的照上）", {"_skipTags": [("中型",), ("上櫃",)]}))
            out.append(("只上大型（不上中型、上櫃、只在清單的）", {"_skipTags": [("中型",), ("上櫃",), ("觀察清單",),
                                                                ("中型", "觀察清單"), ("上櫃", "觀察清單")]}))
        elif n == "bias":   # 外部建議：月線乖離太大不追（「回測月線有守」可能是 10 天前的事，之後已經噴出一段）
            from .rules import entry_with
            for v in (8, 10, 12, 15):
                out.append((f"上車時月線乖離 ≤ {v}%", {"_playbooks": entry_with("notExtendedMa20"), "maxBiasMa20Pct": v}))
            for d in (3, 5):
                out.append((f"回測月線限近 {d} 日（原 10 日）", {"pullbackDays": d}))
            out.append(("近 5 日回測＋乖離 ≤ 12%", {"_playbooks": entry_with("notExtendedMa20"), "maxBiasMa20Pct": 12, "pullbackDays": 5}))
        elif n == "quiet":   # 「量縮時不因跌破月線出場」的穩健性：相鄰門檻、只套停損／獲利出場、疊加法人剛開始連買
            from .rules import accel_playbooks as ap
            for v in (0.7, 0.8, 0.9, 1.0):
                out.append((f"量縮不停損：門檻 {v} 倍", {"_playbooks": ap(quiet_ma=True), "volQuietRatio": v}))
            out.append(("量縮不停損：只套停損", {"_playbooks": ap(quiet_ma="stop")}))
            out.append(("量縮不停損：只套獲利出場", {"_playbooks": ap(quiet_ma="profit")}))
            out.append(("量縮不停損＋法人剛開始連買", {"_playbooks": ap(quiet_ma=True, entry_extra=("instEarly",))}))
            out.append(("量縮不停損（不加碼）", {"_playbooks": ap(quiet_ma=True), "_maxAdds": 0}))
        elif n == "accel":   # 斜率變化×成交量變化×法人慣性
            from .rules import accel_playbooks as ap
            dv = {"all": ["slopeDecel", "volExpand"]}
            out.append(("出場：減速＋量增", {"_playbooks": ap(exit_when=dv)}))
            out.append(("出場：只看減速", {"_playbooks": ap(exit_when="slopeDecel")}))
            out.append(("減碼：減速＋量增", {"_playbooks": ap(reduce_when=dv)}))
            out.append(("量縮時不因跌破月線出場", {"_playbooks": ap(quiet_ma=True)}))
            out.append(("出場：法人慣性中斷", {"_playbooks": ap(exit_when="instBreak")}))
            out.append(("出場：慣性中斷＋減速", {"_playbooks": ap(exit_when={"all": ["instBreak", "slopeDecel"]})}))
            out.append(("出場：慣性中斷或（減速＋量增）", {"_playbooks": ap(exit_when={"any": ["instBreak", dv]})}))
            out.append(("上車：法人剛開始連買（2～4 天）", {"_playbooks": ap(entry_extra=("instEarly",))}))
            out.append(("上車：法人持續買超（10 日 ≥ 7 天）", {"_playbooks": ap(entry_extra=("instPersistent",))}))
        elif n == "neon":   # 外部建議：堵法人轉買後門、不追高、實體紅K、持有面少洗盤、不加碼對照
            from .rules import neon_playbooks as nb
            out.append(("不加碼（只看上車訊號）", {"_maxAdds": 0}))
            out.append(("上車只看法人 5 日累計", {"_playbooks": nb(inst="5d")}))
            out.append(("法人轉買須當日買超 ≥ 3%", {"_playbooks": nb(inst="strong")}))
            out.append(("上車加不追高（距 5 日線 ≤ 5%）", {"_playbooks": nb(entry_extra=("biasMa5Ok",))}))
            out.append(("上車改實體紅K（上影 < 40%）", {"_playbooks": nb(quality=True)}))
            out.append(("出貨警訊拿掉爆量長黑", {"_playbooks": nb(no_blowoff=True)}))
            out.append(("多頭時獲利出場放寬", {"_playbooks": nb(bull_profit=True)}))
            out.append(("四刀全上", {"_playbooks": nb(inst="5d", entry_extra=("biasMa5Ok",), quality=True, no_blowoff=True, bull_profit=True)}))
            out.append(("四刀全上＋不加碼", {"_playbooks": nb(inst="5d", entry_extra=("biasMa5Ok",), quality=True, no_blowoff=True, bull_profit=True),
                                         "_maxAdds": 0}))
        elif n == "largecap":   # 大型權值股：停損放寬、不追高、盤整不進場（看報表的「依股票組」比較大型／中型／上櫃）
            from .rules import entry_with, stop_variant
            out.append(("停損：跌破月線 3% 才算", {"breakMaPct": 3}))
            out.append(("停損：跌破月線 5% 才算", {"breakMaPct": 5, "breakMaBullPct": 5}))
            out.append(("停損：不因月線＋法人賣超", {"_playbooks": stop_variant("nosell")}))
            out.append(("停損：連 2 日在月線下", {"_playbooks": stop_variant("two")}))
            out.append(("不追高：距月線 ≤ 4%", {"_playbooks": entry_with("notExtendedMa20"), "maxBiasMa20Pct": 4}))
            out.append(("不追高：距月線 ≤ 6%", {"_playbooks": entry_with("notExtendedMa20"), "maxBiasMa20Pct": 6}))
            out.append(("盤整不進場：月線 10 日 ≥ 1%", {"_playbooks": entry_with("ma20Trending"), "ma20SlopePct": 1}))
            out.append(("盤整不進場：月線 10 日 ≥ 2%", {"_playbooks": entry_with("ma20Trending"), "ma20SlopePct": 2}))
        elif n == "v05":
            from .rules import v05_playbooks
            out.append(("v0.5（前一版）", {"_playbooks": v05_playbooks()}))
        elif n == "climate-grid":   # v0.6 穩健性：外資撤出的門檻換成相鄰數值
            from .rules import v05_playbooks
            out.append(("v0.5（不看外資）", {"_playbooks": v05_playbooks()}))
            out.append(("外資撤出 2 項", {"foreignExitSignals": 2}))
            for lots, fx in ((1000, 0.3), (4000, 0.3), (2000, 0.2), (2000, 0.5), (1000, 0.2), (4000, 0.5)):
                out.append((f"3 項：空單 {lots} 口、貶 {fx}%", {"foreignFutChgLots": lots, "foreignFxPct": fx}))
        elif n == "market":
            out.append(("不用大盤逆風", {"_drop": ["marketWeak"]}))
        else:
            raise ValueError(f"未知的對照組：{n}（可用：giveback、rank、review、sens、midcap、bias、quiet、accel、flatturn、v08、v07、audit、v06、neon、largecap、climate、climate-grid、v05、tdcc、settled、trial、bullhold、bullstop、bullstop-grid、bull、veto、inst1d、market、v04、v03）")
    return out


def _transform(expr, drop: set, rep: dict):
    """回傳轉換後的規則運算式；整個運算式被拿掉時回傳 None。"""
    if isinstance(expr, str):
        return None if expr in drop else rep.get(expr, expr)
    if isinstance(expr, list):
        xs = [y for y in (_transform(x, drop, rep) for x in expr) if y is not None]
        return xs or None
    if isinstance(expr, dict):
        out = dict(expr)
        for k in ("all", "any", "none"):
            if k in out:
                xs = _transform(out[k], drop, rep)
                if xs is None:
                    return None
                out[k] = xs
        if "not" in out:
            x = _transform(out["not"], drop, rep)
            if x is None:
                return None
            out["not"] = x
        if "atLeast" in out:
            of = _transform(out["atLeast"]["of"], drop, rep)
            if of is None:
                return None
            out["atLeast"] = {**out["atLeast"], "of": of, "n": min(out["atLeast"]["n"], len(of))}
        return out
    return expr


def apply_variant(settings: dict, over: dict) -> tuple[dict, dict]:
    """（設定, 參數覆寫）：把 _drop／_replace 套到規則上。"""
    drop, rep = set(over.get("_drop") or []), dict(over.get("_replace") or {})
    params = {k: v for k, v in over.items() if not k.startswith("_")}
    S = copy.deepcopy(settings)
    if over.get("_playbooks"):
        S["playbooks"] = copy.deepcopy(over["_playbooks"])
    if drop or rep:
        for side in ("entry", "hold"):
            rules = []
            for r in S["playbooks"].get(side) or []:
                if r.get("default"):
                    rules.append(r)
                    continue
                w = _transform(r["when"], drop, rep)
                if w is not None:
                    rules.append({**r, "when": w})
            S["playbooks"][side] = rules
    return S, params


def to_json(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False, indent=1, default=str)

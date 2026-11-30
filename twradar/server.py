"""Web API 與網頁 UI（標準函式庫 http.server）。

權限（見 auth.py）：
- 唯讀：唯讀 token（`Authorization: Bearer`、`X-Token` 或 `?token=`），可讀取所有資料。
- 管理者：管理 token（只接受標頭）或網頁密碼登入（cookie），可修改設定、觸發抓取、匯出資料庫。
不需登入：/api/v1/health、/api/v1/auth/login、/api/v1/auth/me、/api/v1/auth/logout。
"""
from __future__ import annotations

import csv
import io
import json
import logging
import mimetypes
import re
import tempfile
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import __version__
from .dates import is_weekend, norm_date, to_date
from .analysis import DEFAULT_RULES, LIGHT_LABEL, evaluate, indicators_many, rules_of, run_analysis
from .auth import COOKIE, SESSION_DAYS, AuthError, Authenticator, Credentials, TokenPasswordAuthenticator
from . import labels as L
from .settings import CODE_RE, SettingsError, SettingsStore, mask, stock as new_stock
from .config import Config, now_tw
from .db import DB
from .jobs import STATUS_TEXT, Crawler, Scheduler, Worker, prev_weekday, today

log = logging.getLogger("twradar.server")
ADMIN_ONLY = ("settings", "export")  # 這些路徑連讀取都需要管理者
MAX_BODY = 2 * 1024 * 1024           # 單一請求 JSON 上限（2 MB）
WEB = Path(__file__).parent / "web"


class _HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status

CSV_COLS = ["code", "name", "market", "light", "lightLabel", "close", "chgPct", "vol", "vol5", "ma20", "ma60",
            "prevHigh", "foreign", "trust", "dealer", "foreignStreak", "trustStreak", "foreign5d", "trust5d",
            "marginChg", "shortChg", "volRatio", "maDistPct", "needs", "warnings", "missing", "source"]


def iso(d: str) -> str:
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}"


def parse_date(s: str | None) -> str | None:
    if not s:
        return None
    d = norm_date(s)
    return d if d and re.fullmatch(r"\d{8}", d) else None


class App:
    def __init__(self, cfg: Config, db: DB, settings: SettingsStore, start_background: bool = True,
                 crawler: Crawler | None = None, authenticator: Authenticator | None = None):
        self.cfg = cfg
        self.db = db
        self.settings = settings
        self.auth = authenticator or TokenPasswordAuthenticator(cfg)
        self.crawler = crawler or Crawler(db, cfg, settings)
        self.worker = Worker(self.crawler)
        self.scheduler = Scheduler(self.crawler, self.worker) if start_background else None

    # ---------- 組資料 ----------
    def market_of(self, d: str) -> dict:
        m = self.db.one("SELECT * FROM market WHERE date=?", (d,))
        if not m:
            return {}
        m = dict(m)
        return {"taiex": m["taiex"], "taiexChg": m["taiex_chg"], "taiexChgPct": m["taiex_chg_pct"],
                "foreignAmt": None if m["foreign_amt"] is None else round(m["foreign_amt"] / 1e8, 2),
                "trustAmt": None if m["trust_amt"] is None else round(m["trust_amt"] / 1e8, 2),
                "dealerAmt": None if m["dealer_amt"] is None else round(m["dealer_amt"] / 1e8, 2),
                "unit": "億元", "source": m["src"], "climate": self.climate_of(d)}

    def flows(self, days: int = 120, until: str | None = None) -> dict:
        """資金流向頁：大盤、三大法人現貨、融資金額增減、外資台指期、匯率、市場廣度（每日序列）＋最新外資態度。"""
        days = max(10, min(int(days), 500))
        m = self.db.q("SELECT * FROM market WHERE taiex IS NOT NULL AND date<=? ORDER BY date DESC LIMIT ?",
                      (until or "99999999", days))[::-1]
        if not m:
            return {"dates": [], "series": {}, "climate": None}
        a, z = m[0]["date"], m[-1]["date"]
        mac = {r["date"]: dict(r) for r in self.db.q("SELECT * FROM macro WHERE date>=? AND date<=?", (a, z))}
        mg = {r["date"]: r["amt"] for r in self.db.q(
            "SELECT g.date AS date, SUM((g.margin_bal - g.margin_prev) * q.close) * 1000 AS amt FROM margin g "
            "JOIN quotes q ON q.date = g.date AND q.code = g.code WHERE g.date>=? AND g.date<=? "
            "AND g.margin_bal IS NOT NULL AND g.margin_prev IS NOT NULL AND q.close IS NOT NULL GROUP BY g.date", (a, z))}
        e8 = lambda v: None if v is None else round(v / 1e8, 2)  # noqa: E731
        dates = [r["date"] for r in m]
        ser = {
            "taiex": [r["taiex"] for r in m],
            "foreign": [e8(r["foreign_amt"]) for r in m],
            "trust": [e8(r["trust_amt"]) for r in m],
            "dealer": [e8(r["dealer_amt"]) for r in m],
            "margin": [e8(mg.get(d)) for d in dates],
            "futForeign": [(mac.get(d) or {}).get("fut_foreign") for d in dates],
            "usdTwd": [(mac.get(d) or {}).get("usd_twd") for d in dates],
            "breadth": [(mac.get(d) or {}).get("breadth20") for d in dates],
            "breadth200": [(mac.get(d) or {}).get("breadth200") for d in dates],
        }
        return {"dates": dates, "series": ser, "climate": self.climate_of(z), "date": z, "unit": "億元"}

    def climate_of(self, d: str) -> dict:
        """大盤環境：外資態度（現貨、台指期、匯率，近 5 日）與市場廣度。"""
        from datetime import timedelta

        from .macro import Macro, foreign_signals, history_rank, reading
        f = Macro(self.db, d, (to_date(d) - timedelta(days=40)).strftime("%Y%m%d")).fields(d)
        P = rules_of(self.settings)
        hit, have, why = foreign_signals(f, P)
        need = P.get("foreignExitSignals", 3)
        state = "na" if have < need else "exit" if hit >= need else "ok"
        rank = history_rank(self.db, d, f)
        key = (d, json.dumps(P, sort_keys=True, default=str))
        cache = self.__dict__.setdefault("_sit_cache", {})
        if key not in cache:
            from .macro import situation_stats
            cache.clear()
            cache[key] = situation_stats(self.db, d, P)
        return {**f, "foreignHit": hit, "foreignHave": have, "foreignNeed": need, "foreignWhy": why, "foreignState": state,
                "rank": rank, "reading": reading(f, rank, state, hit, need, P, cache[key])}

    def day_status(self, d: str) -> dict:
        run = self.db.get_run(d)
        an = self.db.one("SELECT * FROM analysis WHERE date=?", (d,))
        if run:
            status = run["status"]
        else:
            status = "holiday" if is_weekend(d) else "not_started"
        a_status = an["status"] if an else "not_started"
        if status in ("running",):
            a_status = "pending" if not an else a_status
        ready = status == "complete" and a_status == "complete"
        if ready:
            text = "抓取與分析皆已完成"
        elif status == "holiday":
            text = "休市"
        else:
            text = STATUS_TEXT.get(status, status) + ("；分析為暫定結果" if a_status == "provisional" else "")
        return {
            "date": iso(d), "status": status, "ready": ready, "statusText": text,
            "crawl": {"status": status, "attempts": run["attempts"] if run else 0,
                      "startedAt": run["started_at"] if run else None, "finishedAt": run["finished_at"] if run else None,
                      "message": run["message"] if run else "",
                      "steps": {s: {"label": self.crawler.step_labels[s], **(run["steps"].get(s, {"status": "pending"}))}
                                for s in self.crawler.step_ids} if run and run["steps"] else {}},
            "analysis": {"status": a_status, "analyzedAt": an["analyzed_at"] if an else None,
                         "summary": json.loads(an["summary"]) if an and an["summary"] else None},
        }

    def day_stocks(self, d: str) -> list[dict]:
        sigs = {r["code"]: json.loads(r["payload"]) for r in self.db.q("SELECT code, payload FROM signals WHERE date=?", (d,))}
        S = self.settings.get()
        R = rules_of(self.settings)
        out = []
        watch = S["watchlist"]
        late = indicators_many(self.db, [w["code"] for w in watch if w["code"] not in sigs], d, R, {w["code"]: w for w in watch})
        alerts = self.db.alerts_for([w["code"] for w in watch], d)
        for w in watch:
            p = sigs.get(w["code"])
            if not p:  # 分析之後才加入的個股：即時計算
                rec = late[w["code"]]
                Pw, Sw, strat = L.resolve(S, w, R)
                p = {"data": rec, "signal": {**evaluate(rec, w, Pw, Sw), "strategy": strat}}
            out.append({"code": w["code"], "name": w["name"], "market": w["market"], "group": L.group_of(w),
                        "labels": w["labels"],
                        "note": w["note"], "keyLevel": w["keyLevel"], "holding": w["holding"], "cost": w["cost"],
                        "shares": w.get("shares"), "data": p["data"], "signal": p["signal"], "alert": alerts.get(w["code"])})
        return out

    def envelope(self, d: str) -> dict:
        st = self.day_status(d)
        stocks = self.day_stocks(d) if st["status"] not in ("holiday", "not_started") else []
        summary = {"go": 0, "wait": 0, "stop": 0, "na": 0}
        for s in stocks:
            summary[s["signal"]["light"]] += 1
        return {"apiVersion": 1, **st, "generatedAt": now_tw().isoformat(timespec="seconds"),
                "rules": rules_of(self.settings), "market": self.market_of(d), "summary": summary, "stocks": stocks,
                "model": self.model_brief()}

    def model_brief(self) -> dict | None:
        from . import tracking
        try:
            return tracking.brief(self.db)
        except Exception:  # noqa: BLE001
            log.exception("讀取模型追蹤摘要失敗")
            return None

    def latest_date(self, ready_only: bool = False) -> str | None:
        rows = self.db.q("SELECT date, status FROM runs WHERE status!='holiday' ORDER BY date DESC LIMIT 30")
        for r in rows:
            if not ready_only:
                return r["date"]
            if self.day_status(r["date"])["ready"]:
                return r["date"]
        return None

    def radar(self, d: str) -> dict:
        """與「右側加碼雷達」網頁工具相容的匯入格式。"""
        env = self.envelope(d)
        m = env["market"]
        return {"schema": "right-side-radar/1", "date": d,
                "watchlist": [{"code": s["code"], "name": s["name"], "market": s["market"], "group": s.get("group") or "",
                               "note": s["note"] or "", "keyLevel": s["keyLevel"], "order": i + 1}
                              for i, s in enumerate(env["stocks"])],
                "days": [{"date": d, "market": {k: m.get(k) for k in ("taiex", "taiexChgPct", "foreignAmt") if m.get(k) is not None},
                          "stocks": {s["code"]: s["data"] for s in env["stocks"] if s["data"]}}]}

    def history(self, code: str, days: int) -> list[dict]:
        q = self.db.q("""SELECT q.date, q.open, q.high, q.low, q.close, q.change, q.volume,
              i.foreign_net, i.trust_net, i.dealer_net, m.margin_bal, m.margin_prev, m.short_bal, m.short_prev
              FROM quotes q LEFT JOIN inst i ON i.code=q.code AND i.date=q.date
              LEFT JOIN margin m ON m.code=q.code AND m.date=q.date
              WHERE q.code=? ORDER BY q.date DESC LIMIT ?""", (code, days + 59))
        rows = [dict(r) for r in q][::-1]
        out = []
        closes = []
        for r in rows:
            closes.append(r["close"])
            c20 = [c for c in closes[-20:] if c is not None]
            c60 = [c for c in closes[-60:] if c is not None]
            lot = lambda v: None if v is None else int(round(v / 1000))
            out.append({"date": iso(r["date"]), "open": r["open"], "high": r["high"], "low": r["low"], "close": r["close"],
                        "change": r["change"], "volume": None if r["volume"] is None else round(r["volume"] / 1000, 1),
                        "foreign": lot(r["foreign_net"]), "trust": lot(r["trust_net"]), "dealer": lot(r["dealer_net"]),
                        "marginBal": r["margin_bal"],
                        "marginChg": None if r["margin_bal"] is None or r["margin_prev"] is None else r["margin_bal"] - r["margin_prev"],
                        "shortBal": r["short_bal"],
                        "ma20": round(sum(c20) / 20, 2) if len(c20) == 20 else None,
                        "ma60": round(sum(c60) / 60, 2) if len(c60) == 60 else None})
        return out[-days:]

    def stock_info(self, code: str) -> dict:
        """個股頁的標頭：名稱、市場、是否在觀察清單、注意／處置，以及雷達對它的判定（以未持有判定；觀察清單的股票照它的設定）。"""
        S = self.settings.get()
        w = next((x for x in S["watchlist"] if x["code"] == code), None)
        q = self.db.one("SELECT name, market FROM quotes WHERE code=? ORDER BY date DESC LIMIT 1", (code,))
        d = self.latest_date()
        out = {"name": (w or {}).get("name") or (q["name"] if q else None), "market": (w or {}).get("market") or (q["market"] if q else None),
               "inWatchlist": w is not None, "date": d, "alert": None, "signal": None}
        if not d or not q:
            return out
        out["alert"] = self.db.alerts_for([code], d).get(code)
        try:
            R = rules_of(self.settings)
            stock = w or {"code": code, "labels": []}
            Pw, Sw, strat = L.resolve(S, stock, R)
            rec = indicators_many(self.db, [code], d, R, {code: stock})[code]
            sig = evaluate(rec, stock, Pw, Sw)
            out["signal"] = {k: sig.get(k) for k in ("light", "lightLabel", "rule", "needs", "warnings", "missing", "hold")}
            out["signal"]["strategy"] = strat
        except Exception:  # noqa: BLE001  判定失敗不影響圖表
            log.exception("stock_info %s", code)
        return out

    def lookup(self, q: str, limit: int = 12) -> list[dict]:
        """用代號或名稱找股票（資料庫裡最近幾個交易日的全市場行情，不連外）。"""
        q = q.strip().upper()
        if not q:
            return []
        ds = [r["date"] for r in self.db.q("SELECT DISTINCT date FROM runs WHERE status!='holiday' ORDER BY date DESC LIMIT 5")]
        if not ds:
            return []
        like = "%" + q.replace("%", "").replace("_", "") + "%"
        rows = self.db.q("SELECT code, name, market, MAX(date) AS d FROM quotes WHERE date>=? AND (code LIKE ? OR UPPER(name) LIKE ?) "
                         "GROUP BY code", (min(ds), like, like))
        have = {w["code"] for w in self.settings.watchlist()}

        def rank(r):
            c, n = r["code"], (r["name"] or "").upper()
            return (0 if c == q or n == q else 1 if c.startswith(q) else 2 if n.startswith(q) else 3, len(c) != 4, c)
        return [{"code": r["code"], "name": r["name"], "market": r["market"], "inWatchlist": r["code"] in have}
                for r in sorted((r for r in rows if CODE_RE.fullmatch(r["code"]) and r["name"]), key=rank)[:limit]]

    def scan(self, d: str | None = None) -> dict:
        """全市場強勢股名單（每個資料日算一次後快取），附上最近一次回溯對各排序方法的驗證。"""
        from . import scan as SC
        d = d or self.latest_date()
        if not d:
            raise ValueError("還沒有任何行情資料")
        cache = self.__dict__.setdefault("_scan_cache", {})
        if d not in cache:
            if len(cache) >= 3:
                cache.pop(next(iter(cache)))
            cache[d] = SC.snapshot(self.db, d)
        have = {w["code"] for w in self.settings.watchlist()}
        snap = cache[d]
        alerts = self.db.alerts_for(None, d)
        run, sc = latest_scan_study()
        val = {}
        for m, v in ((sc or {}).get("methods") or {}).items():
            val[m] = {seg: {k: v["全市場"][seg]["f10"].get(k) for k in ("excess", "se", "hit", "days")}
                      for seg in ("樣本內", "樣本外", "多頭", "盤整", "空頭")}
        from . import scantrack
        try:
            live = scantrack.cached(self.db)
        except Exception:  # noqa: BLE001
            log.exception("讀取全市場追蹤失敗")
            live = None
        return {**snap, "defaultMethod": SC.DEFAULT_METHOD, "validation": val, "validationRun": run, "live": live,
                "methods": {m: {**x, "rows": [{**r, "inWatchlist": r["code"] in have, "alert": alerts.get(r["code"])} for r in x["rows"]]}
                            for m, x in snap["methods"].items()}}

    def labels_view(self) -> list[dict]:
        S = self.settings.get()
        n = {}
        for w in S["watchlist"]:
            for x in w["labels"]:
                n[x] = n.get(x, 0) + 1
        return [{**lb, "count": n.get(lb["name"], 0), "scope": L.scope_of(lb["name"]),
                 "strategy": L.is_strategy(lb["name"])} for lb in S["labels"]]

    def _stock_for(self, S: dict, code: str, labels: list[str] | None = None) -> dict | None:
        """觀察清單裡的設定；不在清單但資料庫有行情的股票，當成沒有標籤的新股票。labels：用編輯中（還沒儲存）的標籤。"""
        w = next((x for x in S["watchlist"] if x["code"] == code), None)
        if w is None:
            if not self.db.one("SELECT 1 AS x FROM quotes WHERE code=? LIMIT 1", (code,)):
                return None
            w = {"code": code, "labels": []}
        if labels is not None:
            w = {**w, "labels": L.clean(labels)}
        return w

    def stock_rules(self, code: str, labels: list[str] | None = None) -> dict | None:
        """這檔股票實際套用的參數，以及每個值來自策略標籤還是全域預設。"""
        S = self.settings.get()
        w = self._stock_for(S, code, labels)
        if not w:
            return None
        lb = L.strategy_of(S, w)
        ov = (lb or {}).get("params") or {}
        return {"code": code, "strategy": lb["name"] if lb else None, "allowAdd": (lb or {}).get("allowAdd", True),
                "affected": sum(1 for x in S["watchlist"] if lb and lb["name"] in x["labels"]),
                "params": [{"id": p["id"], "label": p["label"], "unit": p.get("unit", ""), "default": p["value"],
                            "value": ov.get(p["id"], p["value"]), "source": "label" if p["id"] in ov else "default"}
                           for p in S["params"]]}

    def stock_trades(self, code: str, days: int = 120) -> dict | None:
        """用目前規則（含這檔的策略標籤）模擬近 days 個交易日：如果完全照訊號操作，會在哪裡買、在哪裡賣。
        和回溯分析同一套模擬：訊號隔日開盤執行、加碼最多 2 次、減碼賣一半、退場全賣，扣手續費與證交稅。"""
        from .backtest import BTConfig, History, simulate
        S = self.settings.get()
        w = self._stock_for(S, code)
        if not w:
            return None
        trading = [r["date"] for r in self.db.q("SELECT date FROM market WHERE taiex IS NOT NULL ORDER BY date")]
        if len(trading) < 30:
            return {"code": code, "trades": []}
        days = max(20, min(int(days), 500))
        dates = trading[-days:]
        since = trading[max(0, len(trading) - days - 160)]
        R = rules_of(self.settings)
        Pw, Sw, strat = L.resolve(S, w, R)
        hist = History(self.db, [code], dates[-1], since)
        cfg = BTConfig(start=dates[0], end=dates[-1], split=dates[-1])
        daily: list = []
        trades = simulate(hist, code, dates, {d: {code: {"個股"}} for d in dates}, Pw, Sw, cfg, {}, None, {}, daily)
        return {"code": code, "from": dates[0], "to": dates[-1], "strategy": strat,
                "trades": [{k: t[k] for k in ("entry", "exit", "rule", "reason", "ret", "adds", "reduced", "days", "events")} for t in trades],
                "daily": daily}

    def stock_trial(self, code: str, labels: list[str] | None = None) -> dict | None:
        """用最近一個交易日的資料試算，逐條列出條件是否成立。"""
        S = self.settings.get()
        w = self._stock_for(S, code, labels)
        d = self.latest_date()
        if not w or not d:
            return None
        R = rules_of(self.settings)
        Pw, Sw, strat = L.resolve(S, w, R)
        rec = indicators_many(self.db, [code], d, R, {code: w})[code]
        sig = evaluate(rec, w, Pw, Sw)
        return {"code": code, "date": d, "strategy": strat, "light": sig["light"], "lightLabel": sig["lightLabel"],
                "rule": sig.get("rule"), "needs": sig["needs"], "warnings": sig["warnings"], "missing": sig["missing"],
                "hold": sig.get("hold"), "trace": sig["trace"]}

    def reanalyze_latest(self) -> None:
        d = self.latest_date()
        if d:
            run_analysis(self.db, d, self.settings)

    def system(self) -> dict:
        runs = [dict(r) for r in self.db.q("SELECT date,status,attempts,finished_at,message FROM runs ORDER BY date DESC LIMIT 15")]
        n_days = self.db.one("SELECT COUNT(DISTINCT date) AS n FROM quotes")["n"]
        return {"version": __version__, "now": now_tw().isoformat(timespec="seconds"),
                "worker": self.worker.state(), "backfill": self.db.get_setting("backfill"),
                "nextRuns": self.scheduler.next_runs() if self.scheduler else [],
                "tradingDaysStored": n_days, "watchlistSize": len(self.settings.watchlist()),
                "maxWatchlist": self.cfg.max_watchlist, "finmindFallback": bool(self.settings.source_plan()[1]),
                "sources": {"primary": self.crawler.step_ids, "fallback": [p.id for p in self.crawler.fallback]},
                "settingsError": self.settings.last_error, "holdersDate": self.db.holders_latest(),
                "recentRuns": runs,
                # 讓外部（例如 Claude）只用這一個網址就能掌握狀況
                "recentIssues": [dict(r) for r in self.db.q(
                    "SELECT * FROM events WHERE level IN ('warn','error') ORDER BY id DESC LIMIT 20")],
                "holdersLog": [dict(r) for r in self.db.q(
                    "SELECT * FROM events WHERE message LIKE '%集保%' ORDER BY id DESC LIMIT 5")],
                "backtest": latest_backtest(),
                "tracking": self.tracking(),
                "scanTracking": self.scan_tracking()}

    def scan_tracking(self) -> dict | None:
        from . import scan as SC
        from . import scantrack
        try:
            s = scantrack.cached(self.db)
        except Exception as e:  # noqa: BLE001
            return {"error": repr(e)}
        m = (s.get("methods") or {}).get(SC.DEFAULT_METHOD) or {}
        return {"since": s.get("since"), "latest": s.get("latest"), "days": s.get("days"), "method": SC.DEFAULT_METHOD,
                "vsMarket": m.get("全市場"), "vsTrend": m.get("趨勢股")}

    def tracking(self) -> dict | None:
        from . import tracking
        try:
            return tracking.cached(self.db)
        except Exception as e:  # noqa: BLE001
            log.exception("讀取模型追蹤失敗")
            return {"status": "錯誤", "text": repr(e)}


def latest_backtest() -> dict | None:
    """最新一次回溯分析的摘要（~/twradar-data/backtest/*/result.json）。"""
    from .config import home_dir
    root = home_dir() / "backtest"
    files = sorted(root.glob("*/result.json")) if root.exists() else []
    if not files:
        return None
    try:
        res = json.loads(files[-1].read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return {"file": str(files[-1]), "error": repr(e)}
    r0 = res["results"][0]
    pick = {(e["kind"], e["tag"], e["regime"], e["sample"]): e for e in r0.get("events", [])}
    kinds = sorted({e["kind"] for e in r0.get("events", [])})
    signals = {}
    for k in kinds:
        row = {}
        for reg in ("全部", "多頭", "盤整", "空頭"):
            for smp in ("樣本內", "樣本外"):
                e = pick.get((k, "全部", reg, smp))
                if e and e.get("f20", {}).get("n"):
                    row[f"{reg}/{smp}"] = {h: e.get(h) for h in ("f5", "f10", "f20")}
        signals[k] = row
    by_tag = {tag: {smp: [pick[(k, tag, "全部", smp)]["f20"] for k in ("上車", "加碼") if (k, tag, "全部", smp) in pick]
                    for smp in ("樣本內", "樣本外")} for tag in ("大型", "中型", "上櫃", "觀察清單")}
    return {"run": files[-1].parent.name, "config": res.get("config"), "coverage": res.get("coverage"),
            "trades": r0.get("trades"), "byTag": r0.get("byTag"), "byReason": r0.get("byReason"),
            "byHalfYear": r0.get("byHalfYear"), "signals": signals, "entryByTag": by_tag,
            "buyHold": res.get("buyHold"),
            "variants": [{"name": r["name"], "inSample": r["trades"]["樣本內"], "outSample": r["trades"]["樣本外"]}
                         for r in res["results"]],
            "conditions": _conditions_brief(r0.get("conditions")),
            "scan": _scan_brief(res.get("scan"))}


def latest_scan_study() -> tuple[str | None, dict | None]:
    """最近一次有做「全市場掃描驗證」的回溯（有些回溯會用 --no-scan 略過）。"""
    from .config import home_dir
    root = home_dir() / "backtest"
    for f in sorted(root.glob("*/result.json"), reverse=True)[:10] if root.exists() else []:
        try:
            sc = json.loads(f.read_text(encoding="utf-8")).get("scan")
        except (OSError, ValueError):
            continue
        if sc:
            return f.parent.name, sc
    return None, None


def _conditions_brief(cs: dict | None) -> dict | None:
    """條件研究摘要：趨勢股母體、10 日超額報酬（成立／不成立／差距）與判讀。"""
    if not cs:
        return None
    from .study import verdict
    out = {}
    for cid, row in cs.items():
        r = {"label": row["label"], "side": row["side"]}
        for smp in ("樣本內", "樣本外"):
            cell = row["趨勢股"][smp]
            p, f = cell["pass"]["f10"], cell["fail"]["f10"]
            r[smp] = {"pass": p.get("excess"), "passN": p.get("n", 0), "fail": f.get("excess"), "diff": cell["diff"].get("f10"),
                      "se": p.get("se"), "verdict": verdict(cell)}
        out[cid] = r
    return out


def _scan_brief(sc: dict | None) -> dict | None:
    if not sc:
        return None
    pick = lambda st: {h: {k: st[h].get(k) for k in ("excess", "se", "hit", "days")} for h in ("f5", "f10", "f20")}
    return {"stocks": sc["stocks"], "avgLiquid": sc["avgLiquid"], "avgTrend": sc["avgTrend"], "config": sc["config"],
            "methods": {m: {b: {sg: pick(v[b][sg]) for sg in ("樣本內", "樣本外", "多頭", "盤整", "空頭")} for b in ("全市場", "趨勢股")}
                        for m, v in sc["methods"].items()}}


def make_handler(app: App):
    class H(BaseHTTPRequestHandler):
        server_version = "twradar/" + __version__

        def log_message(self, fmt, *args):
            log.info("%s %s", self.address_string(), fmt % args)

        # ---------- 回應 ----------
        def send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Authorization, X-Token, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def json(self, obj, code: int = 200, extra: dict | None = None):
            self.send(code, json.dumps(obj, ensure_ascii=False, indent=1).encode(), "application/json; charset=utf-8", extra)

        def err(self, code: int, msg: str):
            self.json({"error": msg, "status": code}, code)

        def csv_out(self, rows: list[dict], cols: list[str], filename: str):
            buf = io.StringIO()
            w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            for r in rows:
                w.writerow({k: ("；".join(v) if isinstance(v, list) else v) for k, v in r.items()})
            self.send(200, ("﻿" + buf.getvalue()).encode("utf-8"), "text/csv; charset=utf-8",
                      {"Content-Disposition": f'attachment; filename="{filename}"'})

        def body(self) -> dict:
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                return {}
            try:
                n = int(raw_len)
            except ValueError:
                raise _HttpError(400, "Content-Length 格式錯誤")
            if n < 0:
                raise _HttpError(400, "Content-Length 格式錯誤")
            if n > MAX_BODY:
                raise _HttpError(413, f"請求內容超過上限（{MAX_BODY // (1024 * 1024)} MB）")
            if not n:
                return {}
            try:
                val = json.loads(self.rfile.read(n).decode("utf-8"))
                return val if isinstance(val, dict) else {}
            except Exception:
                return {}

        def credentials(self, qs) -> Credentials:
            cookie = ""
            try:
                jar = SimpleCookie(self.headers.get("Cookie") or "")
                if COOKIE in jar:
                    cookie = jar[COOKIE].value
            except CookieError:
                pass
            bearer = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip() or self.headers.get("X-Token") or ""
            return Credentials(bearer=bearer.strip(), query_token=(qs.get("token") or [""])[0], cookie=cookie,
                               client=self.client_address[0] if self.client_address else "")

        def session_cookie(self, value: str, max_age: int) -> dict:
            secure = "; Secure" if (self.headers.get("X-Forwarded-Proto") or "").lower() == "https" else ""
            return {"Set-Cookie": f"{COOKIE}={value}; Max-Age={max_age}; Path=/; HttpOnly; SameSite=Strict{secure}"}

        # ---------- 路由 ----------
        def do_OPTIONS(self):
            self.send(204, b"", "text/plain")

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            self.route("GET")

        def do_POST(self):
            self.route("POST")

        def do_PUT(self):
            self.route("PUT")

        def do_DELETE(self):
            self.route("DELETE")

        def route(self, method: str):
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            p = u.path.rstrip("/") or "/"
            try:
                if not p.startswith("/api/"):
                    return self.static(p)
                if p == "/api/v1/health":
                    return self.json({"ok": True, "version": __version__, "now": now_tw().isoformat(timespec="seconds")})
                cred = self.credentials(qs)
                if p.startswith("/api/v1/auth/"):
                    return self.auth_api(method, p.split("/")[4] if len(p.split("/")) > 4 else "", cred)
                who = app.auth.authenticate(cred)
                if not who:
                    return self.err(401, "需要 token（Authorization: Bearer <token> 或 ?token=）或管理者登入")
                parts = p.split("/")[3:]
                if (method != "GET" or (parts and parts[0] in ADMIN_ONLY)) and not who.is_admin:
                    return self.err(403, "這個動作需要管理者權限（請用管理密碼登入，或使用管理 token）")
                self.who = who
                return self.api(method, p, qs)
            except (_HttpError, AuthError) as e:
                return self.err(e.status, str(e))
            except SettingsError as e:
                return self.json({"error": "設定不合法：" + str(e), "status": 400, "errors": e.errors}, 400)
            except Exception as e:
                log.exception("request failed")
                return self.err(500, f"伺服器錯誤：{e!r}")

        def static(self, p: str):
            name = "index.html" if p == "/" else p.lstrip("/")
            f = (WEB / name).resolve()
            if WEB.resolve() not in f.parents or not f.is_file():
                return self.err(404, "找不到頁面")
            ctype = mimetypes.guess_type(str(f))[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            self.send(200, f.read_bytes(), ctype)

        def auth_api(self, method: str, action: str, cred: Credentials):
            if action == "login" and method == "POST":
                cookie = app.auth.login(str(self.body().get("password") or ""), cred.client)
                app.db.log("info", f"管理者登入（{cred.client}）")
                return self.json({"ok": True, "role": "admin"}, extra=self.session_cookie(cookie, SESSION_DAYS * 86400))
            if action == "logout" and method == "POST":
                return self.json({"ok": True}, extra=self.session_cookie("", 0))
            who = app.auth.authenticate(cred)
            if action == "me" and method == "GET":
                return self.json({"role": who.role if who else None, "via": who.via if who else None,
                                  "initialPassword": bool(who and who.is_admin and app.cfg.admin_initial_password)})
            if not who or not who.is_admin:
                return self.err(401 if not who else 403, "需要管理者權限")
            if action == "tokens" and method == "GET":
                return self.json(app.auth.tokens())
            if action == "rotate" and method == "POST":
                kind = str(self.body().get("kind") or "")
                tok = app.auth.rotate_token(kind)
                app.db.log("warn", f"{'唯讀' if kind == 'read' else '管理'} token 已重設")
                return self.json({"ok": True, "kind": kind, "token": tok})
            if action == "password" and method == "POST":
                b = self.body()
                cookie = app.auth.change_password(str(b.get("current") or ""), b.get("new"))
                app.db.log("warn", "管理密碼已變更，其他裝置的登入已失效")
                return self.json({"ok": True}, extra=self.session_cookie(cookie, SESSION_DAYS * 86400))
            return self.err(404, "找不到這個 API")

        def settings_api(self, method: str, parts: list[str], qs):
            st = app.settings
            sub = parts[1] if len(parts) > 1 else ""
            if not sub and method == "GET":
                return self.json({"settings": mask(st.get()), "rev": st.rev, "error": st.last_error})
            if not sub and method == "PUT":
                b = self.body()
                saved = st.save(b.get("settings", b))
                app.reanalyze_latest()
                return self.json({"ok": True, "settings": mask(saved), "rev": st.rev})
            if sub == "history" and method == "GET":
                return self.json(st.history())
            if sub == "restore" and method == "POST":
                saved = st.restore(str(self.body().get("id") or ""))
                app.reanalyze_latest()
                return self.json({"ok": True, "settings": mask(saved), "rev": st.rev})
            if sub == "reset" and method == "POST":
                saved = st.reset(str(self.body().get("section") or ""))
                app.reanalyze_latest()
                return self.json({"ok": True, "settings": mask(saved), "rev": st.rev})
            if sub == "export" and method == "GET":
                stamp = now_tw().strftime("%Y%m%d-%H%M")
                body = json.dumps(st.get(), ensure_ascii=False, indent=2).encode()
                return self.send(200, body, "application/json; charset=utf-8",
                                 {"Content-Disposition": f'attachment; filename="twradar-settings-{stamp}.json"'})
            return self.err(404, "找不到這個 API")

        def api(self, method: str, p: str, qs):
            fmt = (qs.get("format") or ["json"])[0]
            parts = p.split("/")[3:]  # 去掉 '', 'api', 'v1'
            head = parts[0] if parts else ""

            if head == "status" and method == "GET":
                return self.json(app.system())

            if head == "scan" and method == "GET":
                try:
                    return self.json(app.scan(norm_date((qs.get("date") or [""])[0]) if qs.get("date") else None))
                except ValueError as e:
                    return self.err(400, str(e))

            if head == "dates" and method == "GET":
                rows = app.db.q("SELECT r.date, r.status, a.status AS astatus, a.summary FROM runs r "
                                "LEFT JOIN analysis a ON a.date=r.date ORDER BY r.date DESC LIMIT 400")
                return self.json([{"date": iso(r["date"]), "status": r["status"],
                                   "analysisStatus": r["astatus"] or "not_started",
                                   "ready": r["status"] == "complete" and r["astatus"] == "complete",
                                   "summary": json.loads(r["summary"]) if r["summary"] else None} for r in rows])

            if head in ("latest", "days") and method == "GET":
                if head == "latest":
                    d = app.latest_date(ready_only=(qs.get("ready") or ["0"])[0] in ("1", "true"))
                    if not d:
                        return self.json({"apiVersion": 1, "status": "not_started", "ready": False,
                                          "statusText": "還沒有任何抓取紀錄", "stocks": []})
                else:
                    d = parse_date(parts[1] if len(parts) > 1 else None)
                    if not d:
                        return self.err(400, "日期格式錯誤，請用 YYYY-MM-DD 或 YYYYMMDD")
                if fmt == "csv":
                    env = app.envelope(d)
                    rows = [{"code": s["code"], "name": s["name"], "market": s["market"], **s["data"],
                             **{k: s["signal"][k] for k in ("light", "lightLabel", "needs", "warnings", "missing",
                                                            "volRatio", "maDistPct")}} for s in env["stocks"]]
                    return self.csv_out(rows, CSV_COLS, f"twradar-{d}.csv")
                if fmt == "radar":
                    return self.json(app.radar(d))
                if fmt == "status":
                    return self.json(app.day_status(d))
                return self.json(app.envelope(d))

            if head == "paper" and method == "GET":
                from . import paper
                return self.json(paper.summary(app.db, S=app.settings.get()))

            if head == "flows" and method == "GET":
                try:
                    n = int((qs.get("days") or ["120"])[0])
                except ValueError:
                    return self.err(400, "days 必須是數字")
                d = parse_date((qs.get("date") or [None])[0]) if qs.get("date") else None
                return self.json(app.flows(n, d))

            if head == "stocks" and len(parts) == 2 and parts[1] == "search" and method == "GET":
                return self.json(app.lookup((qs.get("q") or [""])[0]))

            if head == "labels":
                if method == "GET":
                    return self.json(app.labels_view())
                if method == "PUT":
                    b = self.body()
                    new = b.get("labels")
                    ren = b.get("renames") if isinstance(b.get("renames"), dict) else {}
                    if not isinstance(new, list):
                        return self.err(400, "需要 labels 陣列")

                    def put(s):
                        s["labels"] = [{k: v for k, v in lb.items() if k in ("name", "color", "params", "allowAdd")}
                                       if isinstance(lb, dict) else lb for lb in new]
                        keep = {lb.get("name") for lb in s["labels"] if isinstance(lb, dict)}
                        for w in s["watchlist"]:   # 改名跟著改；被刪掉的標籤從個股拿掉
                            w["labels"] = L.clean([ren.get(x, x) for x in w["labels"] if ren.get(x, x) in keep])
                    app.settings.update(put)
                    app.reanalyze_latest()
                    return self.json({"ok": True, "labels": app.labels_view()})

            if head == "watchlist" and len(parts) == 3 and parts[2] in ("rules", "trial") and method == "GET":
                code = parts[1].upper()
                # labels= 空字串（parse_qs 會丟掉）＝編輯中把標籤都拿掉了
                labs = ([x for x in qs["labels"][0].split(",") if x] if "labels" in qs
                        else [] if re.search(r"[?&]labels=(&|$)", self.path) else None)
                out = app.stock_rules(code, labs) if parts[2] == "rules" else app.stock_trial(code, labs)
                return self.json(out) if out else self.err(404, f"{code} 不在觀察清單，或還沒有資料")

            if head == "stocks" and len(parts) == 3 and parts[2] == "trades" and method == "GET":
                try:
                    n = int((qs.get("days") or ["120"])[0])
                except ValueError:
                    return self.err(400, "days 必須是數字")
                out = app.stock_trades(parts[1].upper(), n)
                return self.json(out) if out is not None else self.err(404, "找不到這檔股票")

            if head == "stocks" and len(parts) >= 3 and parts[2] == "history" and method == "GET":
                code = parts[1].upper()
                try:
                    days = max(5, min(400, int((qs.get("days") or ["120"])[0])))
                except ValueError:
                    return self.err(400, "days 必須是數字")
                rows = app.history(code, days)
                if fmt == "csv":
                    return self.csv_out(rows, list(rows[0].keys()) if rows else ["date"], f"twradar-{code}-history.csv")
                return self.json({"code": code, **app.stock_info(code), "days": len(rows), "rows": rows})

            if head == "settings":
                return self.settings_api(method, parts, qs)

            if head == "watchlist":
                if method == "GET":
                    return self.json(app.settings.watchlist())
                if method == "POST":
                    b = self.body()
                    code, name = str(b.get("code") or "").strip().upper(), str(b.get("name") or "").strip()
                    cur = next((w for w in app.settings.watchlist() if w["code"] == code), None)
                    if cur:   # 更新：沒送的欄位沿用
                        name, b = name or cur["name"], {"market": cur["market"], **b}
                    elif not (code and name and b.get("market")):
                        # 只填代號或名稱：其他從全市場行情帶入
                        q = code or name or str(b.get("q") or "").strip()
                        hits = app.lookup(q, 50)
                        exact = [h for h in hits if q.upper() in (h["code"], (h["name"] or "").upper())]
                        pick = exact[0] if len(exact) == 1 else hits[0] if len(hits) == 1 else None
                        if pick:
                            code, name, b = pick["code"], name or pick["name"], {**b, "market": b.get("market") or pick["market"]}
                        elif not (code and name):
                            return self.err(400, f"找不到「{q}」" + ("，請輸入完整的代號或名稱" if not hits else
                                            "，符合的有：" + "、".join(f"{h['code']} {h['name']}" for h in hits[:8])))
                    market = "TPEx" if str(b.get("market", "")).upper() in ("TPEX", "OTC", "上櫃") else "TWSE"
                    item = new_stock(**{**b, "code": code, "name": name, "market": market})

                    def upsert(s):
                        wl = s["watchlist"]
                        i = next((k for k, w in enumerate(wl) if w["code"] == item["code"]), None)
                        if i is None:
                            pos = b.get("order")
                            wl.insert(int(pos) - 1 if isinstance(pos, int) and pos > 0 else len(wl), item)
                        else:  # 只更新有送來的欄位（舊版網頁不會送 holding、cost 等）
                            given = {k: v for k, v in item.items() if k in b or k in ("code", "name", "market")}
                            if "group" in b and "labels" not in b:   # 舊版網頁：分組
                                given["labels"] = L.clean([*[x for x in wl[i]["labels"] if L.scope_of(x) is not None],
                                                           *item["labels"]])
                            if "keyLevel" not in b and "key_level" in b:
                                given["keyLevel"] = b["key_level"]
                            wl[i] = {**wl[i], **given}
                    app.settings.update(upsert)
                    app.worker.submit(f"補 {item['code']} 歷史", lambda: app.crawler.ensure_history(item))
                    return self.json({"ok": True, "stock": item})
                if method == "DELETE" and len(parts) > 1:
                    code = parts[1].upper()
                    app.settings.update(lambda s: s.__setitem__("watchlist", [w for w in s["watchlist"] if w["code"] != code]))
                    return self.json({"ok": True})

            if head == "rules" and len(parts) > 1 and parts[1] == "catalog" and method == "GET":
                from .rules import catalog
                return self.json(catalog(app.settings.get()))

            if head == "rules":
                if method == "GET":
                    return self.json({"rules": rules_of(app.settings), "defaults": DEFAULT_RULES,
                                      "params": app.settings.get()["params"]})
                if method == "PUT":
                    b = self.body()

                    def setv(s):
                        for prm in s["params"]:
                            v = b.get(prm["id"])
                            if isinstance(v, (int, float)) and not isinstance(v, bool):
                                prm["value"] = v
                    app.settings.update(setv)
                    app.reanalyze_latest()
                    return self.json({"ok": True, "rules": rules_of(app.settings)})

            if head == "crawl" and method == "POST":
                b = self.body()
                d = parse_date(b.get("date")) or (today() if now_tw().hour >= 15 else prev_weekday(today()))
                final = bool(b.get("final"))
                queued = app.worker.submit(f"抓取 {d}{'（最後一次）' if final else ''}（手動）",
                                           lambda: app.crawler.crawl_day(d, final=final))
                return self.json({"ok": True, "queued": queued, "date": iso(d)})

            if head == "analyze" and method == "POST":
                d = parse_date(self.body().get("date")) or app.latest_date()
                if not d:
                    return self.err(400, "沒有可分析的日期")
                return self.json({"ok": True, "date": iso(d), "summary": run_analysis(app.db, d, app.settings)})

            if head == "backfill" and method == "POST":
                raw_days = self.body().get("days")
                if isinstance(raw_days, bool):
                    return self.err(400, "days 必須是數字")
                try:
                    days = int(raw_days or app.cfg.backfill_days)
                except (ValueError, TypeError):
                    return self.err(400, "days 必須是數字")
                if days < 1:
                    return self.err(400, "days 必須是正整數")
                # 標籤含天數：正在補 100 天時再要求補 560 天，會排在後面而不是被忽略
                return self.json({"ok": True, "days": days,
                                  "queued": app.worker.submit(f"補抓歷史資料（{days} 天）", lambda: app.crawler.backfill(days))})

            if head == "events" and method == "GET":
                try:
                    lim = max(1, min(500, int((qs.get("limit") or ["100"])[0])))
                except ValueError:
                    return self.err(400, "limit 必須是數字")
                return self.json([dict(r) for r in app.db.q("SELECT * FROM events ORDER BY id DESC LIMIT ?", (lim,))])

            if head == "export" and len(parts) > 1 and parts[1] == "sqlite" and method == "GET":
                with tempfile.TemporaryDirectory() as td:
                    dest = Path(td) / "twradar.sqlite3"
                    app.db.backup_to(str(dest))
                    data = dest.read_bytes()
                stamp = now_tw().strftime("%Y%m%d-%H%M")
                return self.send(200, data, "application/vnd.sqlite3",
                                 {"Content-Disposition": f'attachment; filename="twradar-{stamp}.sqlite3"'})

            return self.err(404, "找不到這個 API")

    return H


def serve(app: App) -> None:
    httpd = ThreadingHTTPServer((app.cfg.host, app.cfg.port), make_handler(app))
    httpd.daemon_threads = True
    log.info("twradar %s 已啟動：http://%s:%d", __version__, app.cfg.host, app.cfg.port)
    httpd.serve_forever()

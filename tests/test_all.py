"""完整測試：解析器（用實際格式）、訊號判定、端到端（假交易所伺服器 → 抓取 → 分析 → API）。

執行：python -m unittest discover -s tests -v
"""
import io
import json
import os
import sys
import tempfile
import types
import threading
import unittest
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TMP = tempfile.mkdtemp()
os.environ["TWRADAR_HOME"] = TMP

from twradar import dates as D  # noqa: E402
from twradar.providers import build  # noqa: E402
from twradar.providers.common import sign  # noqa: E402
from twradar.analysis import DEFAULT_RULES, evaluate  # noqa: E402
from twradar.config import load_config  # noqa: E402
from twradar.net import FetchError, Fetcher  # noqa: E402

# ---------------- 依 2026/11 實際回應整理的格式 ----------------
T86_FIELDS = ["證券代號", "證券名稱", "外陸資買進股數(不含外資自營商)", "外陸資賣出股數(不含外資自營商)",
              "外陸資買賣超股數(不含外資自營商)", "外資自營商買進股數", "外資自營商賣出股數", "外資自營商買賣超股數",
              "投信買進股數", "投信賣出股數", "投信買賣超股數", "自營商買賣超股數", "自營商買進股數(自行買賣)",
              "自營商賣出股數(自行買賣)", "自營商買賣超股數(自行買賣)", "自營商買進股數(避險)", "自營商賣出股數(避險)",
              "自營商買賣超股數(避險)", "三大法人買賣超股數"]
MARGN_FIELDS = ["代號", "名稱", "買進", "賣出", "現金償還", "前日餘額", "今日餘額", "次一營業日限額", "買進", "賣出",
                "現券償還", "前日餘額", "今日餘額", "次一營業日限額", "資券互抵", "註記"]
QUOTE_FIELDS = ["證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "開盤價", "最高價", "最低價", "收盤價",
                "漲跌(+/-)", "漲跌價差", "最後揭示買價", "最後揭示買量", "最後揭示賣價", "最後揭示賣量", "本益比"]
IDX_FIELDS = ["指數", "收盤指數", "漲跌(+/-)", "漲跌點數", "漲跌百分比(%)", "特殊處理註記"]


def c(n, d=0):
    return f"{n:,.{d}f}"


class FakeExchange:
    """產生 N 個交易日的假資料，格式比照證交所／櫃買中心。"""

    def __init__(self, days, holiday=None, no_margin=None, block_tpex=False, otc_ok=True):
        self.days = days
        self.holiday = holiday or set()
        self.no_margin = no_margin or set()
        self.block_tpex = block_tpex
        self.otc_ok = otc_ok
        self.stocks = {"2330": ("台積電", "TWSE", 2000.0), "2454": ("聯發科", "TWSE", 3500.0), "6488": ("環球晶", "TPEx", 600.0)}
        self.px = {}
        for code, (_, _, base) in self.stocks.items():
            p = base
            for i, d in enumerate(days):
                prev = p
                if d not in self.holiday:  # 休市日價格不變（漲跌是相對前一個交易日）
                    p = round(base * (1 + 0.002 * i) + (5 if i % 2 else -3), 1)
                self.px[(code, d)] = (prev, p, 10_000_000 + i * 100_000)

    taiex: dict = {}      # 加權指數（預設固定 44,257.15）
    flows: dict = {}      # {(代號, 日期): (外資, 投信)} 買賣超股數；預設固定模式
    tdcc_date = None      # 集保資料日（預設最後一天）

    def set_path(self, code, closes, vol=10_000_000):
        """指定某檔的收盤路徑（開盤＝前收、最高＝收＋10、最低＝收－10）。"""
        prev = closes[0]
        for d, p in zip(self.days, closes):
            self.px[(code, d)] = (prev, p, vol)
            prev = p
    tdcc_whale = 80.0     # 千張以上大戶持股比例
    tdcc_retail = 1000    # 1–999 股的人數（散戶人數用）

    def tdcc_csv(self):
        d = self.tdcc_date or self.days[-1]
        lines = ["資料日期,證券代號,持股分級,人數,股數,占集保庫存數比例%"]
        total = 1_000_000_000
        for code in self.stocks:
            rest = (100 - self.tdcc_whale) / 14
            for lv in range(1, 16):
                pct = self.tdcc_whale if lv == 15 else rest
                people = self.tdcc_retail if lv == 1 else 100
                lines.append(f"{d},{code},{lv},{people},{int(total * pct / 100)},{pct:.2f}")
            lines.append(f"{d},{code},16,0,0,0.00")
            lines.append(f"{d},{code},17,{self.tdcc_retail + 1400},{total},100.00")
        lines.append(f"{d},9999,1,1,1,100.00")  # 不在觀察清單：不應存入
        return "\n".join(lines).encode("utf-8-sig")

    def handle(self, path, qs):
        if "/tdcc/" in path:
            return 200, self.tdcc_csv()
        if "finmind" in path:
            ds = qs["dataset"][0]
            sid = qs["data_id"][0]
            st, en = D.norm_date(qs["start_date"][0]), D.norm_date(qs["end_date"][0])
            data = []
            for dd in self.days:
                if not (st <= dd <= en) or (sid, dd) not in self.px:
                    continue
                prev, p, v = self.px[(sid, dd)]
                iso = f"{dd[:4]}-{dd[4:6]}-{dd[6:]}"
                if ds == "TaiwanStockPrice":
                    data.append({"date": iso, "stock_id": sid, "Trading_Volume": v, "Trading_money": v * p, "open": prev,
                                 "max": p + 5, "min": p - 5, "close": p, "spread": round(p - prev, 2), "Trading_turnover": 1})
                elif ds == "TaiwanStockInstitutionalInvestorsBuySell":
                    data += [{"date": iso, "stock_id": sid, "buy": 400_000, "sell": 100_000, "name": "Foreign_Investor"},
                             {"date": iso, "stock_id": sid, "buy": 0, "sell": 100_000, "name": "Investment_Trust"},
                             {"date": iso, "stock_id": sid, "buy": 10_000, "sell": 0, "name": "Dealer_self"}]
                else:
                    data.append({"date": iso, "stock_id": sid, "MarginPurchaseYesterdayBalance": 9612,
                                 "MarginPurchaseTodayBalance": 9653, "ShortSaleYesterdayBalance": 202, "ShortSaleTodayBalance": 195})
            return 200, json.dumps({"msg": "success", "status": 200, "data": data}).encode()
        d = (qs.get("date") or qs.get("dayDate") or qs.get("d") or [""])[0]
        d = D.norm_date(d) if d else ""
        nodata = {"stat": "很抱歉，沒有符合條件的資料!"}
        if "/tpex/" in path and self.block_tpex:
            return 403, b"<html>FOR SECURITY REASONS</html>"
        if d in self.holiday or (d and d not in self.days):
            return 200, json.dumps(nodata if "/twse/" in path else {"tables": [], "date": d}).encode()
        i = self.days.index(d) if d else 0
        if path.endswith("/MI_INDEX"):
            rows = []
            for code, (name, mkt, _) in self.stocks.items():
                if mkt != "TWSE":
                    continue
                prev, p, v = self.px[(code, d)]
                sign = '<p style= color:red>+</p>' if p >= prev else '<p style= color:green>-</p>'
                rows.append([code, name, c(v), "1,000", c(v * p), c(prev, 2), c(p + 10, 2), c(p - 10, 2), c(p, 2), sign,
                             c(abs(p - prev), 2), c(p, 2), "1", c(p, 2), "1", "20.00"])
            tables = [{"title": f"{d} 價格指數(臺灣證券交易所)", "fields": IDX_FIELDS,
                       "data": [["寶島股價指數", "50,000.00", "<p style= color:red>+</p>", "100.00", "0.20", ""],
                                ["發行量加權股價指數", c(self.taiex.get(d, 44257.15), 2), "<p style= color:red>+</p>", "1,545.23", "3.62", ""]]}]
            tables += [{"title": "大盤統計資訊", "fields": ["成交統計", "成交金額(元)", "成交股數(股)", "成交筆數"], "data": []}]
            tables += [{"title": f"{d} 每日收盤行情(全部(不含權證、牛熊證、可展延牛熊證))", "fields": QUOTE_FIELDS, "data": rows}]
            return 200, json.dumps({"tables": tables, "stat": "OK", "date": d}).encode()
        if path.endswith("/T86"):
            rows = []
            for code, (name, mkt, _) in self.stocks.items():
                if mkt != "TWSE":
                    continue
                f, t = self.flows.get((code, d), (1_000_000 if i % 3 else -500_000, 200_000))
                rows.append([code, name, "0", "0", c(f), "0", "0", "0", "0", "0", c(t), c(50_000), "0", "0", "0", "0", "0", "0", c(f + t + 50_000)])
            return 200, json.dumps({"stat": "OK", "date": d, "fields": T86_FIELDS, "data": rows}).encode()
        if path.endswith("/MI_MARGN"):
            if d in self.no_margin:
                return 200, json.dumps(nodata).encode()
            rows = []
            for code, (name, mkt, _) in self.stocks.items():
                if mkt == "TWSE":
                    rows.append([code, name, "3,201", "2,682", "43", c(34596 + i), c(34596 + i - 100), "6,483,092", "21", "49", "0", "47", "75", "6,483,092", "35", ""])
            return 200, json.dumps({"stat": "OK", "date": d, "tables": [
                {"title": "信用交易統計", "fields": ["項目", "買進", "賣出", "現金(券)償還", "前日餘額", "今日餘額"], "data": []},
                {"title": "融資融券彙總 (全部)", "fields": MARGN_FIELDS, "data": rows}]}).encode()
        if path.endswith("/BFI82U"):
            return 200, json.dumps({"stat": "OK", "date": d, "fields": ["單位名稱", "買進金額", "賣出金額", "買賣差額"], "data": [
                ["自營商(自行買賣)", "1", "1", "-4,309,304,258"], ["自營商(避險)", "1", "1", "-45,166,631,246"],
                ["投信", "1", "1", "26,691,208,730"], ["外資及陸資(不含外資自營商)", "1", "1", "-91,188,249,259"],
                ["外資自營商", "0", "0", "0"], ["合計", "1", "1", "-113,972,976,033"]]}).encode()
        # ---- TPEx（新版 tables 格式）----
        code, (name, _, _) = "6488", self.stocks["6488"]
        prev, p, v = self.px[(code, d)]
        if path.endswith("stk_quote_result.php"):  # 模擬實機：舊網址忽略日期參數，永遠回傳最新一天
            d = self.days[-1]
            prev, p, v = self.px[(code, d)]
        if (path.endswith("/otc") or path.endswith("stk_wn1430_result.php")) and not self.otc_ok:
            return 404, b"not found"
        if path.endswith("/otc") or path.endswith("stk_quote_result.php"):
            return 200, json.dumps({"stat": "ok", "date": d, "tables": [{"title": "上櫃股票行情", "date": d,
                "fields": ["代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低", "均價", "成交股數", "成交金額(元)", "成交筆數"],
                "data": [[code, name, c(p, 2), f"{p - prev:+.2f}", c(prev, 2), c(p + 5, 2), c(p - 5, 2), c(p, 2), c(v), c(v * p), "100"]]}]}).encode()
        if path.endswith("/dailyTrade"):
            row = [code, name] + ["0"] * 22
            row[4], row[13], row[22], row[23] = c(300_000), c(-100_000), c(10_000), c(210_000)
            return 200, json.dumps({"stat": "ok", "date": d, "tables": [{"title": "三大法人", "date": d,
                "fields": ["代號", "名稱"] + ["買進股數", "賣出股數", "買賣超股數"] * 7 + ["三大法人買賣超股數合計"], "data": [row]}]}).encode()
        if path.endswith("/balance"):
            if d in self.no_margin:
                return 200, json.dumps({"stat": "ok", "date": d, "tables": [{"date": d, "fields": [], "data": []}]}).encode()
            return 200, json.dumps({"stat": "ok", "date": d, "tables": [{"date": d,
                "fields": ["代號", "名稱", "前資餘額(張)", "資買", "資賣", "現償", "資餘額", "資屬證金", "資使用率(%)", "資限額",
                           "前券餘額(張)", "券賣", "券買", "券償", "券餘額", "券屬證金", "券使用率(%)", "券限額", "資券相抵(張)", "備註"],
                "data": [[code, name, "9,612", "1", "1", "0", "9,653", "0", "1", "1", "202", "1", "1", "0", "195", "0", "0", "0", "0", ""]]}]}).encode()
        return 404, b"{}"


def start_fake(fx: FakeExchange):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            u = urlparse(self.path)
            code, body = fx.handle(u.path, parse_qs(u.query))
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    return srv, {"twse": {"base": base + "/twse"}, "tpex": {"base": base + "/tpex"}, "finmind": {"base": base + "/finmind"},
                 "tdcc": {"base": base + "/tdcc"}}


def setup_env(opts, codes=("2330", "2454", "6488"), home=None):
    """建立獨立的資料夾、設定與資料庫，資料源指向假交易所（依賴注入，不改模組全域變數）。"""
    os.environ["TWRADAR_HOME"] = home or tempfile.mkdtemp()
    from twradar.cli import open_all
    cfg = load_config()
    cfg.home = os.environ["TWRADAR_HOME"]  # 測試用：記下資料夾
    cfg.request_interval = 0
    db, st = open_all(cfg)

    def fn(x):
        x["watchlist"] = [w for w in x["watchlist"] if w["code"] in codes]
        x["sources"] = {"primary": ["twse", "tpex"], "fallback": ["finmind"],
                        "weekly": ["tdcc"] if "tdcc" in opts else [], "options": opts}
    st.update(fn)
    os.environ["TWRADAR_HOME"] = TMP
    return cfg, db, st


def weekdays(n, end="20261111"):
    return sorted(D.weekdays_back(end, n))


class ParserTests(unittest.TestCase):
    def test_num_and_sign(self):
        from twradar.net import num
        self.assertEqual(num("1,234.50"), 1234.5)
        self.assertIsNone(num("--"))
        self.assertEqual(sign('<p style= color:green>-</p>'), -1)
        self.assertEqual(sign('<p>X</p>'), 0)
        self.assertEqual(D.norm_date("115/11/06"), "20261106")
        self.assertEqual(D.roc("20261106"), "115/11/06")


def _v013_settings():
    """v0.1.3 的規則（沒有「法人對作」），用於對照。"""
    from twradar.rules import p3_playbooks
    pb = p3_playbooks()
    pb["entry"][1]["when"]["any"].remove("instConflict")
    return {"playbooks": pb, "conditions": []}


def _p3_settings():
    from twradar.rules import p3_playbooks
    return {"playbooks": p3_playbooks(), "conditions": []}


V013 = _v013_settings()
P3 = _p3_settings()
P3_RULES = {**DEFAULT_RULES, "conflictMinAmt": 1000, "profitTargetPct": 20, "limitNearPct": 9, "whaleAmount": 0}


class EngineTests(unittest.TestCase):
    """v0.2 P3 規則（v0.1.3 判定＋法人對作）的行為；v0.3 規則見 V3RulesTests。"""
    """用 2026/11/11 實際數字，結果需與晨報一致。"""

    def light(self, rec, stock=None):
        return evaluate(rec, stock or {}, P3_RULES, P3)["light"]

    def test_tsmc_wait_volume(self):
        r = {"close": 2395, "chgPct": 4.81, "vol": 30370, "vol5": 58445.6, "ma20": 2362.75, "prevHigh": 2540,
             "foreign": 6038, "trust": 2385, "foreignStreak": 1, "trustStreak": 5}
        e = evaluate(r, {}, P3_RULES, P3)
        self.assertEqual(e["light"], "wait")
        self.assertIn("量能", e["needs"][0])

    def test_mediatek_near_ma_not_red(self):
        r = {"close": 3990, "chgPct": 4.18, "vol": 10733.6, "vol5": 16606.8, "ma20": 3991.5, "foreign": -426,
             "trust": 112, "foreignStreak": -6, "trustStreak": 6}
        e = evaluate(r, {"keyLevel": 4000}, P3_RULES, V013)
        self.assertEqual(e["light"], "wait")
        self.assertIn("尚未站上", e["keyLevelNote"])
        # v0.2 新增「法人對作」：外資賣 426、投信買 112 張（約 4.5 億）→ 不宜加碼
        e = evaluate(r, {"keyLevel": 4000}, P3_RULES, P3)
        self.assertEqual(e["light"], "stop")
        self.assertIn("法人對作", e["warnings"][0])

    def test_divergence_red(self):
        r = {"close": 4500, "chgPct": 3.09, "vol": 3933, "vol5": 5544, "ma20": 4772.5, "foreign": -1078, "trust": 55, "marginChg": 245}
        e = evaluate(r, {}, P3_RULES, P3)
        self.assertEqual(e["light"], "stop")
        self.assertTrue(any("背離" in w for w in e["warnings"]))

    def test_green(self):
        r = {"close": 110, "chgPct": 2, "vol": 200, "vol5": 100, "ma20": 100, "foreign": 50, "trust": 10,
             "foreignStreak": 3, "trustStreak": 1, "marginChg": -10}
        self.assertEqual(self.light(r), "go")

    def test_no_data(self):
        self.assertEqual(self.light({}), "na")


class EndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.days = weekdays(70)
        cls.holiday = cls.days[-5]
        cls.fx = FakeExchange([d for d in cls.days], holiday={cls.holiday}, no_margin={cls.days[-1]})
        cls.srv, opts = start_fake(cls.fx)
        from twradar.server import App, make_handler
        cls.cfg, cls.db, cls.st = setup_env(opts, home=TMP)  # 只留下假交易所有的三檔
        cls.cfg.port = 0
        cls.app = App(cls.cfg, cls.db, cls.st, start_background=False)
        cls.app.crawler.f = Fetcher(0, "test")  # 測試替換 transport 後資料源要跟著換
        cls.api_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cls.app))
        threading.Thread(target=cls.api_srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.api_srv.server_address[1]}"
        for d in cls.days[:-1]:
            cls.app.crawler.crawl_day(d, final=True, analyze=False)
        cls.last = cls.days[-1]
        cls.run_last = cls.app.crawler.crawl_day(cls.last, final=False)

    def get(self, path, token=True, headers=None, method="GET", body=None):
        url = self.base + path + (("&" if "?" in path else "?") + "token=" + self.cfg.read_token if token else "")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def admin(self):
        return {"Authorization": "Bearer " + self.cfg.admin_token}

    def test_holiday_detected(self):
        self.assertEqual(self.db.get_run(self.holiday)["status"], "holiday")

    def test_complete_day(self):
        d = self.days[-2]
        run = self.db.get_run(d)
        self.assertEqual(run["status"], "complete", run)

    def test_a_waiting_when_margin_missing(self):
        self.assertEqual(self.run_last["status"], "waiting")
        st, body = self.get(f"/api/v1/days/{self.last}")
        env = json.loads(body)
        self.assertEqual(env["status"], "waiting")
        self.assertFalse(env["ready"])
        self.assertEqual(env["analysis"]["status"], "provisional")

    def test_indicators_ma20(self):
        d = self.days[-2]
        from twradar.analysis import indicators
        rec = indicators(self.db, "2330", d)
        trading = [x for x in self.days if x != self.holiday and x <= d]
        closes = [self.fx.px[("2330", x)][1] for x in trading[-20:]]
        self.assertAlmostEqual(rec["ma20"], round(sum(closes) / 20, 2), places=2)
        self.assertIn("ma60", rec)
        self.assertEqual(rec["marginChg"], -100)
        self.assertEqual(rec["trust"], 200)

    def test_tpex_parsed(self):
        d = self.days[-2]
        from twradar.analysis import indicators
        rec = indicators(self.db, "6488", d)
        self.assertEqual(rec["foreign"], 300)
        self.assertEqual(rec["trust"], -100)
        self.assertEqual(rec["marginChg"], 41)

    def test_final_then_complete_and_api(self):
        self.fx.no_margin = set()
        run = self.app.crawler.crawl_day(self.last, final=True)
        self.assertEqual(run["status"], "complete")
        st, body = self.get("/api/v1/latest?ready=1")
        env = json.loads(body)
        self.assertTrue(env["ready"])
        self.assertEqual(env["analysis"]["status"], "complete")
        self.assertEqual(len(env["stocks"]), 3)
        self.assertIn("light", env["stocks"][0]["signal"])
        st, csvb = self.get(f"/api/v1/days/{self.last}?format=csv")
        self.assertEqual(st, 200)
        self.assertTrue(csvb.decode("utf-8-sig").startswith("code,name"))
        st, rb = self.get(f"/api/v1/days/{self.last}?format=radar")
        self.assertIn(self.last, json.loads(rb)["days"][0]["date"])
        st, hb = self.get("/api/v1/stocks/2330/history?days=30")
        self.assertEqual(json.loads(hb)["days"], 30)

    def test_auth_required(self):
        st, _ = self.get("/api/v1/latest", token=False)
        self.assertEqual(st, 401)
        st, _ = self.get("/api/v1/health", token=False)
        self.assertEqual(st, 200)

    def test_ui_served(self):
        st, body = self.get("/", token=False)
        self.assertEqual(st, 200)
        self.assertIn("右側加碼雷達", body.decode())

    def test_hold_signal_in_api(self):
        self.st.update(lambda x: x["watchlist"][0].update(holding=True, keyLevel=99999.0))
        try:
            self.app.reanalyze_latest()
            st, body = self.get("/api/v1/latest")
            rows = {s["code"]: s for s in json.loads(body)["stocks"]}
            w0 = self.st.watchlist()[0]["code"]
            self.assertEqual(rows[w0]["signal"]["hold"]["rule"], "停損")  # 跌破關鍵價
            self.assertIn("trace", rows[w0]["signal"])
            self.assertTrue(all("hold" not in s["signal"] for c, s in rows.items() if c != w0))
        finally:
            self.st.update(lambda x: x["watchlist"][0].update(holding=False, keyLevel=None))
            self.app.reanalyze_latest()

    def test_sqlite_export(self):
        st, _ = self.get("/api/v1/export/sqlite")
        self.assertEqual(st, 403)  # 唯讀 token 不能匯出
        st, body = self.get("/api/v1/export/sqlite", token=False, headers=self.admin())
        self.assertEqual(st, 200)
        self.assertTrue(body.startswith(b"SQLite format 3"))


class FallbackTests(unittest.TestCase):
    def test_tpex_blocked_uses_finmind(self):
        days = weekdays(3, "20261106")
        fx = FakeExchange(days, block_tpex=True)
        _, opts = start_fake(fx)
        from twradar.jobs import Crawler
        cfg, db, st = setup_env(opts)
        cr = Crawler(db, cfg, st, transport=Fetcher(0, "test"))
        run = cr.crawl_day(days[-1], final=True)
        self.assertEqual(run["steps"]["tpex_quotes"]["status"], "fallback", run["steps"]["tpex_quotes"])
        self.assertEqual(run["status"], "complete")


class ProviderDITests(unittest.TestCase):
    """資料源可注入：不經 HTTP 的記憶體資料源也能跑完整流程。"""

    def _db(self):
        return setup_env({}, codes=("2330",))

    def test_in_memory_provider(self):
        from twradar.jobs import Crawler
        from twradar.providers import Provider

        class Mem(Provider):
            id, label, markets, datasets = "mem", "記憶體", ("TWSE",), ("quotes", "inst")

            def fetch(self, dataset, d):
                if dataset == "quotes":
                    return {"quotes": [{"date": d, "code": "2330", "name": "台積電", "market": "TWSE", "close": 100.0,
                                        "change": 1.0, "volume": 1000, "src": "mem"}]}
                return {"inst": [{"date": d, "code": "2330", "foreign_net": 5000, "trust_net": 0, "src": "mem"}]}

        cfg, db, st = self._db()
        cr = Crawler(db, cfg, st, transport=None, primary=[Mem(None)], fallback=[])
        run = cr.crawl_day("20261111", final=True)
        self.assertEqual(run["status"], "complete")
        self.assertEqual(set(run["steps"]), {"mem_quotes", "mem_inst"})
        from twradar.analysis import indicators
        rec = indicators(db, "2330", "20261111")
        self.assertEqual((rec["close"], rec["foreign"], rec["source"]), (100.0, 5, "mem"))

    def test_unknown_provider_rejected(self):
        with self.assertRaises(ValueError):
            build(["nope"], Fetcher(0, "t"))


    def test_doctor_against_fake(self):
        from twradar.cli import doctor
        days = weekdays(3, "20261111")
        _, opts = start_fake(FakeExchange(days))
        cfg, _, st = setup_env(opts)
        import contextlib
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = doctor(cfg, days[-1], transport=Fetcher(0, "test"), settings=st)
        self.assertEqual(code, 0, out.getvalue())


class SettingsTests(unittest.TestCase):
    def store(self):
        from twradar.settings import SettingsStore
        return SettingsStore(Path(tempfile.mkdtemp()) / "settings.json", 50)

    def test_validate_reports_paths(self):
        from twradar.settings import SettingsError
        st = self.store()
        bad = st.get()
        bad["watchlist"][1]["code"] = bad["watchlist"][0]["code"]
        bad["watchlist"][2]["code"] = "23"
        bad["sources"]["primary"] = ["finmind"]
        bad["display"]["colors"]["up"] = "red"
        bad["schedule"] = ["25:00"]
        before = st.path.read_text(encoding="utf-8")
        with self.assertRaises(SettingsError) as cm:
            st.save(bad)
        paths = {e["path"] for e in cm.exception.errors}
        for want in ("watchlist[1].code", "watchlist[2].code", "sources.primary[0]", "display.colors.up", "schedule[0]"):
            self.assertIn(want, paths)
        self.assertEqual(st.path.read_text(encoding="utf-8"), before)  # 不合法不寫入
        # 內建參數被刪掉時自動補回預設值，不會讓判定少一個門檻
        ok = st.get()
        ok["params"] = [p for p in ok["params"] if p["id"] != "maTol"]
        self.assertIn("maTol", {p["id"] for p in st.save(ok)["params"]})

    def test_history_and_restore(self):
        st = self.store()
        st.update(lambda s: s.__setitem__("confirmDays", 2))
        st.update(lambda s: s.__setitem__("confirmDays", 3))
        h = st.history()
        self.assertEqual(len(h), 2)
        st.restore(h[0]["id"])  # 最新的歷史版 = confirmDays 2
        self.assertEqual(st.get()["confirmDays"], 2)
        for i in range(25):
            st.update(lambda s, i=i: s.__setitem__("schedule", [f"17:{i:02d}"]))
        self.assertEqual(len(st.history()), 20)

    def test_manual_edit_reload_and_invalid_kept(self):
        st = self.store()
        data = json.loads(st.path.read_text(encoding="utf-8"))
        data["confirmDays"] = 4
        st.path.write_text(json.dumps(data), encoding="utf-8")
        os.utime(st.path, (1, 1))
        self.assertEqual(st.get()["confirmDays"], 4)
        st.path.write_text("{ not json", encoding="utf-8")
        os.utime(st.path, (2, 2))
        self.assertEqual(st.get()["confirmDays"], 4)  # 沿用上一個合法版本
        self.assertIsNotNone(st.last_error)

    def test_normalize_adds_new_builtin_params(self):
        from twradar.settings import BUILTIN_PARAMS, SettingsStore
        st = self.store()
        data = json.loads(st.path.read_text(encoding="utf-8"))
        data["params"] = data["params"][:2]
        data["params"][0]["value"] = 0.8
        st.path.write_text(json.dumps(data), encoding="utf-8")
        st2 = SettingsStore(st.path, 50)
        ids = [p["id"] for p in st2.get()["params"]]
        self.assertEqual(set(ids), {b["id"] for b in BUILTIN_PARAMS})
        self.assertEqual(st2.params()["maTol"], 0.8)

    def test_mask_roundtrip(self):
        from twradar.settings import mask
        st = self.store()
        st.update(lambda s: s["sources"]["options"].__setitem__("finmind", {"token": "secret-abcd1234"}))
        shown = mask(st.get())
        self.assertEqual(shown["sources"]["options"]["finmind"]["token"], "••••1234")
        st.save(shown)  # 網頁送回遮蔽值 = 不變
        self.assertEqual(st.get()["sources"]["options"]["finmind"]["token"], "secret-abcd1234")

    def test_migrate_from_v01(self):
        home = tempfile.mkdtemp()
        os.environ["TWRADAR_HOME"] = home
        try:
            from twradar.db import DB
            db = DB(Path(home) / "twradar.sqlite3")
            with db.tx() as c:
                c.execute("INSERT INTO stocks(code,name,market,grp,note,key_level,sort_order) VALUES('2454','聯發科','TWSE','半導體','n',4000,2)")
                c.execute("INSERT INTO stocks(code,name,market,grp,note,key_level,sort_order) VALUES('6488','環球晶','TPEx','','',NULL,1)")
            db.set_setting("seeded", True)
            db.set_setting("rules", {"maTol": 1.0, "blowoff": 2})
            (Path(home) / "config.json").write_text(json.dumps({
                "port": 9000, "token": "OLDTOKEN", "schedule": ["18:00", "07:00"], "finmind_token": "fm-9999",
                "use_finmind_fallback": True}), encoding="utf-8")
            from twradar.cli import open_all
            cfg = load_config()
            self.assertEqual(cfg.read_token, "OLDTOKEN")  # 晨報網址不用改
            db2, st = open_all(cfg)
            s = st.get()
            self.assertEqual([w["code"] for w in s["watchlist"]], ["6488", "2454"])
            self.assertEqual(s["watchlist"][1]["keyLevel"], 4000)
            self.assertEqual(s["watchlist"][1]["labels"], ["半導體"])  # 分組轉成標籤
            self.assertIn("半導體", [lb["name"] for lb in s["labels"]])
            self.assertEqual((st.params()["maTol"], st.params()["blowoff"]), (1.0, 2))
            self.assertEqual(s["schedule"], ["18:00", "07:00"])
            self.assertEqual(s["sources"]["options"]["finmind"]["token"], "fm-9999")
            saved = json.loads((Path(home) / "config.json").read_text(encoding="utf-8"))
            for k in ("token", "schedule", "finmind_token", "use_finmind_fallback"):
                self.assertNotIn(k, saved)
            self.assertEqual(saved["port"], 9000)
            self.assertTrue(saved["admin_token"] and saved["admin_password_hash"] and saved["admin_initial_password"])
            # 第二次啟動不會重複遷移
            cfg2 = load_config()
            self.assertEqual(cfg2.read_token, "OLDTOKEN")
            self.assertEqual(open_all(cfg2)[1].get()["schedule"], ["18:00", "07:00"])
        finally:
            os.environ["TWRADAR_HOME"] = TMP

    def test_crawler_follows_source_changes(self):
        from twradar.jobs import Crawler
        cfg, db, st = setup_env({})
        cr = Crawler(db, cfg, st, transport=Fetcher(0, "t"))
        self.assertIn("tpex_quotes", cr.step_ids)
        st.update(lambda s: s["sources"].__setitem__("primary", ["twse"]))
        cr.refresh()
        self.assertNotIn("tpex_quotes", cr.step_ids)


class AuthApiTests(unittest.TestCase):
    def setUp(self):
        from twradar.server import App, make_handler
        self.cfg, self.db, self.st = setup_env({}, codes=("2330",))
        self.app = App(self.cfg, self.db, self.st, start_background=False)
        self.app.worker.submit = lambda *a, **k: True  # 不在背景補歷史
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def call(self, path, method="GET", body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read() or b"{}"), r.headers
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}"), e.headers

    def login(self, pw):
        st, js, h = self.call("/api/v1/auth/login", "POST", {"password": pw})
        cookie = (h.get("Set-Cookie") or "").split(";")[0]
        return st, {"Cookie": cookie} if cookie else {}

    def test_status_has_issues(self):
        self.db.log("warn", "集保股權分散表抓取失敗：測試")
        st, js, _ = self.call("/api/v1/status", headers={"Authorization": "Bearer " + self.cfg.read_token})
        self.assertEqual(st, 200)
        self.assertIn("集保", js["recentIssues"][0]["message"])
        self.assertIn("集保", js["holdersLog"][0]["message"])
        self.assertIsNone(js["backtest"])
        self.assertIn(js["tracking"]["status"], ("未啟用", "樣本不足", "累積中", "正常", "偏離"))

    def test_add_by_code_or_name_and_labels(self):
        """只填代號或名稱就能新增；標籤、策略標籤（同範圍互斥、規則覆寫）。"""
        A = {"Authorization": "Bearer " + self.cfg.admin_token}
        R = {"Authorization": "Bearer " + self.cfg.read_token}
        with self.db.tx() as c:
            c.execute("INSERT INTO runs(date,status,attempts) VALUES('20261110','complete',1)")
            c.executemany("INSERT INTO quotes(date,code,name,market,close) VALUES('20261110',?,?,?,100)",
                          [("3017", "奇鋐", "TWSE"), ("3163", "波若威", "TPEx"), ("2303", "聯電", "TWSE"), ("2308", "台達電", "TWSE")])
        st, js, _ = self.call("/api/v1/stocks/search?q=" + urllib.parse.quote("奇"), headers=R)
        self.assertEqual([(x["code"], x["market"]) for x in js], [("3017", "TWSE")])
        self.assertEqual([x["code"] for x in self.call("/api/v1/stocks/search?q=230", headers=R)[1]], ["2303", "2308"])
        st, js, _ = self.call("/api/v1/watchlist", "POST", {"code": "3163"}, A)          # 只填代號
        self.assertEqual((st, js["stock"]["name"], js["stock"]["market"]), (200, "波若威", "TPEx"))
        st, js, _ = self.call("/api/v1/watchlist", "POST", {"name": "奇鋐", "labels": ["散熱", "策略::飆股"]}, A)  # 只填名稱
        self.assertEqual((st, js["stock"]["code"]), (200, "3017"))
        st, js, _ = self.call("/api/v1/watchlist", "POST", {"code": "23"}, A)             # 不明確
        self.assertEqual(st, 400)
        self.assertIn("2303", js["error"])
        self.assertEqual(self.call("/api/v1/watchlist", "POST", {"code": "9999"}, A)[0], 400)
        # 標籤自動登記；同一個範圍後貼的取代先貼的
        self.call("/api/v1/watchlist", "POST", {"code": "3017", "labels": ["散熱", "策略::飆股", "策略::穩健"]}, A)
        w = next(x for x in self.st.watchlist() if x["code"] == "3017")
        self.assertEqual(w["labels"], ["散熱", "策略::穩健"])
        labs = {x["name"]: x for x in self.call("/api/v1/labels", headers=R)[1]}
        self.assertEqual((labs["散熱"]["count"], labs["策略::穩健"]["strategy"], labs["策略::飆股"]["count"]), (1, True, 0))
        # 策略標籤帶規則；一般標籤不行；指標參數不行
        new = [{"name": "散熱", "color": "#108548"}, {"name": "策略::穩健", "color": "#1f75cb", "params": {"stopLossPct": 6}, "allowAdd": False}]
        st, js, _ = self.call("/api/v1/labels", "PUT", {"labels": new}, A)
        self.assertEqual(st, 200, js)
        self.assertEqual(self.call("/api/v1/labels", "PUT", {"labels": new}, R)[0], 403)
        bad = [{"name": "散熱", "color": "#108548", "params": {"stopLossPct": 6}}, new[1]]
        self.assertEqual(self.call("/api/v1/labels", "PUT", {"labels": bad}, A)[0], 400)
        bad = [new[0], {**new[1], "params": {"pullbackDays": 5}}]
        self.assertEqual(self.call("/api/v1/labels", "PUT", {"labels": bad}, A)[0], 400)
        st, js, _ = self.call("/api/v1/watchlist/3017/rules", headers=R)
        prm = {x["id"]: x for x in js["params"]}
        self.assertEqual((js["strategy"], js["allowAdd"], js["affected"]), ("策略::穩健", False, 1))
        self.assertEqual((prm["stopLossPct"]["value"], prm["stopLossPct"]["source"], prm["stopLossPct"]["default"]), (6, "label", 10))
        self.assertEqual(prm["profitTargetPct"]["source"], "default")
        self.assertIsNone(self.call("/api/v1/watchlist/3163/rules", headers=R)[1]["strategy"])
        # 還沒加入的股票（資料庫有行情）也能看規則與試算；labels 參數＝編輯中還沒儲存的標籤
        st, js, _ = self.call("/api/v1/watchlist/2308/rules?labels=" + urllib.parse.quote("策略::穩健"), headers=R)
        self.assertEqual((st, js["strategy"]), (200, "策略::穩健"))
        self.assertIsNone(self.call("/api/v1/watchlist/2308/rules", headers=R)[1]["strategy"])
        self.assertEqual(self.call("/api/v1/watchlist/3017/rules?labels=", headers=R)[1]["strategy"], None)
        self.assertEqual(self.call("/api/v1/watchlist/9999/rules", headers=R)[0], 404)
        # 改名跟著改；刪掉的標籤從個股拿掉
        new2 = [{"name": "策略::保守", "color": "#1f75cb", "params": {"stopLossPct": 6}}]
        st, js, _ = self.call("/api/v1/labels", "PUT", {"labels": new2, "renames": {"策略::穩健": "策略::保守"}}, A)
        self.assertEqual(st, 200, js)
        self.assertEqual(next(x for x in self.st.watchlist() if x["code"] == "3017")["labels"], ["策略::保守"])
        st, js, _ = self.call("/api/v1/watchlist/3017/trial", headers=R)
        self.assertEqual((st, js["strategy"]), (200, "策略::保守"))
        self.assertTrue(js["trace"])

    def test_strategy_label_changes_signal(self):
        """策略標籤的參數覆寫與「不加碼」真的影響判定。"""
        from twradar import labels as L
        S = self.st.get()
        S["labels"] = [L.new_label("策略::緊", params={"stopLossPct": 3}, allowAdd=False)]
        P = {**DEFAULT_RULES, **{p["id"]: p["value"] for p in S["params"]}}
        plain, tagged = {"code": "X", "labels": []}, {"code": "X", "labels": ["策略::緊"]}
        self.assertEqual(L.resolve(S, plain, P), (P, S, None))
        P2, S2, name = L.resolve(S, tagged, P)
        self.assertEqual((name, P2["stopLossPct"], P["stopLossPct"]), ("策略::緊", 3, 10))
        self.assertNotIn("加碼", [r.get("label") for r in S2["playbooks"]["entry"]])
        self.assertIn("加碼", [r.get("label") for r in S["playbooks"]["entry"]])
        rec = {"close": 95.0, "ma20": 90.0, "ma20Prev": 89.0, "ma5": 94.0, "volume": 1000, "vol5": 1000}
        hold = {"holding": True, "cost": 100.0}
        self.assertNotEqual(evaluate(rec, {**plain, **hold}, P, S)["hold"]["rule"], "停損")
        self.assertEqual(evaluate(rec, {**tagged, **hold}, P2, S2)["hold"]["light"], "exit")

    def test_roles(self):
        R = {"Authorization": "Bearer " + self.cfg.read_token}
        A = {"Authorization": "Bearer " + self.cfg.admin_token}
        self.assertEqual(self.call("/api/v1/watchlist", headers=R)[0], 200)
        self.assertEqual(self.call("/api/v1/watchlist", "POST", {"code": "2454", "name": "聯發科"}, R)[0], 403)
        self.assertEqual(self.call("/api/v1/settings", headers=R)[0], 403)
        st, js, _ = self.call("/api/v1/watchlist", "POST", {"code": "2454", "name": "聯發科", "holding": True}, A)
        self.assertEqual(st, 200, js)
        self.assertTrue(self.st.watchlist()[-1]["holding"])
        # 舊版網頁更新時不送 holding，不能被清掉
        self.call("/api/v1/watchlist", "POST", {"code": "2454", "name": "聯發科", "note": "x"}, A)
        self.assertTrue(self.st.watchlist()[-1]["holding"])
        self.assertEqual(self.call("/api/v1/latest?token=" + self.cfg.admin_token)[0], 400)  # 管理 token 不可放網址
        self.assertEqual(self.call("/api/v1/latest")[0], 401)

    def test_login_cookie_password_change(self):
        self.assertEqual(self.login("wrong-password")[0], 401)
        st, ck = self.login(self.cfg.admin_initial_password)
        self.assertEqual(st, 200)
        me = self.call("/api/v1/auth/me", headers=ck)[1]
        self.assertEqual((me["role"], me["initialPassword"]), ("admin", True))
        # 網頁同時帶唯讀 token 與登入 cookie：以管理者為準
        both = {**ck, "Authorization": "Bearer " + self.cfg.read_token}
        self.assertEqual(self.call("/api/v1/auth/me", headers=both)[1]["role"], "admin")
        st, toks, _ = self.call("/api/v1/auth/tokens", headers=ck)
        self.assertEqual(toks["readToken"], self.cfg.read_token)  # 管理者查得到 token
        self.assertEqual(self.call("/api/v1/settings", headers=ck)[0], 200)
        self.assertEqual(self.call("/api/v1/auth/password", "POST", {"current": "nope", "new": "12345678"}, ck)[0], 403)
        self.assertEqual(self.call("/api/v1/auth/password", "POST", {"current": self.cfg.admin_initial_password, "new": "short"}, ck)[0], 400)
        st, _, h = self.call("/api/v1/auth/password", "POST", {"current": self.cfg.admin_initial_password, "new": "my-own-pass"}, ck)
        self.assertEqual(st, 200)
        self.assertEqual(self.call("/api/v1/settings", headers=ck)[0], 401)  # 舊 cookie 失效
        new_ck = {"Cookie": h.get("Set-Cookie").split(";")[0]}
        self.assertEqual(self.call("/api/v1/settings", headers=new_ck)[0], 200)
        self.assertEqual(self.cfg.admin_initial_password, "")
        self.assertEqual(self.login("my-own-pass")[0], 200)
        st, _, h = self.call("/api/v1/auth/logout", "POST", {}, new_ck)
        self.assertIn("Max-Age=0", h.get("Set-Cookie"))

    def test_lockout(self):
        for _ in range(5):
            self.login("bad-password")
        self.assertEqual(self.login(self.cfg.admin_initial_password)[0], 429)

    def test_rotate_token(self):
        A = {"Authorization": "Bearer " + self.cfg.admin_token}
        old = self.cfg.read_token
        st, js, _ = self.call("/api/v1/auth/rotate", "POST", {"kind": "read"}, A)
        self.assertEqual(st, 200)
        self.assertEqual(self.call("/api/v1/latest?token=" + old)[0], 401)
        self.assertEqual(self.call("/api/v1/latest?token=" + js["token"])[0], 200)
        saved = json.loads((self.cfg.settings_path.parent / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["read_token"], js["token"])

    def test_settings_api(self):
        A = {"Authorization": "Bearer " + self.cfg.admin_token}
        st, js, _ = self.call("/api/v1/settings", headers=A)
        s = js["settings"]
        s["watchlist"][0]["code"] = "x"
        st, js, _ = self.call("/api/v1/settings", "PUT", {"settings": s}, A)
        self.assertEqual(st, 400)
        self.assertEqual(js["errors"][0]["path"], "watchlist[0].code")
        s["watchlist"][0]["code"] = "2330"
        s["confirmDays"] = 2
        n0 = len(self.st.history())
        self.assertEqual(self.call("/api/v1/settings", "PUT", {"settings": s}, A)[0], 200)
        self.assertEqual(len(self.call("/api/v1/settings/history", headers=A)[1]), n0 + 1)
        self.assertEqual(self.call("/api/v1/settings/reset", "POST", {"section": "confirmDays"}, A)[0], 200)
        self.assertEqual(self.st.get()["confirmDays"], 1)
        st, js, _ = self.call("/api/v1/rules", "PUT", {"maTol": 1.2}, A)
        self.assertEqual(js["rules"]["maTol"], 1.2)


class RulesEngineTests(unittest.TestCase):
    """P3 規則引擎。"""

    def test_parity_with_v013(self):
        """預設規則（去掉新增的法人對作）與 v0.1.3 在隨機資料上結果完全相同。"""
        import random
        import legacy_v013 as L
        rnd = random.Random(11)

        def maybe(v, p=0.15):
            return None if rnd.random() < p else v
        keys = ["light", "lightLabel", "checks", "instWhy", "chipsPassed", "needs", "warnings", "missing",
                "volRatio", "maDistPct", "belowMa20", "keyLevelNote"]
        for _ in range(3000):
            close = rnd.uniform(20, 3000)
            rec = {"close": maybe(close), "chgPct": maybe(rnd.uniform(-10, 10)), "vol": maybe(rnd.uniform(0, 5000)),
                   "vol5": maybe(rnd.choice([0, rnd.uniform(1, 5000)])), "ma20": maybe(close * rnd.uniform(0.9, 1.1)),
                   "prevHigh": maybe(close * rnd.uniform(0.9, 1.1)), "foreign": maybe(rnd.randint(-3000, 3000)),
                   "trust": maybe(rnd.randint(-500, 500)), "foreignStreak": maybe(rnd.randint(-6, 6)),
                   "trustStreak": maybe(rnd.randint(-6, 6)), "foreign5d": maybe(rnd.randint(-8000, 8000)),
                   "trust5d": maybe(rnd.randint(-2000, 2000)), "marginChg": maybe(rnd.randint(-500, 500)),
                   "mainForce": maybe(rnd.randint(-5, 5), 0.8), "brokerDiff": maybe(rnd.randint(-5, 5), 0.8)}
            rec = {k: v for k, v in rec.items() if v is not None}
            stock = {"keyLevel": maybe(close * rnd.uniform(0.9, 1.1), 0.6)}
            a, b = L.evaluate(rec, stock, DEFAULT_RULES), evaluate(rec, stock, DEFAULT_RULES, V013)
            for k in keys:
                self.assertEqual(a[k], b[k], (k, rec))

    def test_three_valued_logic(self):
        from twradar.conditions import Ctx
        from twradar.rules import Engine
        eng = Engine([{"id": "p", "label": "p", "left": 1, "op": ">", "right": 0},
                      {"id": "f", "label": "f", "left": 0, "op": ">", "right": 1},
                      {"id": "n", "label": "n", "left": {"field": "close"}, "op": ">", "right": 0}])
        ctx = Ctx({}, {}, DEFAULT_RULES)
        ev = lambda node: eng.ev(node, ctx)
        self.assertEqual(ev({"all": ["p", "n"]}), "na")
        self.assertEqual(ev({"all": ["f", "n"]}), "fail")
        self.assertEqual(ev({"any": ["f", "n"]}), "na")
        self.assertEqual(ev({"any": ["p", "n"]}), "pass")
        self.assertEqual(ev({"atLeast": {"n": 2, "of": ["p", "n", "f"]}}), "na")
        self.assertEqual(ev({"atLeast": {"n": 2, "of": ["p", "f", "f"]}}), "fail")
        self.assertEqual(ev({"none": ["f", "f"]}), "pass")
        self.assertEqual(ev({"not": "n"}), "na")

    HOLD = {"close": 120.0, "open": 119.0, "chgPct": 1.0, "vol": 100, "vol5": 100, "ma20": 110.0, "ma20Prev": 109.0,
            "foreign": 10, "trust": 0, "instNet": 10, "instStreak": 1, "marginChg": 0, "marginStreak": 0,
            "marginPos60": 50, "marginRange60": 5000, "highPct": 1, "upperShadowPct": 10, "high": 121, "low": 118,
            "candle": 1, "prevFromHigh20": -1}

    def hold(self, rec=None, **stock):
        st = {"holding": True, **stock}
        return evaluate({**self.HOLD, **(rec or {})}, st, DEFAULT_RULES)["hold"]

    def test_hold_layers_v3(self):
        self.assertEqual(self.hold(cost=100)["light"], "keep")
        # 停損：虧損 ≥ 10%（最後保險）
        self.assertEqual(self.hold(cost=135)["rule"], "停損")
        # 有效跌破下彎月線 1.5%：不用等法人
        self.assertEqual(self.hold({"close": 108, "ma20Prev": 111}, cost=100)["rule"], "停損")
        # 跌破月線 0.5% ＋ 當日法人賣超（不必連賣 2 日）
        self.assertEqual(self.hold({"close": 109.3, "instNet": -50}, cost=100)["rule"], "停損")
        self.assertEqual(self.hold({"close": 109.3, "instNet": 50}, cost=100)["light"], "keep")
        # 跌破關鍵價
        self.assertEqual(self.hold(keyLevel=125)["light"], "exit")
        # 保本線：最高曾獲利 ≥ 10%，回吐到 ≤ 2%
        h = self.hold({"close": 101.5, "ma20": 100, "ma20Prev": 99, "peakClose": 115}, cost=100, buyDate="2026-10-01")
        self.assertEqual((h["light"], h["rule"]), ("exit", "停損"))
        self.assertTrue(any("保本" in x for x in h["reasons"]))
        # 獲利 ≥ 10% ＋ 籌碼轉弱 2 項 → 獲利保護；3 項 → 獲利出場
        two = {"marginStreak": 3, "marginPos60": 90}
        self.assertEqual(self.hold(two, cost=105)["rule"], "獲利保護")
        self.assertEqual(self.hold({**two, "instStreak": -2}, cost=105)["rule"], "獲利出場")
        self.assertEqual(self.hold(two, cost=115)["light"], "keep")  # 獲利不到 10%
        # 融資偏高防呆：60 日融資變化太小不算
        self.assertEqual(self.hold({**two, "marginRange60": 5}, cost=105)["light"], "keep")
        # 出貨警訊：高檔留長上影且出量（不再要求量縮）
        self.assertEqual(self.hold({"highPct": 7.5, "high": 128, "upperShadowPct": 70, "vol": 160}, cost=100)["rule"], "出貨警訊")
        self.assertEqual(self.hold({"highPct": 7.5, "high": 128, "upperShadowPct": 70, "vol": 80}, cost=100)["light"], "keep")
        # 乖離過大：紅 K 創高不減碼，收黑才減碼
        self.assertEqual(self.hold({"close": 127, "high": 128, "open": 125}, cost=100)["light"], "keep")
        self.assertEqual(self.hold({"close": 127, "high": 128, "open": 128, "candle": -1}, cost=100)["rule"], "出貨警訊")
        # 大型股乖離門檻 10%
        self.assertEqual(self.hold({"close": 122, "open": 123, "candle": -1, "capAmt": 5000}, cost=100)["rule"], "出貨警訊")
        # 高檔爆量長黑＋法人賣
        h = self.hold({"chgPct": -3.5, "vol": 200, "instNet": -30, "candle": -1, "open": 124}, cost=100)
        self.assertEqual(h["rule"], "出貨警訊")
        # 鎖漲停：不出場
        self.assertEqual(self.hold({"highPct": 9.9, "high": 120, "upperShadowPct": 0, "vol": 50}, cost=100)["light"], "keep")
        # 沒持有：沒有持有面
        self.assertNotIn("hold", evaluate(self.HOLD, {"cost": 100}, DEFAULT_RULES))

    def test_conflict_amount_threshold(self):
        r = {"close": 100.0, "chgPct": 1, "vol": 300, "vol5": 100, "ma20": 90, "foreign": 400, "trust": -200,
             "foreignStreak": 3, "marginChg": -1}
        self.assertEqual(evaluate(r, {}, P3_RULES, P3)["light"], "stop")    # 投信賣 200 張 × 100 元 = 2,000 萬
        r.update(close=10.0, ma20=9.0)
        self.assertEqual(evaluate(r, {}, P3_RULES, P3)["light"], "go")      # 200 萬元：雜訊，不算對作

    def test_custom_condition_in_playbook(self):
        from twradar.settings import default_settings
        S = default_settings()
        S["conditions"] = [{"id": "aboveMa60", "label": "站上季線", "left": {"field": "close"}, "op": ">=",
                            "right": {"field": "ma60", "adjPct": "-param:maTol"}}]
        S["playbooks"]["entry"].insert(1, {"light": "noAdd", "label": "季線下", "when": {"not": "aboveMa60"}})
        r = {"close": 95, "ma20": 90, "ma60": 100, "chgPct": 1, "vol": 300, "vol5": 100, "foreign": 1, "foreignStreak": 3}
        e = evaluate(r, {}, DEFAULT_RULES, S)
        self.assertEqual((e["light"], e["rule"]), ("stop", "季線下"))
        r["close"] = 99.6  # 季線 100 × (1 − 0.5%) = 99.5
        self.assertNotEqual(evaluate(r, {}, DEFAULT_RULES, S)["rule"], "季線下")

    def test_rule_validation(self):
        from twradar.settings import SettingsError, SettingsStore
        st = SettingsStore(Path(tempfile.mkdtemp()) / "settings.json", 50)
        s = st.get()
        s["conditions"] = [{"id": "inst", "label": "x", "left": {"field": "nope"}, "op": "=>", "right": {"param": "zz"}}]
        s["playbooks"]["entry"] = [{"light": "watch", "default": True},
                                   {"light": "go", "when": {"atLeast": {"n": 5, "of": ["inst", "ghost"]}}}]
        with self.assertRaises(SettingsError) as cm:
            st.save(s)
        paths = {x["path"] for x in cm.exception.errors}
        for want in ("conditions[0].id", "conditions[0].left.field", "conditions[0].op", "conditions[0].right.param",
                     "playbooks.entry[0]", "playbooks.entry[1].light", "playbooks.entry[1].when.atLeast.n",
                     "playbooks.entry[1].when.atLeast.of[1]", "playbooks.entry"):
            self.assertIn(want, paths)

    def test_old_settings_get_default_rules(self):
        from twradar.settings import SettingsStore
        path = Path(tempfile.mkdtemp()) / "settings.json"
        st = SettingsStore(path, 50)
        data = json.loads(path.read_text(encoding="utf-8"))
        data["playbooks"] = {"entry": [], "hold": []}  # P2 版本的設定
        data["params"] = [p for p in data["params"] if p["id"] != "stopLossPct"]
        path.write_text(json.dumps(data), encoding="utf-8")
        s = SettingsStore(path, 50).get()
        self.assertTrue(s["playbooks"]["entry"] and s["playbooks"]["hold"])
        self.assertIn("stopLossPct", {p["id"] for p in s["params"]})

    def test_confirm_days(self):
        from twradar.analysis import _confirm
        self.assertEqual(_confirm([("wait", "wait")], "go", 2), ("wait", True))
        self.assertEqual(_confirm([("go", "wait"), ("wait", "wait")], "go", 2), ("go", False))
        self.assertEqual(_confirm([("go", "go")], "go", 3), ("go", False))
        self.assertEqual(_confirm([], "stop", 2), ("stop", False))
        self.assertEqual(_confirm([("wait", "wait")], "go", 1), ("go", False))

    def test_new_indicators(self):
        from twradar.analysis import _indicators
        days = sorted(D.weekdays_back("20261111", 25), reverse=True)
        q = [{"date": d, "open": 100, "high": 110, "low": 99, "close": 102 if i == 0 else 100, "change": 2 if i == 0 else 0,
              "volume": 1000} for i, d in enumerate(days)]
        ins = [{"date": d, "foreign_net": -1000 if i < 3 else 5000, "trust_net": 0, "dealer_net": 0} for i, d in enumerate(days)]
        mh = [{"date": d, "margin_prev": 100, "margin_bal": 100 + (30 - i if i < 2 else -1), "short_prev": 0, "short_bal": 0}
              for i, d in enumerate(days)]
        rec = _indicators(q, ins, mh[0], None, days[0], mh)
        self.assertEqual(rec["instStreak"], -3)
        self.assertEqual(rec["marginStreak"], 2)
        self.assertEqual(rec["marginPos60"], 100.0)
        self.assertEqual(rec["highPct"], 10.0)                    # 110 / 100 − 1
        self.assertAlmostEqual(rec["upperShadowPct"], 72.7, 1)    # (110 − 102) / (110 − 99)


class HoldersTests(unittest.TestCase):
    """P4 集保股權分散表。"""

    def test_parse_csv_encodings_and_levels(self):
        from twradar.providers.tdcc import decode, parse_csv
        text = "資料日期,證券代號,持股分級,人數,股數,占集保庫存數比例%\n20261113,2330,1,10,999,0.10\n20261113,2330,16,0,0,0\n20261113,2330,17,10,999,100\n20261113,1101,1,5,5,1\n"
        for raw in (text.encode("utf-8-sig"), text.encode("cp950")):
            rows = parse_csv(decode(raw), {"2330"})
            self.assertEqual([r["level"] for r in rows], [1, 17])
            self.assertEqual(rows[0]["date"], "20261113")

    def test_levels(self):
        from twradar.analysis import retail_levels, whale_level
        P = {**DEFAULT_RULES, "whaleAmount": 0}
        self.assertEqual(whale_level(P, {}, 2340), (15, 1000))                 # 固定千張
        self.assertEqual(whale_level(P, {"whaleLots": 400}, 2340), (12, 400))  # 個股另設
        P["whaleAmount"] = 10000                                                # 1 億元
        self.assertEqual(whale_level(P, {}, 2340), (8, 40))                    # 約 43 張 → 40 張級距
        self.assertEqual(whale_level(P, {}, 71.9), (15, 1000))                 # 約 1,391 張 → 上限 1000
        self.assertEqual(whale_level(P, {"whaleLots": 800}, 71.9), (14, 800))  # 個股設定優先
        self.assertEqual(retail_levels(P), (8, 50))                            # 50 張以下 = 第 1–8 級

    def test_weekly_crawl_and_whale_signal(self):
        from twradar.analysis import indicators_many
        from twradar.jobs import Crawler
        days = weekdays(30)
        fx = FakeExchange(days)
        _, opts = start_fake(fx)
        cfg, db, st = setup_env(opts)
        cr = Crawler(db, cfg, st, transport=Fetcher(0, "test"))
        d1 = days[-6]
        fx.tdcc_date = d1
        self.assertEqual(cr.crawl_weekly(d1), d1)
        self.assertEqual({r["code"] for r in db.q("SELECT DISTINCT code FROM holders")}, {"2330", "2454", "6488"})
        self.assertIsNone(cr.crawl_weekly(days[-5]))  # 未滿 7 天不再抓
        d2 = days[-1]
        fx.tdcc_date, fx.tdcc_whale, fx.tdcc_retail = d2, 78.5, 1300
        self.assertEqual(cr.crawl_weekly(d2), d2)
        rec = indicators_many(db, ["2330"], d2, {"whaleAmount": 0})["2330"]
        self.assertEqual((rec["holdersDate"], rec["whaleLots"], rec["whalePct"], rec["whaleChg"]), (d2, 1000, 78.5, -1.5))
        self.assertEqual(rec["holdersChgPct"], 12.5)  # 2,400 → 2,700 人
        self.assertEqual(rec["retailChg"], 300)
        # 持有面：獲利達標＋大戶減碼＋散戶增加 → 獲利保護減碼
        rec.update(close=150.0, ma20=140.0, vol=100, vol5=100, chgPct=1)
        h = evaluate(rec, {"holding": True, "cost": 100}, DEFAULT_RULES)["hold"]
        self.assertEqual((h["light"], h["rule"]), ("reduce", "獲利保護"))
        self.assertTrue(any("大戶" in x for x in h["reasons"]) and any("股東人數" in x for x in h["reasons"]))
        # 集保資料還沒更新：不重複寫入、不報錯
        fx.tdcc_date = d2
        from datetime import timedelta
        d3 = (D.to_date(d2) + timedelta(days=8)).strftime("%Y%m%d")
        n = db.one("SELECT COUNT(*) AS n FROM holders")["n"]
        self.assertIsNone(cr.crawl_weekly(d3))
        self.assertEqual(db.one("SELECT COUNT(*) AS n FROM holders")["n"], n)

    def test_weekly_source_validation(self):
        from twradar.settings import SettingsError, SettingsStore
        st = SettingsStore(Path(tempfile.mkdtemp()) / "settings.json", 50)
        s = st.get()
        s["sources"]["weekly"] = ["twse"]
        with self.assertRaises(SettingsError) as cm:
            st.save(s)
        self.assertEqual(cm.exception.errors[0]["path"], "sources.weekly[0]")


class V3RulesTests(unittest.TestCase):
    """v0.3 規則（2026-11-13 專家審閱後）。v0.4 沿用其中的條件，這裡固定用 v0.3 規則檢查條件本身。"""
    # 未持有、回測月線有守後出帶量紅 K、法人由賣轉買
    BASE = {"close": 105.0, "open": 101.0, "high": 106, "low": 100.5, "chgPct": 3.0, "candle": 1, "vol": 150, "vol5": 100,
            "ma5": 102.0, "ma20": 100.0, "ma20Prev": 99.8, "prevHigh": 110.0, "pbLowMinPct": 0.5, "pbCloseMinPct": -0.8,
            "foreign": 300, "trust": 20, "instNet": 320, "foreignStreak": 1, "trustStreak": 1, "instTurn": True,
            "foreign5d": 100, "trust5d": 0, "marginChg": 50, "amt5": 50000, "upperShadowPct": 10, "prevFromHigh20": -5}

    def ev(self, rec=None, **stock):
        from twradar.rules import v03_playbooks
        return evaluate({**self.BASE, **(rec or {})}, stock, DEFAULT_RULES, {"playbooks": v03_playbooks()})

    def test_first_entry(self):
        e = self.ev()
        self.assertEqual((e["light"], e["lightLabel"], e["rule"]), ("go", "上車訊號", "上車"))
        # 月線下彎（空頭反彈第一天）→ 不上車
        e = self.ev({"ma20Prev": 100.5, "ma5": 99})
        self.assertEqual(e["light"], "wait")
        self.assertTrue(any("月線止跌翻揚" in n for n in e["needs"]))
        # 回測期間曾有效跌破月線 → 沒守住
        self.assertEqual(self.ev({"pbCloseMinPct": -3})["light"], "wait")
        # 黑 K 不上車
        self.assertEqual(self.ev({"candle": -1, "open": 106})["light"], "wait")

    def test_add_requires_profit_and_breakout(self):
        brk = {"close": 112.0, "high": 113, "foreignStreak": 3, "instTurn": False}
        e = self.ev(brk, holding=True, cost=100)
        self.assertEqual((e["light"], e["lightLabel"]), ("go", "加碼訊號"))
        # 底倉沒賺 3% → 不加碼（不攤平），還差裡要寫出原因
        e = self.ev(brk, holding=True, cost=110)
        self.assertEqual(e["light"], "wait")
        self.assertTrue(any("不攤平" in n for n in e["needs"]))
        # 沒填成本：資料不足以判斷加碼
        self.assertEqual(self.ev(brk, holding=True)["light"], "wait")
        # 持有但沒突破前高 → 不加碼（上車條件不適用於持有中）
        self.assertEqual(self.ev(holding=True, cost=90)["light"], "wait")

    def test_margin_rules(self):
        # 融資增加 < 法人買超 30%：健康；融資 > 法人買超：追價過熱 → 否決
        self.assertEqual(self.ev()["checks"]["retail"], "pass")
        e = self.ev({"marginChg": 400})
        self.assertEqual(e["light"], "stop")
        self.assertIn("融資追價", e["warnings"][0])
        # 收黑、法人賣、融資增 → 否決
        e = self.ev({"candle": -1, "open": 107, "foreign": -100, "trust": 0, "instNet": -100, "chgPct": -1})
        self.assertEqual(e["light"], "stop")

    def test_conflicts_asymmetric(self):
        # 外資買、投信賣（投信賣 ≥ 25% 且金額 ≥ 5 日均額 3%）→ 否決
        e = self.ev({"foreign": 400, "trust": -150, "instNet": 250})
        self.assertEqual(e["light"], "stop")
        self.assertIn("投信賣、外資買", e["warnings"][0])
        # 投信買、外資賣 → 觀察（可能是投信認養）
        e = self.ev({"foreign": -150, "trust": 400, "instNet": 250})
        self.assertEqual((e["light"], e["rule"]), ("wait", "投信買、外資賣"))
        # 金額太小（< 5 日均成交金額 3%）不算對作
        self.assertEqual(self.ev({"foreign": 400, "trust": -150, "instNet": 250, "amt5": 1_000_000})["light"], "go")

    def test_amplify_v3(self):
        base = {"foreignStreak": 1, "trustStreak": 0, "instTurn": False, "trust": 0, "trust5d": 0}
        # 前 4 日淨賣、今天大買：不算放大
        self.assertEqual(self.ev({**base, "foreign": 300, "foreign5d": -500})["checks"]["inst"], "fail")
        # 前 4 日淨買 100（平均 25）、今天 300 張 × 105 元 = 3,150 萬 → 放大
        self.assertEqual(self.ev({**base, "foreign": 300, "foreign5d": 400})["checks"]["inst"], "pass")
        # 小量雜訊：今天 16 張（佔量 < 10%、金額 < 3,000 萬）→ 不算
        self.assertEqual(self.ev({**base, "foreign": 16, "foreign5d": 46, "vol": 1000})["checks"]["inst"], "fail")

    def test_market_filter(self):
        e = self.ev({"mktClose": 20000, "mktMa20": 21000, "mktMa20Prev": 21100})
        self.assertEqual((e["light"], e["rule"]), ("wait", "大盤逆風"))
        self.assertTrue(any("大盤逆風" in w for w in e["warnings"]))
        self.assertEqual(self.ev({"mktClose": 20000, "mktMa20": 21000, "mktMa20Prev": 20900})["light"], "go")

    def test_ex_rights_adjustment(self):
        from twradar.analysis import _indicators, adjust_prices
        days = sorted(D.weekdays_back("20261111", 25), reverse=True)
        # 前 24 天收 100；今天除息 5 元（參考價 95），收 96、漲 +1
        q = [{"date": d, "open": 100, "high": 101, "low": 99, "close": 100.0, "change": 0.0, "volume": 1000, "value": 1e8}
             for d in days]
        q[0].update(open=95, high=97, low=95, close=96.0, change=1.0)
        adj, ev = adjust_prices(q)
        self.assertEqual(ev, [days[0]])
        self.assertAlmostEqual(adj[1]["close"], 95.0)
        rec = _indicators(q, [], None, None, days[0])
        self.assertAlmostEqual(rec["ma20"], 95.05, 2)        # 未還原會是 99.8
        self.assertEqual(rec["prevHigh"], 95.0)
        # 中間缺了一個交易日（資料缺漏）：不調整
        trading = sorted(days)
        q2 = [q[0]] + q[2:]
        self.assertEqual(adjust_prices(q2, trading)[1], [])
        # 停止交易後恢復：1 拆 4（國巨 2025），中間 3 個交易日沒有成交（可能沒有列，或有列但收盤是空的）
        base = [{"date": d, "open": 600, "high": 610, "low": 590, "close": 600.0, "change": 0.0, "volume": 1000, "value": 1e8}
                for d in days]
        base[0].update(open=152, high=155, low=150, close=153.0, change=3.0)   # 參考價 150 = 600 ÷ 4
        for q3 in ([base[0]] + base[4:],
                   [base[0]] + [{**x, "open": None, "high": None, "low": None, "close": None, "change": None, "volume": 0}
                                for x in base[1:4]] + base[4:]):
            adj3, ev3 = adjust_prices(q3, trading)
            self.assertEqual(ev3, [days[0]])
            self.assertAlmostEqual(adj3[-1]["close"], 150.0)
        # 一樣隔 3 天但只差 20%（這幾天的正常漲跌就可能造成）：不調整
        base[0].update(close=483.0, change=3.0)
        self.assertEqual(adjust_prices([base[0]] + base[4:], trading)[1], [])

    def test_upgrade_old_defaults(self):
        from twradar.rules import default_playbooks, p3_playbooks
        from twradar.settings import SettingsStore
        path = Path(tempfile.mkdtemp()) / "settings.json"
        st = SettingsStore(path, 50)
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop("rulesVersion")
        data["playbooks"] = p3_playbooks()
        for p_ in data["params"]:
            if p_["id"] == "profitTargetPct":
                p_["value"] = 20      # 舊預設 → 升級為 10
            if p_["id"] == "limitNearPct":
                p_["value"] = 8.5     # 使用者自己改過 → 不動
        path.write_text(json.dumps(data), encoding="utf-8")
        s = SettingsStore(path, 50).get()
        self.assertEqual(s["playbooks"], default_playbooks())
        vals = {p_["id"]: p_["value"] for p_ in s["params"]}
        self.assertEqual((vals["profitTargetPct"], vals["limitNearPct"], vals["whaleAmount"]), (10, 8.5, 10000))
        # 使用者改過的規則不覆蓋
        data["playbooks"]["entry"].insert(1, {"light": "noAdd", "label": "自訂", "when": "blowoffBlack"})
        path.write_text(json.dumps(data), encoding="utf-8")
        s = SettingsStore(path, 50).get()
        self.assertEqual(s["playbooks"]["entry"][1]["label"], "自訂")
        self.assertEqual(s["rulesVersion"], 8)
        # v0.3 預設 → 升級為目前預設；參數不再重設
        from twradar.rules import v03_playbooks
        data["playbooks"], data["rulesVersion"] = v03_playbooks(), 3
        for p_ in data["params"]:
            if p_["id"] == "profitTargetPct":
                p_["value"] = 20
        path.write_text(json.dumps(data), encoding="utf-8")
        s = SettingsStore(path, 50).get()
        self.assertEqual((s["playbooks"], s["rulesVersion"]), (default_playbooks(), 8))
        # v0.4 預設 → v0.5
        from twradar.rules import v04_playbooks
        data["playbooks"], data["rulesVersion"] = v04_playbooks(), 4
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(SettingsStore(path, 50).get()["playbooks"], default_playbooks())
        self.assertEqual({p_["id"]: p_["value"] for p_ in s["params"]}["profitTargetPct"], 20)
        self.assertIn("inst5dPct", {p_["id"] for p_ in s["params"]})

    def test_per_rule_confirm(self):
        from twradar.analysis import _apply_confirm
        prev = [{"light": "wait", "rawLight": "wait", "hold": {"light": "keep", "rawLight": "keep"}}]
        sig = {"light": "go", "lightLabel": "上車訊號", "confirm": None,
               "hold": {"light": "exit", "lightLabel": "退場", "confirm": 1}}
        _apply_confirm(sig, prev, 2)
        self.assertEqual(sig["light"], "wait")          # 上車：等第 2 天確認
        self.assertEqual(sig["pending"], "go")
        self.assertEqual(sig["hold"]["light"], "exit")  # 停損：當日執行


class BacktestTests(unittest.TestCase):
    """回溯分析：不偷看未來、股票池、交易模擬、報表。"""

    @classmethod
    def setUpClass(cls):
        from twradar.jobs import Crawler
        cls.days = weekdays(150)
        fx = FakeExchange(cls.days)
        # 2330：前 100 天在 100 附近，之後漲到 110 以上，再跌到 90 以下
        path = [100 + (i % 3) for i in range(100)] + [106 + i * 0.5 for i in range(20)] + [90 - i * 0.2 for i in range(30)]
        fx.set_path("2330", path)
        fx.taiex = {d: 20000 + i * 10 for i, d in enumerate(cls.days)}
        _, opts = start_fake(fx)
        cls.cfg, cls.db, cls.st = setup_env(opts)
        cr = Crawler(cls.db, cls.cfg, cls.st, transport=Fetcher(0, "test"))
        for d in cls.days:
            cr.crawl_day(d, final=True, analyze=False)
        cls.dates = [r["date"] for r in cls.db.q("SELECT date FROM market WHERE taiex IS NOT NULL ORDER BY date")]

    def test_no_lookahead(self):
        """回溯時的指標，必須等於當天實際用資料庫算出的指標（只用當天以前的資料）。"""
        from twradar.analysis import indicators_many
        from twradar.backtest import History
        h = History(self.db, ["2330", "6488"], self.dates[-1])
        for d in (self.dates[70], self.dates[110], self.dates[-1]):
            live = indicators_many(self.db, ["2330", "6488"], d)
            for c in ("2330", "6488"):
                bt = h.rec(c, d, DEFAULT_RULES)
                for k, v in live[c].items():
                    if k in ("source", "holdersDate", "whaleLots", "whalePct", "retailLots", "retailPeople", "holdersTotal",
                             "totalShares", "capAmt"):
                        continue
                    self.assertEqual(bt.get(k), v, (c, d, k))

    def test_universe_point_in_time(self):
        from twradar.backtest import BTConfig, rank_universe
        u = rank_universe(self.db, self.dates[100], BTConfig("", "", "", top_large=1, top_mid=2))
        self.assertEqual(u["6488"], {"上櫃"})
        self.assertEqual(sorted(x for c in ("2330", "2454") for x in u[c]), ["中型", "大型"])

    def test_trade_simulation(self):
        """自訂規則：收盤 > 105 上車、收盤 < 95 停損，檢查成交日與報酬（隔日開盤成交、扣費稅）。"""
        from twradar import backtest as B
        S = self.st.get()
        S["conditions"] = [{"id": "cUp", "label": "上", "left": {"field": "close"}, "op": ">", "right": 105},
                           {"id": "cDn", "label": "下", "left": {"field": "close"}, "op": "<", "right": 95}]
        S["playbooks"] = {"entry": [{"light": "add", "label": "上車", "when": {"all": ["notHolding", "cUp"]}},
                                    {"light": "watch", "default": True}],
                          "hold": [{"light": "exit", "label": "停損", "when": "cDn"}, {"light": "keep", "default": True}]}
        S["watchlist"] = [w for w in S["watchlist"] if w["code"] == "2330"]
        conf = B.BTConfig(start=self.dates[80], end=self.dates[-1], split=self.dates[120], universe="watchlist")
        res = B.run(self.db, S, conf)
        trades = res["results"][0]["tradeList"]
        self.assertEqual(len(trades), 1)
        t = trades[0]
        self.assertEqual((t["entry"], t["exit"], t["reason"]), (self.dates[101], self.dates[121], "停損"))
        # 買在 106（第 101 天開盤＝第 100 天收盤），賣在 90（第 121 天開盤＝第 120 天收盤）
        fee, tax = 0.001425, 0.003
        self.assertAlmostEqual(t["ret"], ((90 * (1 - fee - tax)) / (106 * (1 + fee)) - 1) * 100, 2)
        ev = {(e["kind"], e["tag"], e["regime"], e["sample"]): e for e in res["results"][0]["events"]}
        self.assertEqual(ev[("退場：停損", "全部", "全部", "全期")]["f5"]["n"], 1)

    def test_cost_adjusted_for_dividend_and_split(self):
        """持有成本隨買進後的除息、股票分割調整（緯穎配息、國巨 1 拆 4）。"""
        from twradar.analysis import indicators_many
        ds = self.dates
        rows = []
        for i, d in enumerate(ds[:80]):
            if 70 <= i <= 72:
                continue                                    # 停止交易（面額變更）
            if i < 50:
                close, chg = 100.0, 0.0
            elif i == 50:
                close, chg = 95.0, 0.0                      # 除息 5 元：參考價 95
            elif i < 73:
                close, chg = 95.0, 0.0
            else:
                close, chg = 23.75, 0.0                     # 1 拆 4：參考價 23.75
            rows.append((d, "9998", "測試", "TWSE", close, close, close, close, chg, 1_000_000, 1e8, "test"))
        with self.db.tx() as c:
            c.executemany("INSERT INTO quotes(date,code,name,market,open,high,low,close,change,volume,value,src) "
                          "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        try:
            S = self.st.get()
            P = {**DEFAULT_RULES, **{p["id"]: p["value"] for p in S["params"]}}
            stock = {"code": "9998", "holding": True, "cost": 100.0, "buyDate": ds[40]}
            rec = indicators_many(self.db, ["9998"], ds[79], P, {"9998": stock})["9998"]
            self.assertAlmostEqual(rec["costFactor"], 0.95 * 0.25, 4)
            self.assertEqual(rec["costExDates"], [ds[73], ds[50]])
            self.assertAlmostEqual(rec["peakClose"], 23.75, 2)       # 還原後的最高價，不是 100
            h = evaluate(rec, stock, P, S)["hold"]
            self.assertAlmostEqual(h["costAdj"], 23.75, 2)
            self.assertGreater(h["profitPct"], -1)                   # 只剩手續費與稅；未調整會是 −76%
            self.assertNotEqual(h["rule"], "停損")
            # 除息日當天才買：成本不調整
            rec2 = indicators_many(self.db, ["9998"], ds[60], P, {"9998": {**stock, "buyDate": ds[50], "cost": 95.0}})["9998"]
            self.assertNotIn("costFactor", rec2)
            # 沒填買進日：不知道成本是哪一天的，不調整
            rec3 = indicators_many(self.db, ["9998"], ds[79], P, {"9998": {**stock, "buyDate": None}})["9998"]
            self.assertNotIn("costFactor", rec3)
        finally:
            with self.db.tx() as c:
                c.execute("DELETE FROM quotes WHERE code='9998'")

    def test_trade_simulation_no_trade_day(self):
        """進場日當天沒有成交（暫停交易，開收盤皆空）：不能當掉，改在下一個有成交的日子進場。"""
        from twradar import backtest as B
        S = self.st.get()
        S["conditions"] = [{"id": "cUp", "label": "上", "left": {"field": "close"}, "op": ">", "right": 105},
                           {"id": "cDn", "label": "下", "left": {"field": "close"}, "op": "<", "right": 95}]
        S["playbooks"] = {"entry": [{"light": "add", "label": "上車", "when": {"all": ["notHolding", "cUp"]}},
                                    {"light": "watch", "default": True}],
                          "hold": [{"light": "exit", "label": "停損", "when": "cDn"}, {"light": "keep", "default": True}]}
        S["watchlist"] = [w for w in S["watchlist"] if w["code"] == "2330"]
        d = self.dates[101]
        old = self.db.q("SELECT open, high, low, close, change FROM quotes WHERE date=? AND code='2330'", (d,))[0]
        try:
            with self.db.tx() as c:
                c.execute("UPDATE quotes SET open=NULL, high=NULL, low=NULL, close=NULL, change=NULL, volume=0 "
                          "WHERE date=? AND code='2330'", (d,))
            conf = B.BTConfig(start=self.dates[80], end=self.dates[-1], split=self.dates[120], universe="watchlist")
            trades = B.run(self.db, S, conf)["results"][0]["tradeList"]
            self.assertEqual([(t["entry"], t["reason"]) for t in trades], [(self.dates[102], "停損")])
        finally:
            with self.db.tx() as c:
                c.execute("UPDATE quotes SET open=?, high=?, low=?, close=?, change=? WHERE date=? AND code='2330'",
                          (*tuple(old), d))

    def test_max_adds_zero(self):
        """_maxAdds=0：同一套規則下，對照組完全不加碼；預設會加碼。"""
        from twradar import backtest as B
        S = self.st.get()
        S["conditions"] = [{"id": "cUp", "label": "上", "left": {"field": "close"}, "op": ">", "right": 0}]
        S["playbooks"] = {"entry": [{"light": "add", "label": "上車", "when": {"all": ["notHolding", "cUp"]}},
                                    {"light": "add", "label": "加碼", "when": {"all": ["isHolding", "cUp"]}},
                                    {"light": "watch", "default": True}],
                          "hold": [{"light": "keep", "default": True}]}
        conf = B.BTConfig(start=self.dates[80], end=self.dates[-1], split=self.dates[120], universe="watchlist",
                          variants=[("目前設定", {}), ("不加碼", {"_maxAdds": 0})], study=False, scan=False)
        res = B.run(self.db, S, conf)
        self.assertGreater(sum(t["adds"] for t in res["results"][0]["tradeList"]), 0)
        self.assertEqual(res["results"][1]["portfolio"]["10"].get("taken") is not None, True)
        trades0 = B.run(self.db, S, B.BTConfig(start=self.dates[80], end=self.dates[-1], split=self.dates[120], universe="watchlist",
                                               variants=[("不加碼", {"_maxAdds": 0})], study=False, scan=False))
        self.assertEqual(sum(t["adds"] for t in trades0["results"][0]["tradeList"]), 0)

    def test_pivot(self):
        """平點研究：由跌轉平＝谷、由漲轉平＝峰；隔天開盤買；不用未來資料；整體可跑。"""
        from twradar import pivot
        import random
        rnd = random.Random(7)
        n = 120
        # 前 100 天緩漲＋雜訊（建立波動度），之後 10 天急跌，再 10 天走平
        C = [100 * (1.002 ** k) * (1 + rnd.uniform(-0.01, 0.01)) for k in range(100)]
        C += [C[-1] * (0.97 ** (k + 1)) for k in range(10)]
        C += [C[-1] * (1 + rnd.uniform(-0.001, 0.001)) for _ in range(10)]
        V = [1000] * 100 + [1500] * 10 + [500] * 10
        N = [10] * n
        hit = [i for i in range(n) if (pivot.flags(C, V, N, i, 5) or {}).get("trough")]
        self.assertTrue(hit and all(i >= 110 for i in hit), hit)
        self.assertFalse(any((pivot.flags(C, V, N, i, 5) or {}).get("peak") for i in range(100, n)))
        # 峰：鏡像
        C2 = C[:100] + [C[99] * (1.03 ** (k + 1)) for k in range(10)]
        C2 += [C2[-1] * (1 + rnd.uniform(-0.001, 0.001)) for _ in range(10)]
        self.assertTrue(any((pivot.flags(C2, V, N, i, 5) or {}).get("peak_loud") is False and
                            (pivot.flags(C2, V, N, i, 5) or {}).get("peak") for i in range(110, n)))
        # 不用未來資料：改掉 i 之後的價格，第 i 天的判定不變
        i = hit[0]
        fut = C[:i + 1] + [x * 3 for x in C[i + 1:]]
        self.assertEqual(pivot.flags(C, V, N, i, 5), pivot.flags(fut, V, N, i, 5))
        # 隔天開盤買、第 i+h 天收盤
        O = [x * 1.01 for x in C]
        self.assertAlmostEqual(pivot.forward(O, C, 50, 5), (C[55] / O[51] - 1) * 100)
        self.assertIsNone(pivot.forward(O, C, n - 3, 5))
        # 整體
        r = pivot.study(self.db, self.dates[0], self.dates[-1], windows=(3, 5), horizons=(5,))
        self.assertEqual(len(r["rows"]), 2 * len(pivot.GROUPS) * 1 * 2)
        base = [x for x in r["rows"] if x["key"] == "base"]
        self.assertTrue(all(x["excess"] in (0, 0.0) for x in base if x["n"]))
        self.assertIn("切段 3 天", pivot.render(r))
        self.assertIn("轉上率", pivot.render(r))
        self.assertEqual(len(r["features"]), 2 * len(pivot.FEATURES) * 2)
        # 轉折：急跌 10 天後急漲 → 轉折↑；平點之後的下一段結果
        C3 = C[:110] + [C[109] * (1.03 ** (k + 1)) for k in range(10)]
        self.assertTrue(any((pivot.flags(C3, V, N, i, 5) or {}).get("turn_up") for i in range(110, n)))
        f = pivot.flags(C3, V, N, 110, 5) or pivot.flags(C, V, N, hit[0], 5)
        self.assertEqual(pivot.outcome(C3, 109, 5, 0.05), "轉上")
        self.assertEqual(pivot.outcome(C, 100, 5, 0.05), "續跌")
        self.assertIsNone(pivot.outcome(C, n - 2, 5, 0.05))
        self.assertIsNotNone(f)

    def test_paper_portfolio(self):
        """實盤追蹤：只往後記錄、隔天開盤成交、份數上限、已處理的日子不重算。"""
        from twradar import paper
        from twradar.analysis import evaluate
        from twradar.backtest import History
        S = self.st.get()
        S = {**S, "watchlist": S["watchlist"]}
        paper.reset(self.db)
        try:
            ds = self.dates[95:140]
            self.assertEqual(paper.step(self.db, S, ds[0]), 1)         # 第一次：從這天開始
            self.assertEqual(paper.step(self.db, S, ds[-1]), len(ds) - 1)   # 補上中間的日子
            self.assertEqual(paper.step(self.db, S, ds[-1]), 0)        # 已處理過：不重算
            nav = self.db.q("SELECT * FROM paper_nav WHERE book=10 ORDER BY date")
            self.assertEqual([r["date"] for r in nav], ds)
            self.assertAlmostEqual(nav[0]["equity"], 1.0)
            for b in paper.BOOKS:
                self.assertTrue(all(r["npos"] <= paper.slots_of(b) for r in self.db.q("SELECT npos FROM paper_nav WHERE book=?", (b,))))
            buys = self.db.q("SELECT * FROM paper_log WHERE side='買進' ORDER BY date")
            self.assertTrue(buys, "測試資料應該要有買進")
            P = {**DEFAULT_RULES, **{p["id"]: p["value"] for p in S["params"]}}
            h = History(self.db, sorted({r["code"] for r in buys}), self.dates[-1])
            for r in buys:
                self.assertEqual(self.dates[self.dates.index(r["sig_date"]) + 1], r["date"])   # 隔天成交
                raw = h.raw[r["code"]][r["date"]]
                self.assertEqual(r["px"], raw["open"] or raw["close"])                          # 開盤價
                self.assertEqual(evaluate(h.rec(r["code"], r["sig_date"], P), {"code": r["code"]}, P, S)["light"], "go")
            first = [dict(x) for x in self.db.q("SELECT * FROM paper_nav ORDER BY book, date")]
            s = paper.summary(self.db)
            self.assertEqual({b["book"] for b in s["books"]}, set(paper.BOOKS))
            self.assertEqual({b["book"]: b["slots"] for b in s["books"]}[1020], 20)
            self.assertTrue(paper._skipped(1020, {"中型"}))
            self.assertFalse(paper._skipped(1020, {"中型", "觀察清單"}))
            self.assertFalse(paper._skipped(20, {"中型"}))
            # 中型最多 1/3（20 份 → 6 檔）：已持有 5 檔中型，只能再挑 1 檔中型，大型照挑
            uni = {f"M{i}": {"中型"} for i in range(9)} | {"L1": {"大型"}, "L2": {"大型", "中型"}}
            ordered = [(0, "M5"), (1, "M6"), (2, "L1"), (3, "M7"), (4, "L2")]
            took, rest = paper._pick(2020, ordered, {f"M{i}" for i in range(5)}, uni, 3)
            self.assertEqual([x[1] for x in took], ["M5", "L1"])
            self.assertEqual([x[1] for x in rest], ["M6", "M7", "L2"])
            self.assertEqual(paper._pick(20, ordered, set(), uni, 2)[0], ordered[:2])
            self.assertEqual(s["books"][0]["latest"], ds[-1])
            # 之後再往前推，過去的紀錄不變
            paper.step(self.db, S, self.dates[-1])
            again = [dict(x) for x in self.db.q("SELECT * FROM paper_nav WHERE date<=? ORDER BY book, date", (ds[-1],))]
            self.assertEqual(first, again)
            # 熔斷：前一天的高點是 1.3（現在 1.0，回落 23%）→ 有上車候選也不下新的買單
            sd = buys[0]["sig_date"]
            paper.reset(self.db)
            with self.db.tx() as c:
                c.execute("INSERT INTO paper_nav(book,date,equity,cash,npos,bench,version,cands,halted,peak) "
                          "VALUES(10,?,1,1,0,1,'t',0,0,1.3)", (self.dates[self.dates.index(sd) - 1],))
            paper.step(self.db, S, sd, books=(10,))
            n1 = self.db.one("SELECT * FROM paper_nav WHERE book=10 AND date=?", (sd,))
            self.assertEqual(n1["halted"], 1)
            self.assertGreater(n1["cands"], 0, "這天要有上車候選，熔斷才有意義")
            self.assertIsNone(self.db.one("SELECT 1 AS x FROM paper_order WHERE book=10 AND side='buy'"))
            self.assertTrue(paper.summary(self.db)["books"][0]["halted"])
            # 賣出：2330 在高檔買進後一路下跌，應該會出場，隔天開盤賣出、資產回到現金
            paper.reset(self.db)
            d0 = self.dates[118]
            with self.db.tx() as c:
                c.execute("INSERT INTO paper_nav(book,date,equity,cash,npos,bench,version,cands) VALUES(10,?,1,0.9,1,1,'t',0)", (d0,))
                c.execute("INSERT INTO paper_pos(book,code,entry_date,entry_px,alloc,score,rule,why,sig_date) "
                          "VALUES(10,'2330',?,110,0.1,NULL,'上車','',?)", (d0, self.dates[117]))
            paper.step(self.db, S, self.dates[-1], books=(10,))
            sold = self.db.one("SELECT * FROM paper_log WHERE book=10 AND code='2330' AND side='賣出'")
            self.assertIsNotNone(sold)
            self.assertEqual(self.dates[self.dates.index(sold["sig_date"]) + 1], sold["date"])
            self.assertLess(sold["ret"], 0)
            self.assertIsNone(self.db.one("SELECT 1 AS x FROM paper_pos WHERE book=10 AND code='2330'"))
        finally:
            paper.reset(self.db)

    def test_tracking_record_and_forward(self):
        """模型追蹤：判定與報酬定義都和回溯分析一致；未滿期的報酬之後會回填；收盤分析後自動記錄。"""
        from twradar import tracking
        from twradar.backtest import History
        from twradar.jobs import Crawler
        S = self.st.get()
        ds = self.dates[90:130]
        try:
            self.assertGreater(tracking.record(self.db, S, ds), 0)
            h = History(self.db, ["2330"], self.dates[-1])
            P = {**DEFAULT_RULES, **{p["id"]: p["value"] for p in S["params"]}}
            for d in (ds[5], ds[20]):
                r = self.db.one("SELECT * FROM track WHERE date=? AND code='2330'", (d,))
                self.assertEqual(r["kind"], tracking.kind_of(evaluate(h.rec("2330", d, P), {"code": "2330"}, P, S)))
                self.assertAlmostEqual(r["f5"], h.fwd("2330", d)[5], 3)
                self.assertEqual(r["version"], tracking.rules_version(S))
            last = self.db.one("SELECT f5, f20 FROM track WHERE date=? AND code='2330'", (ds[-1],))
            self.assertIsNone(last["f20"])  # 記錄當時還沒有之後的資料
            self.assertGreater(tracking.update_forward(self.db, self.dates[-1]), 0)
            last = self.db.one("SELECT f20 FROM track WHERE date=? AND code='2330'", (ds[-1],))
            self.assertAlmostEqual(last["f20"], h.fwd("2330", ds[-1])[20], 3)
            s = tracking.refresh(self.db)
            self.assertIn(s["status"], ("樣本不足", "累積中", "正常", "偏離"))
            self.assertEqual(s["latest"], ds[-1])
            # 收盤分析後自動記錄
            cr = Crawler(self.db, self.cfg, self.st, transport=Fetcher(0, "test"))
            cr.crawl_day(self.dates[-1], final=True, analyze=True)
            self.assertTrue(self.db.one("SELECT COUNT(*) AS n FROM track WHERE date=?", (self.dates[-1],))["n"])
            self.assertEqual(tracking.cached(self.db)["latest"], self.dates[-1])
        finally:
            with self.db.tx() as c:
                c.execute("DELETE FROM track")
            self.db.set_setting("tracking", None)

    def test_cli_and_report(self):
        import contextlib
        from types import SimpleNamespace
        from twradar.cli import run_backtest
        from twradar.server import latest_backtest
        out = Path(self.cfg.home) / "backtest" / "20261114-010000"
        os.environ["TWRADAR_HOME"] = self.cfg.home
        try:
            args = SimpleNamespace(start=None, end=None, split=None, universe="auto", grid=["profitTargetPct=8,12"],
                                   compare=["inst1d,market"], no_study=False, no_scan=False, max_adds=2, out=str(out))
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                code = run_backtest(self.cfg, args)
            summary = latest_backtest()  # 狀態 API 會附上最新一次回溯摘要
        finally:
            os.environ["TWRADAR_HOME"] = TMP
        self.assertEqual(summary["run"], "20261114-010000")
        self.assertEqual([v["name"] for v in summary["variants"]][3:], ["法人看單日", "不用大盤逆風"])
        self.assertIn("marketWeak", summary["conditions"])
        self.assertIn(summary["conditions"]["marketWeak"]["樣本內"]["verdict"], ("樣本不足", "看不出差別", "成立後較好", "成立後較差"))
        self.assertIn("綜合＋不追高", summary["scan"]["methods"])
        os.environ["TWRADAR_HOME"] = self.cfg.home
        try:
            from twradar.server import App, latest_scan_study
            (out.parent / "20261114-020000").mkdir()   # 較新、但略過掃描驗證的回溯
            (out.parent / "20261114-020000" / "result.json").write_text(json.dumps({"results": [], "scan": None}), encoding="utf-8")
            self.assertEqual(latest_scan_study()[0], "20261114-010000")
            api = App(self.cfg, self.db, self.st, start_background=False).scan()
            self.assertIn("hit", api["validation"]["法人"]["樣本外"])
        finally:
            (out.parent / "20261114-020000" / "result.json").unlink()
            (out.parent / "20261114-020000").rmdir()
            os.environ["TWRADAR_HOME"] = TMP
        self.assertIn("全期", summary["trades"])
        self.assertEqual(code, 0, buf.getvalue())
        html_ = (out / "report.html").read_text(encoding="utf-8")
        for k in ("回溯分析", "進場訊號", "規則與參數對照", "profitTargetPct=8", "條件研究", "全市場掃描驗證", "注意事項", "累積損益（資金曲線）", "最關鍵的比較"):
            self.assertIn(k, html_)
        res = json.loads((out / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(len(res["results"]), 5)
        self.assertEqual(set(res["results"][0]["portfolio"]), {"5", "10", "20", "30", "50", "10排序", "20排序", "30排序", "50排序"}
                         | {f"{n}排序·{k}" for n in (20, 30) for k in ("風險部位", "熔斷", "風險＋熔斷")})
        self.assertIn("加權指數", res["benchmarks"])
        self.assertIn("total", res["results"][1]["portfolio"]["10"])
        self.assertIn("total", res["results"][1]["portfolio"]["30排序"])
        self.assertEqual(len(res["timing"]), 11)
        self.assertNotIn("full", json.dumps(res["results"][0]["portfolio"]))
        self.assertTrue((out / "trades.csv").exists())

    def test_rule_variants(self):
        """對照組：拿掉否決條件、換條件、整套換成前一版；整條規則只剩被拿掉的條件時整條拿掉。"""
        from twradar import backtest as B
        from twradar.rules import default_playbooks, v03_playbooks
        from twradar.settings import validate
        S = self.st.get()
        veto = B._veto_ids(S)
        self.assertEqual(veto, ["belowMa20", "marginExcess", "foreignExit"])
        vs = B.preset_variants(["v03,veto", "inst1d,market"], S)
        self.assertEqual([n for n, _ in vs], ["v0.3", "不用否決：belowMa20", "不用否決：marginExcess", "不用否決：foreignExit", "不用任何否決",
                                             "法人看單日", "不用大盤逆風"])
        with self.assertRaises(ValueError):
            B.preset_variants(["nope"], S)
        S1, p1 = B.apply_variant(S, {"_drop": ["marginExcess"], "stopLossPct": 8})
        self.assertEqual({r["label"]: r for r in S1["playbooks"]["entry"]}["否決"]["when"]["any"], ["belowMa20", "foreignExit"])
        self.assertEqual(p1, {"stopLossPct": 8})
        self.assertEqual(S["playbooks"], default_playbooks())   # 原設定不變
        S2, _ = B.apply_variant(S, {"_drop": veto})
        self.assertNotIn("否決", [r["label"] for r in S2["playbooks"]["entry"]])
        S3, _ = B.apply_variant(S, dict(vs[5][1]))
        e3 = {r["label"]: r for r in S3["playbooks"]["entry"]}
        self.assertEqual(e3["投信買、外資賣"]["when"], "trustBuyConflict")
        self.assertIn('"instBuy"', json.dumps(e3["加碼"]["when"]))
        S4, _ = B.apply_variant(S, {"_drop": ["marketWeak"]})
        self.assertNotIn("大盤逆風", [r["label"] for r in S4["playbooks"]["entry"]])
        S5, _ = B.apply_variant(S, dict(vs[0][1]))
        self.assertEqual(S5["playbooks"], v03_playbooks())
        for Sx in (S1, S2, S3, S4, S5):
            self.assertEqual(validate(Sx), [], Sx["playbooks"]["entry"])
        conf = B.BTConfig(start=self.dates[80], end=self.dates[-1], split=self.dates[120], variants=[("x", {"_drop": ["nope"]})])
        with self.assertRaises(ValueError):
            B.run(self.db, S, conf)

    def test_v04_default(self):
        """v0.4：否決只留兩條、法人看 5 日、爆量長黑移到持有面；燈號說明用 5 日法人。"""
        from twradar.rules import default_playbooks, v03_playbooks
        pb = default_playbooks()
        e = {r["label"]: r for r in pb["entry"]}
        h = {r["label"]: r for r in pb["hold"]}
        self.assertEqual(e["否決"]["when"], {"any": ["belowMa20", "marginExcess", "foreignExit"]})   # v0.6 加外資撤出
        self.assertEqual(e["投信買、外資賣"]["when"], "trustBuyConflict5d")
        txt = json.dumps(pb["entry"])
        self.assertIn("inst5dBuy", txt)
        self.assertNotIn('"instBuy"', txt)
        self.assertIn("blowoffBlack", h["出貨警訊"]["when"]["any"])
        self.assertEqual([r["label"] for r in pb["entry"]], [r["label"] for r in v03_playbooks()["entry"]])
        # 外資買、投信賣：v0.3 否決，v0.4 不否決
        S = self.st.get()
        P = {**DEFAULT_RULES, **{p["id"]: p["value"] for p in S["params"]}}
        rec = {"close": 72.7, "ma20": 71.19, "ma20Prev": 71.0, "ma5": 72.0, "vol": 31585.1, "vol5": 37317.3, "amt5": 250000,
               "foreign": 18007, "trust": -9913, "foreign5d": 20000, "trust5d": -12000, "chgPct": 1.1, "marginChg": 0}
        self.assertEqual(evaluate(rec, {"code": "2885"}, P, {**S, "playbooks": v03_playbooks()})["light"], "stop")
        sig = evaluate(rec, {"code": "2885"}, P, S)
        self.assertEqual(sig["light"], "wait")
        self.assertIn("inst5dBuy", {t["id"] for t in sig["trace"]})

    def test_trial_and_bull_variants(self):
        from twradar import backtest as B
        from twradar.rules import bull_playbooks, default_playbooks, trial_playbooks
        from twradar.settings import validate
        S = self.st.get()
        P = {**DEFAULT_RULES, **{p["id"]: p["value"] for p in S["params"]}}
        vs = dict(B.preset_variants(["trial,bullhold,bullstop,bull"], S))
        self.assertEqual(list(vs), ["加試單", "加試單＋不用大盤逆風", "多頭不因警訊減碼", "多頭放寬月線停損", "多頭不減碼＋放寬停損"])
        for over in vs.values():
            Sx, _ = B.apply_variant(S, over)
            self.assertEqual(validate(Sx), [], Sx["playbooks"])
        self.assertNotIn("大盤逆風", [r["label"] for r in B.apply_variant(S, vs["加試單＋不用大盤逆風"])[0]["playbooks"]["entry"]])
        grid = B.preset_variants(["bullstop-grid"], S)
        self.assertEqual(len(grid), 6)
        for _, over in grid:
            Sx, px = B.apply_variant(S, over)
            self.assertEqual(validate(Sx), [])
        self.assertEqual(B.apply_variant(S, grid[0][1])[1], {"breakMaBullPct": 2})
        stop = next(r for r in grid[-1][1]["_playbooks"]["hold"] if r["label"] == "停損")["when"]["any"]
        self.assertIn({"all": ["belowMa20", "instNetSell"]}, stop)
        self.assertNotIn("breakMa20Hard", stop)
        self.assertEqual(S["playbooks"], default_playbooks())
        # 試單：月線還在下彎（上車不成立），但帶量紅 K 站上均線、法人 5 日買超、乖離小
        rec = {"close": 32.3, "open": 31.0, "candle": 1, "chgPct": 4.0, "vol": 300, "vol5": 100, "ma5": 31.2, "ma20": 31.9,
               "ma20Prev": 32.1, "pbLowMinPct": -15, "pbCloseMinPct": -15, "foreign": 2100, "trust": 0, "foreign5d": 2500,
               "trust5d": 0, "marginChg": 10, "instTurn": True, "mktClose": 100, "mktMa20": 99, "mktMa20Prev": 98}
        self.assertEqual(evaluate(rec, {"code": "6108"}, P, S)["light"], "wait")
        St = {**S, "playbooks": trial_playbooks()}
        e = evaluate(rec, {"code": "6108"}, P, St)
        self.assertEqual((e["light"], e["rule"], e["lightLabel"]), ("go", "試單", "試單訊號"))
        self.assertEqual(evaluate({**rec, "close": 41.0, "ma5": 35.62}, {"code": "6108"}, P, St)["light"], "wait")   # 追高：不試單
        # 多頭放寬停損：跌破下彎月線 2%（> 1.5%、< 3%）
        hold = {"code": "X", "holding": True, "cost": 100.0}
        r2 = {"close": 98.0, "ma20": 100.0, "ma20Prev": 100.5, "ma5": 99.0, "vol": 100, "vol5": 100, "instNet": -50,
              "mktClose": 100, "mktMa20": 99, "mktMa20Prev": 98}
        from twradar.rules import v04_playbooks
        Sb, S = S, {**S, "playbooks": v04_playbooks()}   # 預設（v0.5 起）就是多頭放寬停損
        from twradar.rules import quiet_ma_playbooks
        self.assertEqual(Sb["playbooks"]["hold"], quiet_ma_playbooks(bull_playbooks(stop=True))["hold"])   # v0.8 另加量縮不停損
        self.assertEqual(evaluate(r2, hold, P, S)["hold"]["light"], "exit")
        self.assertEqual(evaluate(r2, hold, P, Sb)["hold"]["light"], "keep")
        self.assertEqual(evaluate({**r2, "close": 96.5}, hold, P, Sb)["hold"]["light"], "exit")            # 超過 3%
        self.assertEqual(evaluate({**r2, "mktClose": 97, "mktMa20Prev": 99.5}, hold, P, Sb)["hold"]["light"], "exit")  # 大盤不是多頭
        nomkt = {k: v for k, v in r2.items() if not k.startswith("mkt")}
        self.assertEqual(evaluate(nomkt, hold, P, Sb)["hold"]["light"], "exit")   # 大盤資料不足：照一般規則停損
        # 多頭不因警訊減碼：爆量長黑
        r3 = {"close": 120.0, "ma20": 110.0, "ma20Prev": 109.0, "ma5": 121.0, "chgPct": -4.0, "vol": 300, "vol5": 100,
              "mktClose": 100, "mktMa20": 99, "mktMa20Prev": 98}
        Sh = {**S, "playbooks": bull_playbooks(hold=True)}
        self.assertEqual(evaluate(r3, hold, P, S)["hold"]["light"], "reduce")
        self.assertEqual(evaluate(r3, hold, P, Sh)["hold"]["light"], "keep")
        self.assertEqual(evaluate({**r3, "mktClose": 97, "mktMa20Prev": 99.5}, hold, P, Sh)["hold"]["light"], "reduce")

    def test_base_settled(self):
        """起漲前籌碼沉澱：橫盤、融資低檔且近 20 日未增加；對照組可用、試單另外要求沉澱。"""
        from twradar import backtest as B
        from twradar.settings import validate
        S = self.st.get()
        P = {**DEFAULT_RULES, **{p["id"]: p["value"] for p in S["params"]}}
        ok = {"baseRangePct": 18.0, "marginPos60": 20.0, "marginChg20Pct": -3.0}
        from twradar.conditions import BUILTIN, Ctx, FAIL, NA, PASS
        f = BUILTIN["baseSettled"].fn
        st = lambda rec: f(Ctx(rec, {"code": "X"}, P)).state   # noqa: E731
        self.assertEqual(st(ok), PASS)
        self.assertEqual(st({**ok, "baseRangePct": 40.0}), FAIL)
        self.assertEqual(st({**ok, "marginPos60": 80.0}), FAIL)
        self.assertEqual(st({**ok, "marginChg20Pct": 5.0}), FAIL)
        self.assertEqual(st({"baseRangePct": 18.0}), PASS)            # 無融資資料：只看橫盤
        self.assertEqual(st({}), NA)
        self.assertIn("融資近 20 日增加", f(Ctx({**ok, "marginChg20Pct": 5.0}, {"code": "X"}, P)).need)
        vs = dict(B.preset_variants(["settled"], S))
        self.assertEqual(list(vs), ["加試單", "加試單（須籌碼沉澱）", "上車須籌碼沉澱"])
        for over in vs.values():
            self.assertEqual(validate(B.apply_variant(S, over)[0]), [])
        trial = next(r for r in vs["加試單（須籌碼沉澱）"]["_playbooks"]["entry"] if r["label"] == "試單")
        self.assertIn("baseSettled", trial["when"]["all"])
        car = next(r for r in vs["上車須籌碼沉澱"]["_playbooks"]["entry"] if r["label"] == "上車")
        self.assertIn("baseSettled", car["when"]["all"])
        # 指標：股票池的紀錄有整理區間與融資 20 日變化
        from twradar.backtest import History
        rec = History(self.db, ["2330"], self.dates[-1]).rec("2330", self.dates[100], P)
        self.assertIn("baseRangePct", rec)
        self.assertIn("marginChg20Pct", rec)

    def test_scan_live_tracking(self):
        """全市場清單上線後追蹤：記錄股票池與名次、回填報酬（定義同回溯）、摘要。"""
        from twradar import scan as SC
        from twradar import scantrack as T
        from twradar.backtest import History
        cfg = SC.ScanConfig(top=2, min_value=0)
        ds = self.dates[100:125]
        try:
            self.assertEqual(T.summary(self.db)["days"], 0)
            for d in ds:
                T.record(self.db, d, cfg)
            r = self.db.one("SELECT * FROM scan_track WHERE date=? AND code='2330'", (self.dates[119],))
            self.assertEqual(r["trend"], 1)
            self.assertEqual(json.loads(r["ranks"])["相對強度"], 1)
            self.assertIsNone(r["f5"])                       # 記錄時不知道未來
            self.assertGreater(T.update_forward(self.db, self.dates[-1]), 0)
            r = self.db.one("SELECT * FROM scan_track WHERE date=? AND code='2330'", (self.dates[119],))
            self.assertAlmostEqual(r["f5"], History(self.db, ["2330"], self.dates[-1]).fwd("2330", self.dates[119])[5], 3)
            s = T.refresh(self.db)
            self.assertEqual((s["since"], s["days"]), (ds[0], len(ds)))
            self.assertGreater(s["methods"]["相對強度"]["全市場"]["f5"]["days"], 0)
            self.assertEqual(T.cached(self.db)["days"], len(ds))
            T.record(self.db, ds[0], cfg)                   # 重跑同一天：覆蓋、不重複
            self.assertEqual(self.db.one("SELECT COUNT(DISTINCT date) AS n FROM scan_track")["n"], len(ds))
        finally:
            with self.db.tx() as c:
                c.execute("DELETE FROM scan_track")
            self.db.set_setting("scanTracking", None)

    def test_holders_in_backtest_and_backfill_cli(self):
        """集保歷史：回補指令可中斷續抓；回溯紀錄只用判定日之前公布的週別；籌碼集中條件。"""
        from types import SimpleNamespace
        from twradar import backtest as B
        from twradar.analysis import DEFAULT_RULES as DR
        from twradar.cli import run_holders_history
        from twradar.dates import to_date
        from twradar.providers import tdcc_history as H
        wk = [d for d in self.dates if to_date(d).weekday() == 4][-6:][::-1]     # 最近 6 個週五，新到舊
        people = {w: 1000 - 10 * (5 - k) for k, w in enumerate(wk)}               # 越近越少
        calls = []

        class FakeSession:
            def __init__(self, *a, **k):
                pass

            def start(self):
                return wk

            def query(self, code, w):
                calls.append((code, w))
                if code == "9999":
                    return None
                html = _tdcc_page("t", wk, _tdcc_table(people[w], 40 + (5 - wk.index(w))))
                return H.parse(html, code, w)
        old, old_home = H.Session, os.environ.get("TWRADAR_HOME")
        H.Session = FakeSession
        os.environ["TWRADAR_HOME"] = self.cfg.home      # 指令會依 TWRADAR_HOME 開資料庫
        try:
            with self.db.tx() as c:
                c.execute("DELETE FROM holders")
            args = SimpleNamespace(codes="2330,9999", weeks=0, interval=0)
            self.assertEqual(run_holders_history(self.cfg, args), 0)
            self.assertEqual(len(calls), 12)
            calls.clear()
            run_holders_history(self.cfg, args)                 # 再跑一次：已抓過的不重抓（查無資料的會再試）
            self.assertEqual([c for c, _ in calls], ["9999"] * 6)
        finally:
            H.Session = old
            if old_home is None:
                os.environ.pop("TWRADAR_HOME", None)
            else:
                os.environ["TWRADAR_HOME"] = old_home
        P = {**DR, **{p["id"]: p["value"] for p in self.st.get()["params"]}, "whaleLots": 1000, "whaleAmount": 0}
        h = B.History(self.db, ["2330"], self.dates[-1])
        on_friday = h.rec("2330", wk[0], P)
        self.assertEqual(on_friday["holdersDate"], wk[1])          # 週五當天還看不到當週資料
        after = h.rec("2330", self.dates[-1], P) if self.dates[-1] > wk[0] else on_friday
        self.assertEqual(after["holdersDate"], wk[0] if self.dates[-1] > wk[0] else wk[1])
        self.assertGreaterEqual(after["whaleUpWeeks"], 4)
        self.assertGreaterEqual(after["holdersDownWeeks"], 4)
        from twradar.conditions import BUILTIN, Ctx, PASS
        self.assertEqual(BUILTIN["chipsGathering"].fn(Ctx(after, {"code": "2330"}, P)).state, PASS)
        vs = dict(B.preset_variants(["tdcc"], self.st.get()))
        self.assertEqual(list(vs)[1:], ["加試單（須籌碼集中）", "上車須籌碼集中", "上車須大戶連升（不看股東人數）"])
        with self.db.tx() as c:
            c.execute("DELETE FROM holders WHERE src='TDCC 查詢'")

    def test_condition_study(self):
        from twradar import backtest as B
        conf = B.BTConfig(start=self.dates[70], end=self.dates[-1], split=self.dates[110], study=True)
        cs = B.run(self.db, self.st.get(), conf)["results"][0]["conditions"]
        self.assertIn("trendUp", cs)
        cell = cs["trendUp"]["全部"]["全期"]
        self.assertTrue(cell["pass"]["f5"]["n"] + cell["fail"]["f5"]["n"] > 0)
        # 趨勢股母體裡 trendUp 一定成立
        self.assertEqual(cs["trendUp"]["趨勢股"]["全期"]["fail"]["f5"].get("n", 0), 0)
        self.assertNotIn("stopLoss", cs)

    def test_scan(self):
        """全市場掃描：強勢股排前面；報酬定義與回溯相同；驗證結構完整。"""
        from twradar import scan as SC
        from twradar.backtest import History
        cfg = SC.ScanConfig(top=2, min_value=0)
        data, taiex, trading = SC.load(self.db, self.dates[-1])
        d = self.dates[119]                      # 2330 正在上漲
        sc = SC.screen(data, taiex, trading, d, cfg)
        self.assertIn("2330", sc["trend"])
        self.assertEqual(sc["rank"]["相對強度"][0], "2330")
        h = History(self.db, ["2330"], self.dates[-1])
        fw = data["2330"].fwd(data["2330"].pos[d])
        for k, v in h.fwd("2330", d).items():
            self.assertAlmostEqual(fw[k], v, 4)
        d2 = self.dates[-1]                      # 跌破月線：不在趨勢股
        self.assertNotIn("2330", SC.screen(data, taiex, trading, d2, cfg)["trend"])
        st = SC.study(self.db, self.dates[70:], self.dates[110], cfg)
        self.assertEqual(set(st["methods"]), set(SC.METHODS))
        self.assertIn("f10", st["methods"]["綜合"]["趨勢股"]["樣本內"])
        # 當日轉弱：把 2330 當天改成爆量長黑 → 標示，且「排除轉弱」的排序拿掉它
        i = data["2330"].pos[d]
        self.assertEqual(sc["rows"]["2330"]["weak"], "")
        data["2330"].chg[i], data["2330"].volR[i] = -6.3, 2.0
        sc2 = SC.screen(data, taiex, trading, d, cfg)
        self.assertEqual(sc2["rows"]["2330"]["weak"], "爆量長黑")
        self.assertNotIn("2330", sc2["rank"]["法人＋排除轉弱"])
        if "2330" in sc["rank"]["法人"]:
            self.assertIn("2330", sc2["rank"]["法人"])
        data["2330"].chg[i], data["2330"].black[i], data["2330"].shadow[i] = -1.0, True, 70.0
        self.assertEqual(SC.screen(data, taiex, trading, d, cfg)["rows"]["2330"]["weak"], "爆量長上影")
        data["2330"].volR[i] = 1.0
        self.assertEqual(SC.screen(data, taiex, trading, d, cfg)["rows"]["2330"]["weak"], "")
        snap = SC.snapshot(self.db, d, cfg)
        self.assertEqual(set(snap["methods"]), set(SC.METHODS))
        self.assertEqual((snap["regime"], SC.DEFAULT_METHOD), ("多頭", "法人"))
        from twradar.server import App
        app = App(self.cfg, self.db, self.st, start_background=False)
        # 不在觀察清單的股票也能看走勢與籌碼，並附雷達判定
        saved = self.st.get()["watchlist"]
        self.st.update(lambda x: x.__setitem__("watchlist", [w for w in x["watchlist"] if w["code"] != "2454"]))
        try:
            info = app.stock_info("2454")
            self.assertEqual((info["name"], info["market"], info["inWatchlist"]), ("聯發科", "TWSE", False))
            self.assertIn(info["signal"]["light"], ("go", "wait", "stop", "na"))
            self.assertIsNone(info["signal"]["hold"])
            hist = app.history("2454", 60)
            self.assertEqual(len(hist), 60)
            self.assertTrue(any(r["foreign"] is not None for r in hist))
            self.assertTrue(app.stock_info("2330")["inWatchlist"])
            self.assertIsNone(app.stock_info("9999")["signal"])
        finally:
            self.st.update(lambda x: x.__setitem__("watchlist", saved))
        api = app.scan(d)
        self.assertIn("inWatchlist", api["methods"]["相對強度"]["rows"][0])
        self.assertIs(app._scan_cache[d], app._scan_cache[d])
        self.assertEqual(api["defaultMethod"], "法人")
        r = SC.latest(self.db, d, "相對強度", cfg)
        self.assertEqual(r["rows"][0]["code"], "2330")
        with self.assertRaises(ValueError):
            SC.latest(self.db, d, "亂來", cfg)

    def test_grid_validation(self):
        from twradar import backtest as B
        self.assertEqual(len(B.parse_grid(["a=1,2", "b=3,4"])), 5)
        with self.assertRaises(ValueError):
            B.parse_grid(["a=" + ",".join(map(str, range(61)))])
        conf = B.BTConfig(start=self.dates[80], end=self.dates[-1], split=self.dates[120],
                          variants=[("x", {"noSuchParam": 5})])
        with self.assertRaises(ValueError):
            B.run(self.db, self.st.get(), conf)
        # 指標參數（回測天數）可以當對照組：另用一份指標快取重算
        conf = B.BTConfig(start=self.dates[80], end=self.dates[-1], split=self.dates[120],
                          variants=[("目前", {}), ("近 3 日", {"pullbackDays": 3}), ("目前2", {})])
        res = B.run(self.db, self.st.get(), conf)
        self.assertEqual([r["name"] for r in res["results"]], ["目前", "近 3 日", "目前2"])
        self.assertEqual(res["results"][0]["trades"], res["results"][2]["trades"])
        # 對照組可以指定不上車的股票組
        tags = sorted({tuple(t["tags"]) for t in B.run(self.db, self.st.get(), B.BTConfig(
            start=self.dates[80], end=self.dates[-1], split=self.dates[120]))["results"][0].get("tradeList", [])})
        conf = B.BTConfig(start=self.dates[80], end=self.dates[-1], split=self.dates[120],
                          variants=[("目前", {}), ("全不上", {"_skipTags": tags or [("x",)]})])
        res = B.run(self.db, self.st.get(), conf)
        self.assertGreater(res["results"][0]["trades"]["全期"]["n"], 0)
        self.assertEqual(res["results"][1]["trades"]["全期"]["n"], 0)
        self.assertTrue(B.preset_variants(["midcap"], {}))
        # 排序方式、股票組上限、健檢、敏感度的對照組都能跑
        for name in ("rank", "review", "sens", "giveback"):
            self.assertTrue(B.preset_variants([name], {}))
        vs = [("目前", {})] + B.preset_variants(["rank"], {}) + B.preset_variants(["review"], {})[:1]
        conf = B.BTConfig(start=self.dates[80], end=self.dates[-1], split=self.dates[120], variants=vs)
        res2 = B.run(self.db, self.st.get(), conf)
        self.assertEqual(len(res2["results"]), len(vs))
        # 排序與上限不改買賣訊號，只改投資組合挑哪些
        self.assertEqual(res2["results"][0]["trades"], res2["results"][1]["trades"])
        self.assertEqual(res2["results"][0]["trades"], res2["results"][3]["trades"])
        from twradar import compare
        txt = compare.render(json.loads(B.to_json(res)))
        self.assertIn("全不上", txt)
        self.assertIn("20 份挑最強", txt)

    def test_not_enough_data(self):
        import contextlib
        from types import SimpleNamespace
        from twradar.cli import run_backtest
        cfg, _, _ = setup_env({})
        os.environ["TWRADAR_HOME"] = cfg.home
        try:
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                code = run_backtest(cfg, SimpleNamespace(start=None, end=None, split=None, universe="auto", grid=[], compare=[],
                                                         no_study=True, no_scan=True, max_adds=2, out=None))
        finally:
            os.environ["TWRADAR_HOME"] = TMP
        self.assertEqual(code, 1)
        self.assertIn("backfill", buf.getvalue())



class TrackingSummaryTests(unittest.TestCase):
    """模型追蹤摘要：近期上車超額報酬明顯低於過去 → 偏離。"""

    def _db(self, n_days, recent):
        from twradar.db import DB
        db = DB(Path(tempfile.mkdtemp()) / "t.sqlite3")
        rows = []
        for i, d in enumerate(weekdays(n_days)):
            base = recent if i >= n_days - 20 else 1.0
            noise = 0.3 * ((i % 3) - 1)
            for j in range(4):
                f = base + noise + (j - 1.5) * 0.2
                rows.append((d, f"G{j}", "大型", "大型", "上車", "", "v1", f, f, f))
            for j in range(6):
                rows.append((d, f"W{j}", "大型", "大型", "觀察", "", "v1", 0.0, 0.0, 0.0))
        with db.tx() as c:
            c.executemany("INSERT INTO track VALUES(?,?,?,?,?,?,?,?,?,?)", rows)
        return db

    def test_status(self):
        from twradar import tracking
        self.assertEqual(tracking.summary(self._db(70, 1.0))["status"], "正常")
        s = tracking.summary(self._db(70, -3.0))
        self.assertEqual(s["status"], "偏離")
        self.assertLess(s["kinds"]["上車"]["recent"]["f5"]["excess"], 0)
        self.assertEqual(s["kinds"]["上車"]["recent"]["f5"]["days"], 20)
        self.assertEqual(tracking.summary(self._db(30, 1.0))["status"], "累積中")
        self.assertEqual(tracking.summary(self._db(5, 1.0))["status"], "樣本不足")
        from twradar.db import DB
        self.assertEqual(tracking.summary(DB(Path(tempfile.mkdtemp()) / "e.sqlite3"))["status"], "未啟用")


class AlertsTests(unittest.TestCase):
    """注意股、處置股：用 2026/11 實際回應的格式。"""
    TWSE_PUNISH = {"stat": "OK", "title": "公布處置有價證券資訊 (115/11/16 至 115/11/17)",
                   "fields": ["編號", "公布日期", "證券代號", "證券名稱", "累計", "處置條件", "處置起迄時間", "處置措施", "處置內容", "備註"],
                   "data": [[1, "115/11/10", "2455", "全新", 1, "最近十個營業日已有六次", "115/11/11～115/11/17", "第一次處置",
                             "１處置原因：…\n３處置措施：\nａ以人工管制之撮合終端機執行撮合作業（約每二分鐘撮合一次）。", ""]]}
    TWSE_NOTICE = {"stat": "OK", "title": "公布注意有價證券資訊",
                   "fields": ["編號", "證券代號", "證券名稱", "累計次數", "注意交易資訊", "日期", "收盤價", "本益比"],
                   "data": [[1, "6108", "競國", "3", "最近六個營業日累積之最後成交價漲幅達 52%（第一款）", "115.11.13", "41.00", "20.1"],
                            [2, "030039", "騰輝電群益65購02", "1", "最近六個營業日累積收盤價漲幅達34.58%﹝第一款﹞。", "115.11.13", "8.00", "-----"]]}
    TPEX_DISP = {"tables": [{"title": "上櫃處置有價證券",
                             "fields": ["編號", "公布日期", "證券代號", "證券名稱", "累計", "處置起訖時間", "處置原因", "處置措施", "處置內容",
                                        "收    ", "本益比", " "],
                             "data": [[1, "115/11/13", "", "                ", "", "", "", "", "本日無處置資料", "", "", ""],
                                      [3, "115/11/11", "6425", "易發(../../mainboard/listed/company-detail.html?code=6425)", 1,
                                       "115/11/12~115/11/18", "連續3個營業日", "第一次處置",
                                       "* 處置內容：<br>以人工管制之撮合終端機執行撮合作業（約每五分鐘撮合一次）", "80.00", "", ""]]}]}
    TPEX_ATT = {"tables": [{"title": "上櫃公布注意有價證券",
                            "fields": ["編號", "證券代號", "證券名稱", "累計", "注意交易資訊", "公告日期", "收盤價", "本益比", "link"],
                            "data": [[1, "1815", "富喬", 28, "最近六個營業日之當日沖銷成交量占總成交量比率達68.21%（第十三款)",
                                      "115/11/13", "142.00", "34.63", "../../x"]]}]}

    def test_parse(self):
        from twradar.providers import alerts as A
        p = A.parse_twse_punish(self.TWSE_PUNISH)
        self.assertEqual([(r["date"], r["code"], r["start"], r["end"], r["measure"]) for r in p],
                         [("20261110", "2455", "20261111", "20261117", "每二分鐘撮合")])
        self.assertIn("最近十個營業日已有六次", p[0]["reason"])
        n = A.parse_twse_notice(self.TWSE_NOTICE)
        self.assertEqual((n[0]["code"], n[0]["date"], n[0]["count"], n[0]["kind"]), ("6108", "20261113", 3, "注意"))
        self.assertEqual(len(n), 2)
        with self.assertRaises(FetchError):   # 日期全部讀不出來：當成格式改版，不要默默變成 0 筆
            A.parse_twse_notice({**self.TWSE_NOTICE, "data": [[1, "6108", "競國", "3", "x", "2026年11月13日", "41", ""]]})
        d = A.parse_tpex_disposal(self.TPEX_DISP)
        self.assertEqual([(r["code"], r["name"], r["start"], r["end"], r["measure"], r["market"]) for r in d],
                         [("6425", "易發", "20261112", "20261118", "每五分鐘撮合", "TPEx")])
        a = A.parse_tpex_attention(self.TPEX_ATT)
        self.assertEqual((a[0]["code"], a[0]["count"], a[0]["date"]), ("1815", 28, "20261113"))
        self.assertEqual(A.parse_twse_notice({"stat": "OK", "fields": self.TWSE_NOTICE["fields"], "data": []}), [])
        with self.assertRaises(FetchError):
            A.parse_twse_notice({"stat": "很抱歉，沒有符合條件的資料!"})
        with self.assertRaises(FetchError):
            A.parse_twse_punish({"stat": "OK", "fields": ["亂"], "data": []})

    def test_fetch_store_and_query(self):
        from twradar.db import DB
        from twradar.providers.alerts import Alerts

        class T:
            def __init__(s, parent):
                s.p, s.urls = parent, []

            def get_json(s, url, retries=1):
                s.urls.append(url)
                if "notice" in url:
                    return s.p.TWSE_NOTICE
                if "punish" in url:
                    return s.p.TWSE_PUNISH
                if "attention" in url:
                    raise FetchError("http", "boom")
                return s.p.TPEX_DISP
        t = T(self)
        rows, errs = Alerts(t).fetch("20261004", "20261113")
        self.assertEqual(len(rows), 4)
        self.assertEqual(len(errs), 1)
        self.assertIn("startDate=20261004&endDate=20261113&querytype=1", t.urls[0])
        self.assertIn("startDate=2026/10/04&endDate=2026/11/13", t.urls[2])
        db = DB(Path(tempfile.mkdtemp()) / "a.sqlite3")
        with db.tx() as c:
            c.executemany("INSERT INTO market(date, taiex) VALUES(?, 1)", [(d,) for d in ("20261110", "20261111", "20261112", "20261113")])
        db.put_alerts(rows)
        db.put_alerts(rows)   # 重複寫入不重複
        a = db.alerts_for(None, "20261113")
        self.assertEqual(a["2455"]["disposal"]["end"], "20261117")
        self.assertEqual(a["6425"]["disposal"]["measure"], "每五分鐘撮合")
        self.assertEqual((a["6108"]["notices10"], a["6108"]["notice"]["count"], a["6108"]["name"]), (1, 3, "競國"))
        self.assertEqual(a["6425"]["name"], "易發")
        self.assertNotIn("disposal", db.alerts_for(None, "20261120").get("2455", {}))
        self.assertEqual(set(db.alerts_for(["6108"], "20261113")), {"6108"})
        self.assertEqual(db.alerts_for([], "20261113"), {})


def _tdcc_page(token, weeks, table=None):
    opts = "".join(f'<option value="{w}">{w}</option>' for w in weeks)
    return (f'<form><input type="hidden" name="SYNCHRONIZER_TOKEN" value="{token}"><input type="hidden" name="SYNCHRONIZER_URI" '
            f'value="/portal/zh/smWeb/qryStock"><input name="method" value="submit"><input name="firDate" value="{weeks[0]}">'
            f'<select name="scaDate">{opts}</select><input name="sqlMethod" value="StockName"><input name="stockNo" value="">'
            f'<input name="stockName" value=""></form><table><tr><td>資料日期</td><td>{" ".join(weeks)}</td></tr>{table or ""}</table>')


def _tdcc_table(people17=1000, whale_pct=50.0, new_format=True):
    rows = "".join(f"<tr><td>{i}</td><td>{i}-{i + 1}</td><td>{100 + i:,}</td><td>{1000 * i:,}</td>"
                   f"<td>{(whale_pct if i == 15 else 1.0):.2f}</td></tr>" for i in range(1, 16))
    if new_format:
        rows += "<tr><td>16</td><td>差異數調整（說明4）</td><td></td><td>-20,000</td><td>-0.00</td></tr>"
        rows += f"<tr><td>17</td><td>合　計</td><td>{people17:,}</td><td>9,999,999</td><td>100.00</td></tr>"
    else:
        rows += f"<tr><td>16</td><td>合 計</td><td>{people17:,}</td><td>9,999,999</td><td>100.00</td></tr>"
    return rows


class AlphaTests(unittest.TestCase):
    """報酬拆解：已知 α、β 的合成資料要能還原；純 β 組合的 α≈0。"""

    def _series(self, n=500, beta=0.6, alpha_daily=0.0004, noise=0.003, seed=3):
        import random
        rnd = random.Random(seed)
        days = [f"D{i:04d}" for i in range(n)]
        xb = [rnd.gauss(0.0005, 0.012) for _ in range(n)]
        b, s = [(days[0], 1.0)], [(days[0], 1.0)]
        for i in range(1, n):
            b.append((days[i], b[-1][1] * (1 + xb[i])))
            s.append((days[i], s[-1][1] * (1 + alpha_daily + beta * xb[i] + rnd.gauss(0, noise))))
        return s, b, days

    def test_recovers_alpha_beta(self):
        from twradar.alpha import decompose, render
        s, b, days = self._series()
        d = decompose(s, b, split=days[330])
        self.assertAlmostEqual(d["全期"]["beta"], 0.6, delta=0.03)
        self.assertAlmostEqual(d["全期"]["alphaAnnPct"], 0.0004 * 252 * 100, delta=4)
        self.assertGreater(d["全期"]["tAlpha"], 2)
        self.assertIn("樣本外", d)
        self.assertIn("滾動", d)
        self.assertTrue(any("β" in line for line in render("x", d)))

    def test_pure_beta_has_no_alpha(self):
        from twradar.alpha import decompose
        s, b, _ = self._series(alpha_daily=0.0, noise=0.0)
        d = decompose(s, b)["全期"]
        self.assertAlmostEqual(d["beta"], 0.6, places=3)
        self.assertAlmostEqual(d["alphaAnnPct"], 0.0, delta=0.05)
        self.assertAlmostEqual(d["betaMatchedPct"], d["totalPct"], delta=0.5)

    def test_two_factor(self):
        """策略其實只是持有「股票池等權」：兩因子之後 α≈0；只對 0050 時看起來有 α。"""
        import random
        from twradar.alpha import decompose
        rnd = random.Random(5)
        n = 500
        days = [f"D{i:04d}" for i in range(n)]
        m = [rnd.gauss(0.0004, 0.012) for _ in range(n)]
        eq = [0.8 * x + 0.0008 + rnd.gauss(0, 0.006) for x in m]          # 等權：小型股溢酬
        b, s = [(days[0], 1.0)], [(days[0], 1.0)]
        for i in range(1, n):
            b.append((days[i], b[-1][1] * (1 + m[i])))
            s.append((days[i], s[-1][1] * (1 + 0.5 * eq[i] + rnd.gauss(0, 0.002))))
        d = decompose(s, b, extra={"等權": {days[i]: eq[i] for i in range(1, n)}})["全期"]
        self.assertGreater(d["alphaAnnPct"], 3)                        # 只看 0050：誤以為有 α
        mm = d["multi"]
        self.assertAlmostEqual(mm["betas"]["等權"], 0.5, delta=0.05)
        self.assertLess(abs(mm["alphaAnnPct"]), 2.5)                   # 兩因子：α 消失
        self.assertLess(abs(mm["tAlpha"]), 2)

    def test_short_series(self):
        from twradar.alpha import decompose
        s, b, _ = self._series(n=10)
        self.assertNotIn("beta", decompose(s, b)["全期"])


class SizingTests(unittest.TestCase):
    """部位大小（風險部位）與熔斷。"""

    def _hist(self, paths):
        from types import SimpleNamespace
        adj = {c: {d: {"open": p, "high": p * (1 + hl), "low": p * (1 - hl), "close": p} for d, p, hl in rows}
               for c, rows in paths.items()}
        return SimpleNamespace(adj=adj, qd={c: sorted(a) for c, a in adj.items()})

    def test_stop_distance(self):
        from twradar.backtest import stop_distance
        days = [f"2026{1 + i // 28:02d}{1 + i % 28:02d}" for i in range(30)]
        h = self._hist({"A": [(d, 100, 0.01) for d in days], "B": [(d, 100, 0.10) for d in days]})
        self.assertEqual(stop_distance(h, "A", days[25]), 4.0)     # 真實波幅 2% × 2
        self.assertEqual(stop_distance(h, "B", days[25]), 10.0)    # 上限 10%
        self.assertIsNone(stop_distance(h, "A", days[5]))

    def test_breaker_and_risk_sizing(self):
        from twradar.backtest import portfolio
        days = [f"2026{1 + i // 28:02d}{1 + i % 28:02d}" for i in range(60)]
        # A 第 25 天買進後跌 40%（組合回落）；B 第 40 天有訊號，熔斷時不該買
        a = [(d, 100 if i < 26 else 60, 0.01) for i, d in enumerate(days)]
        b = [(d, 50, 0.01) for d in days]
        h = self._hist({"A": a, "B": b})
        trades = [{"code": "A", "entry": days[25], "exit": days[59], "reason": "期末未平倉", "score": 1},
                  {"code": "B", "entry": days[40], "exit": days[59], "reason": "期末未平倉", "score": 1}]
        on = portfolio(trades, h, days, days[30], 2, 0, 0, rank=True, breaker=True)
        off = portfolio(trades, h, days, days[30], 2, 0, 0, rank=True)
        self.assertEqual(off["taken"], 2)
        self.assertEqual(on["taken"], 1)
        self.assertEqual(on["haltedSkips"], 1)
        self.assertGreater(on["haltDays"], 0)
        # 風險部位：真實波幅 2% → 停損距離 4% → 每筆 0.8%／4%＝20% 資產（低於 1.5 × 50%）
        r = portfolio(trades[:1], h, days, days[30], 2, 0, 0, rank=True, sizing="risk")
        e = portfolio(trades[:1], h, days, days[30], 2, 0, 0, rank=True)
        self.assertAlmostEqual(r["total"], -0.4 * 20, places=1)
        self.assertAlmostEqual(e["total"], -0.4 * 50, places=1)


class CliHelpTests(unittest.TestCase):
    def test_help_strings_format(self):
        """Python 3.14 起 argparse 新增參數時就會檢查說明文字；單獨的 % 會讓整個程式（含服務）啟動失敗。"""
        import argparse
        from unittest import mock
        from twradar import cli
        orig = argparse._ActionsContainer.add_argument

        def chk(self, *a, **k):
            act = orig(self, *a, **k)
            if act.help:
                self._get_formatter()._expand_help(act)
            return act
        with mock.patch.object(argparse._ActionsContainer, "add_argument", chk), \
                mock.patch("sys.argv", ["twradar", "version"]), mock.patch("sys.stdout"):
            try:
                cli.main()
            except SystemExit:
                pass


class RankCapTests(unittest.TestCase):
    def test_replace_cond(self):
        from twradar.rules import default_playbooks, replace_cond
        pb = replace_cond(default_playbooks(), "notVolQuiet", {"any": ["notVolQuiet", "ma20Down"]})
        txt = json.dumps(pb, ensure_ascii=False)
        self.assertIn('"ma20Down"', txt)
        self.assertEqual(txt.count('"ma20Down"'), json.dumps(default_playbooks()).count('"notVolQuiet"'))

    def test_group_cap(self):
        from twradar import backtest as B

        class H:
            adj = {c: {d: {"open": 10, "close": 10} for d in ("20260105", "20260106", "20260107")} for c in ("A", "B", "C", "D")}
        tr = [{"code": c, "entry": "20260105", "exit": "20260107", "reason": "停損", "tags": [g], "score": sc}
              for c, g, sc in (("A", "中型", 4), ("B", "中型", 3), ("C", "中型", 2), ("D", "大型", 1))]
        full = B.portfolio(tr, H, ["20260105", "20260106", "20260107"], "20260106", 4, 0, 0, rank=True)
        capped = B.portfolio(tr, H, ["20260105", "20260106", "20260107"], "20260106", 4, 0, 0, rank=True, group_cap=(("中型", 0.5),))
        self.assertEqual(full["taken"], 4)
        self.assertEqual(capped["taken"], 3)   # 中型最多 2 檔，第 3 檔中型被跳過、大型照買


class TickflowTests(unittest.TestCase):
    """永豐逐筆成交：彙總、收集（跳過已有、流量用完就停、限速）、不下單。"""

    class FakeApi:
        def __init__(self, data, empty_after=None):
            self.data, self.calls, self.empty_after = data, [], empty_after
            self.contracts = types.SimpleNamespace(get=lambda code: None if code == "9999" else types.SimpleNamespace(code=code))

        def ticks(self, contract, date):
            self.assertDate(date)
            date = date.replace("-", "")
            self.calls.append((contract.code, date))
            if self.empty_after is not None and len(self.calls) > self.empty_after:
                return types.SimpleNamespace(close=[], volume=[], tick_type=[])
            return types.SimpleNamespace(**self.data.get((contract.code, date), {"close": [], "volume": [], "tick_type": []}))

        def logout(self):
            pass

        @staticmethod
        def assertDate(date):
            assert len(date) == 10 and date[4] == "-" and date[7] == "-", date   # shioaji 要 YYYY-MM-DD

    def setUp(self):
        from twradar.db import DB
        self.db = DB(Path(tempfile.mkdtemp()) / "t.sqlite3")
        with self.db.tx() as c:
            for code in ("1101", "2330", "9999"):
                for d in ("20261120", "20261123", "20261124"):
                    c.execute("INSERT INTO quotes(date, code, market, close, volume) VALUES(?,?,?,?,?)", (d, code, "TWSE", 100, 5000))

    def test_trade_pairs_priority(self):
        from twradar import tickflow
        days = ["20261116", "20261117", "20261118", "20261119", "20261120", "20261123", "20261124", "20261125"]
        with self.db.tx() as c:
            for d in days:
                c.execute("INSERT INTO market(date, taiex) VALUES(?,?)", (d, 20000))
        root = Path(tempfile.mkdtemp())
        (root / "20261126-000000").mkdir()
        f = root / "20261126-000000" / "trades.csv"
        f.write_text("代號,買進日,出場日\n2330,20261124,20261125\n1101,20261118,20261120\n", encoding="utf-8-sig")
        self.assertEqual(tickflow.latest_trades_csv(root), f)
        tp = tickflow.trade_pairs(self.db, f, before=2, after=1)
        # 新的交易先：2330 買進日前 2 個交易日（含訊號日）＋買進日；1101 同理
        self.assertEqual(tp, [("2330", "20261120"), ("2330", "20261123"), ("2330", "20261124"),
                              ("1101", "20261116"), ("1101", "20261117"), ("1101", "20261118")])
        self.assertEqual(tickflow.trade_pairs(self.db, f, start="20261117", end="20261123", before=2, after=1),
                         [("2330", "20261120"), ("2330", "20261123"), ("1101", "20261117"), ("1101", "20261118")])
        self.assertEqual(tickflow.prioritize(tp[:2], [("9999", "20261125"), ("2330", "20261120")]),
                         [("2330", "20261120"), ("2330", "20261123"), ("9999", "20261125")])
        self.assertIsNone(tickflow.latest_trades_csv(root / "none"))

    def test_aggregate(self):
        from twradar.providers.sinopac import aggregate
        a = aggregate({"close": [100, 100, 101, 50, 100], "volume": [5, 10, 60, 200, 0], "tick_type": [1, 2, 1, 2, 0]})
        # 第 1 筆是開盤撮合（無法判斷）；10 張＝100 萬（小單賣）；101×60＝606 萬（大單買）；50×200＝1000 萬（大單賣）
        self.assertEqual((a["n"], a["vol"], a["buy"], a["sell"], a["unk"]), (5, 275, 60, 210, 5))
        self.assertEqual((a["bigBuy"], a["bigSell"], a["hugeBuy"], a["hugeSell"]), (60, 200, 0, 0))
        self.assertAlmostEqual(a["vwap"], (500 + 1000 + 6060 + 10000) / 275, places=3)
        # 收盤集合競價（13:30，ts 為台北時間當成 UTC 的奈秒）不算主動；2000 萬以上算特大單
        day = 1795564800 * 10 ** 9          # 2026-11-25 00:00
        hm = lambda h, m: day + (h * 3600 + m * 60) * 10 ** 9   # noqa: E731
        b = aggregate({"ts": [hm(9, 0), hm(10, 0), hm(13, 30)], "close": [2000, 2000, 2000], "volume": [100, 12, 50],
                       "tick_type": [2, 1, 1]})
        self.assertEqual((b["buy"], b["sell"], b["unk"], b["hugeBuy"]), (12, 0, 150, 12))

    def test_collect(self):
        from twradar import tickflow
        from twradar.providers.sinopac import Sinopac
        data = {("2330", d): {"close": [500, 500, 501], "volume": [1, 3, 4], "tick_type": [2, 1, 2]}
                for d in ("20261120", "20261123", "20261124")}
        data[("1101", "20261124")] = {"close": [30], "volume": [1], "tick_type": [1]}
        api = self.FakeApi(data)
        slept = []
        clock = iter(range(0, 1000)).__next__
        sp = Sinopac(api, sleep=slept.append, clock=lambda: clock() * 0.1)
        pairs = [(c, d) for d in ("20261124", "20261123") for c in ("1101", "2330", "9999")]
        r = tickflow.collect(self.db, sp, pairs, budget_mb=100)
        # 1101 在 1123 有成交卻拿到 0 筆：不存（之後再試）；9999 找不到商品：記 nocontract
        self.assertEqual(r["saved"], 5, r)
        rows = {(x["code"], x["date"]): dict(x) for x in self.db.q("SELECT * FROM tickflow")}
        self.assertEqual(rows[("2330", "20261124")]["buy"], 3)
        self.assertEqual(rows[("9999", "20261124")]["src"], "nocontract")
        self.assertNotIn(("1101", "20261123"), rows)
        self.assertTrue(slept and all(0 < x <= 0.25 for x in slept))      # 限速：每次間隔 ≥ 0.25 秒
        # 再跑一次：已有的跳過
        n = len(api.calls)
        r2 = tickflow.collect(self.db, sp, pairs, budget_mb=100)
        self.assertEqual(r2["skipped"], 5)
        self.assertEqual(len(api.calls) - n, 1)                            # 只重試 1101 1123
        # 舊版彙總（src＝sinopac）會重抓
        with self.db.tx() as c:
            c.execute("UPDATE tickflow SET src='sinopac' WHERE code='2330' AND date='20261124'")
        self.assertNotIn(("2330", "20261124"), tickflow.done(self.db, [("2330", "20261124")]))
        # 官方剩餘流量不足 → 停止
        class Low(self.FakeApi):
            def usage(self):
                return types.SimpleNamespace(bytes=490 * 10 ** 6, limit_bytes=500 * 10 ** 6, remaining_bytes=10 * 10 ** 6)
        r4 = tickflow.collect(self.db, Sinopac(Low(data), sleep=lambda x: None), [("2330", "20261124")], budget_mb=100)
        self.assertIn("剩餘流量", r4["stopped"])
        # 有官方用量時不看自己的估算（估算偏高），只看官方剩餘
        class Plenty(self.FakeApi):
            def usage(self):
                return types.SimpleNamespace(bytes=100 * 10 ** 6, limit_bytes=500 * 10 ** 6, remaining_bytes=400 * 10 ** 6)
        sp5 = Sinopac(Plenty(data), sleep=lambda x: None)
        sp5.bytes = 10 ** 9
        r5 = tickflow.collect(self.db, sp5, [("2330", "20261124")], budget_mb=1)
        self.assertEqual((r5["saved"], r5["stopped"]), (1, ""))
        # 流量用完（有成交卻連續拿到空資料）→ 停止
        api2 = self.FakeApi(data, empty_after=0)
        sp2 = Sinopac(api2, sleep=lambda x: None)
        r3 = tickflow.collect(self.db, sp2, [("2330", "20261120"), ("1101", "20261120"), ("1101", "20261123")], budget_mb=100)
        self.assertIn("流量", r3["stopped"])
        # 預估流量上限
        sp3 = Sinopac(self.FakeApi(data), sleep=lambda x: None)
        sp3.bytes = 10 ** 9
        self.assertIn("上限", tickflow.collect(self.db, sp3, [("2330", "20261120")], budget_mb=1)["stopped"])
        s = tickflow.series(self.db, "2330")
        self.assertEqual([x["buyPct"] for x in s], [round(3 / 7 * 100, 1)] * 2)   # 1124 已用新定義重抓

    def test_backfill_pairs_and_coverage(self):
        from twradar import tickflow
        with self.db.tx() as c:
            for d in ("20261120", "20261123", "20261124"):
                c.execute("INSERT INTO market(date, taiex) VALUES(?, 20000)", (d,))
            c.execute("INSERT INTO tickflow(code,date,n,src) VALUES('2330','20261124',5,?)", (tickflow.SRC,))
        S = {"watchlist": [{"code": "2330"}, {"code": "1101"}]}
        pairs, nc, nd = tickflow.backfill_pairs(self.db, S, "20261120", universe="watchlist")
        self.assertEqual((nc, nd), (2, 3))
        self.assertEqual(pairs[:2], [("1101", "20261124"), ("2330", "20261124")])     # 新的日子先抓
        c = tickflow.coverage(self.db, S, "20261120", "watchlist")
        self.assertEqual((c["total"], c["done"], c["left"], c["to"]), (6, 1, 5, "20261124"))

    def test_login_kwargs(self):
        """新版 shioaji 的 login 沒有 contracts_timeout：只傳有的參數。"""
        from twradar.providers.sinopac import login
        got = {}

        class New:
            def login(self, api_key, secret_key, fetch_contract=True, subscribe_trade=True):
                got.update(api_key=api_key, fetch_contract=fetch_contract)

        class Old:
            def login(self, api_key, secret_key, contracts_timeout=0):
                got.update(timeout=contracts_timeout)
        login(New(), "k", "s")
        self.assertEqual(got, {"api_key": "k", "fetch_contract": True})
        login(Old(), "k", "s")
        self.assertEqual(got["timeout"], 30000)

    def test_read_only(self):
        """只用 ticks 與商品檔：程式裡不會出現下單、帳務或憑證函式。"""
        import inspect
        from twradar import tickflow
        from twradar.providers import sinopac
        src = inspect.getsource(sinopac) + inspect.getsource(tickflow)
        for bad in ("place_order", "activate_ca", "cancel_order", "update_order", "list_positions", "account_balance"):
            self.assertNotIn(bad + "(", src)

    def test_config_secret_not_in_repr(self):
        from twradar.config import Config
        c = Config(sinopac_api_key="AK-SECRET", sinopac_secret_key="SK-SECRET")
        self.assertNotIn("SECRET", repr(c))


class MacroTests(unittest.TestCase):
    """大盤環境：期交所 CSV（2026/11 實際格式）、市場廣度、外資撤出條件。"""
    FUT = ("日期,商品名稱,身份別,多方交易口數,多方交易契約金額(千元),空方交易口數,空方交易契約金額(千元),多空交易口數淨額,"
           "多空交易契約金額淨額(千元),多方未平倉口數,多方未平倉契約金額(千元),空方未平倉口數,空方未平倉契約金額(千元),"
           "多空未平倉口數淨額,多空未平倉契約金額淨額(千元)\n"
           "2026/11/02,臺股期貨,自營商,4663,42019187,5120,46155841,-457,-4136654,5640,51058110,4333,39225542,1307,11832568\n"
           "2026/11/02,臺股期貨,投信,121,1094542,193,1745247,-72,-650705,91953,831751666,2814,25453756,89139,806297910\n"
           "2026/11/02,臺股期貨,外資及陸資,57787,519492760,54986,494358727,2801,25134032,8952,80977983,98331,889533996,-89379,-808556013\n"
           "2026/11/03,臺股期貨,外資及陸資,68904,610522831,71286,632445553,-2382,-21922722,10506,91105918,102318,887256473,-91812,-796150555\n")
    FX = ("日期,美元／新台幣,人民幣／新台幣,歐元／美元\n2026/11/02,32.592,4.906041,1.1201\n2026/11/03,32.76,4.909807,1.1202\n")

    def test_parse(self):
        from twradar.providers import taifex as T
        f = T.parse_futures(self.FUT.encode("cp950"))
        self.assertEqual(f[0], {"date": "20261102", "src": "TAIFEX", "fut_dealer": 1307, "fut_trust": 89139, "fut_foreign": -89379})
        self.assertEqual(f[1]["fut_foreign"], -91812)
        x = T.parse_fx(self.FX.encode("cp950"))
        self.assertEqual([(r["date"], r["usd_twd"]) for r in x], [("20261102", 32.592), ("20261103", 32.76)])
        with self.assertRaises(FetchError):
            T.parse_futures("<html>錯誤</html>".encode("cp950"))
        with self.assertRaises(FetchError):
            T.parse_fx("日期,其他\n2026/11/02,1\n".encode("cp950"))

    def _db(self):
        from twradar.db import DB
        tmp = tempfile.mkdtemp()
        db = DB(Path(tmp) / "t.sqlite3")
        days = weekdays(40)
        for i, d in enumerate(days):
            db.put_market({"date": d, "taiex": 20000 + i * 10, "foreign_amt": -50e8 if i >= 30 else 10e8})
        rows = []
        for k in range(60):                      # 60 檔：前 30 檔一路漲、後 30 檔一路跌；另有 ETF 不計
            for i, d in enumerate(days):
                c = 100 + (i if k < 30 else -i * 0.5)
                rows.append((d, f"{1100 + k}", c))
            rows += [(d, "0050", 100 - i) for i, d in enumerate(days)]
        with db.tx() as c:
            c.executemany("INSERT OR REPLACE INTO quotes(date, code, close) VALUES(?,?,?)", rows)
        return db, days

    def test_breadth_and_fields(self):
        from twradar.macro import Macro, compute_breadth
        db, days = self._db()
        n = compute_breadth(db)
        self.assertEqual(n, len(days) - 19)
        self.assertEqual(db.one("SELECT breadth20 FROM macro WHERE date=?", (days[-1],))["breadth20"], 50.0)
        self.assertIsNone(db.one("SELECT breadth20 FROM macro WHERE date=?", (days[18],)))
        self.assertEqual(compute_breadth(db), 0)   # 已算過的不重算
        db.put_macro([{"date": d, "fut_foreign": -80000 - i * 1000, "usd_twd": 32 + i * 0.05} for i, d in enumerate(days)])
        f = Macro(db, days[-1]).fields(days[-1])
        self.assertEqual(f["foreignSpot5d"], -250.0)
        self.assertEqual(f["futForeignChg5"], -5000)
        self.assertGreater(f["usdTwdChg5Pct"], 0.3)
        self.assertEqual(f["foreignSpot1d"], -50.0)          # 當日
        self.assertEqual(f["futForeignChg1"], -1000)
        self.assertAlmostEqual(f["usdTwdChg1Pct"], round((33.95 / 33.9 - 1) * 100, 3))
        self.assertEqual(f["breadth20Chg10"], 0.0)
        self.assertEqual(Macro(db, days[-1]).fields(days[3]).get("foreignSpot5d"), None)   # 不足 5 天
        # 判定日以前的資料才算：days[29] 時外資還沒開始賣
        self.assertEqual(Macro(db, days[-1]).fields(days[29])["foreignSpot5d"], 50.0)

    def test_breadth_ex_dividend(self):
        """除息不算跌破：60 檔每天小漲，第 30 天全部除息 5 元（漲跌欄仍是 +0.1）。還原後廣度應維持 100%。"""
        from twradar.db import DB
        from twradar.macro import compute_breadth
        db = DB(Path(tempfile.mkdtemp()) / "t.sqlite3")
        days = weekdays(40)
        for d in days:
            db.put_market({"date": d, "taiex": 20000})
        rows = []
        for k in range(60):
            c = 100.0
            for i, d in enumerate(days):
                c = c + 0.1 - (5 if i == 30 else 0)
                rows.append((d, f"{1100 + k}", c, 0.1))
        with db.tx() as cx:
            cx.executemany("INSERT INTO quotes(date, code, close, change) VALUES(?,?,?,?)", rows)
        compute_breadth(db)
        got = {r["date"]: r["breadth20"] for r in db.q("SELECT date, breadth20 FROM macro")}
        self.assertEqual(got[days[30]], 100.0)
        self.assertEqual(got[days[35]], 100.0)
        self.assertEqual(db.get_setting("breadth")["version"], 2)

    def test_conditions(self):
        from twradar.conditions import BUILTIN, Ctx, NA, PASS, FAIL
        P = dict(DEFAULT_RULES)
        ev = lambda cid, rec, **kw: BUILTIN[cid].fn(Ctx(rec, {}, {**P, **kw})).state  # noqa: E731
        bad = {"foreignSpot5d": -300, "futForeignChg5": -5000, "usdTwdChg5Pct": 0.5}
        self.assertEqual(ev("foreignExit", bad), PASS)
        self.assertEqual(ev("foreignExit", {**bad, "usdTwdChg5Pct": 0.1}), FAIL)                 # 預設 3 項
        self.assertEqual(ev("foreignExit", {**bad, "usdTwdChg5Pct": 0.1}, foreignExitSignals=2), PASS)
        self.assertEqual(ev("foreignExit", {**bad, "usdTwdChg5Pct": 0.1, "futForeignChg5": 100}, foreignExitSignals=2), FAIL)
        self.assertEqual(ev("foreignExit", {"foreignSpot5d": -300}), NA)
        self.assertEqual(ev("breadthWeak", {"breadth20": 35}), PASS)
        self.assertEqual(ev("breadthWeak", {"breadth20": 55}), FAIL)
        self.assertEqual(ev("breadthWeak", {}), NA)
        self.assertEqual(ev("breadthDiverge", {"mktChg10Pct": 3, "breadth20Chg10": -12}), PASS)
        self.assertEqual(ev("breadthDiverge", {"mktChg10Pct": -3, "breadth20Chg10": -12}), FAIL)

    def test_reading(self):
        from twradar.macro import reading
        f = {"foreignSpot5d": -2185.7, "futForeign": -97863, "futForeignChg5": 3007, "usdTwdChg5Pct": 0.298,
             "breadth20": 2.74, "breadth20Chg10": -3.64, "mktChg10Pct": -9.24}
        rank = {"futForeign": {"pct": 4.2, "days": 565}, "breadth20": {"pct": 0.9, "days": 546}}
        st = {"since": "20240723", "futHi": -90000, "base": {"n": 500, "f20": 1.2, "up20": 58},
              "by": {"foreign:sell_cover": {"n": 30, "episodes": 6, "f10": 1.0, "up10": 60, "f20": 2.5, "up20": 67},
                     "breadth:b0": {"n": 3, "episodes": 1}}}
        r = reading(f, rank, "ok", 1, 3, dict(DEFAULT_RULES), st)
        self.assertIn("減少 3,007 口（回補）", r[0]["text"])
        self.assertIn("賣壓常會跟著減輕", r[0]["concept"])
        self.assertIn("出現過 30 天（約 6 段）", r[0]["evidence"])
        self.assertIn("+2.5%", r[0]["evidence"])
        self.assertIn("96%", r[1]["text"])                     # 空單偏高
        self.assertIn("貶 0.298%，接近 0.3% 的門檻", r[2]["text"])
        self.assertIn("幾乎所有股票在月線下", r[3]["text"])
        self.assertIn("樣本太少", r[3]["evidence"])
        self.assertIn("未成立（1/3 項）", r[4]["text"])
        r = reading({**f, "futForeignChg5": -5000, "usdTwdChg5Pct": 0.5}, {}, "exit", 3, 3, dict(DEFAULT_RULES))
        self.assertIn("一致的看空", r[0]["concept"])
        self.assertIn("暫停新的上車訊號", r[-1]["text"])
        self.assertEqual(r[0]["evidence"], "")

    def test_situation_stats(self):
        from twradar.macro import compute_breadth, situation_stats
        db, days = self._db()
        compute_breadth(db)
        db.put_macro([{"date": d, "fut_foreign": -80000 - i * 1000, "usd_twd": 32 + i * 0.05} for i, d in enumerate(days)])
        st = situation_stats(db, days[-1], dict(DEFAULT_RULES))
        self.assertEqual(st["base"]["n"], len(days) - 20)          # 之後 20 日完整的日子才算
        self.assertTrue(any(k.startswith("fx:") for k in st["by"]))
        st2 = situation_stats(db, days[25], dict(DEFAULT_RULES))   # 只用 d 以前
        self.assertEqual(st2["base"]["n"], 26 - 20)

    def test_climate_variants(self):
        from twradar.backtest import apply_variant, preset_variants
        from twradar.rules import default_playbooks
        from twradar.settings import default_settings
        S = default_settings()
        S["playbooks"] = default_playbooks()
        vs = preset_variants(["climate"], S)
        self.assertEqual(len(vs), 7)
        name, over = vs[4]
        veto = next(r for r in over["_playbooks"]["entry"] if r.get("label") == "否決")
        self.assertIn("foreignExit", veto["when"]["any"])
        self.assertIn("belowMa20", veto["when"]["any"])
        apply_variant(S, over)
        g = preset_variants(["climate-grid"], S)
        self.assertEqual(len(g), 8)
        self.assertNotIn("foreignExit", json.dumps(g[0][1]["_playbooks"]))

    def test_neon(self):
        import json as _j
        from twradar.backtest import apply_variant, preset_variants
        from twradar.conditions import BUILTIN, Ctx, PASS, FAIL
        from twradar.settings import default_settings
        P = dict(DEFAULT_RULES)
        ev = lambda cid, rec, **kw: BUILTIN[cid].fn(Ctx(rec, {}, {**P, **kw})).state  # noqa: E731
        base = {"candle": 1, "chgPct": 2, "vol": 2000, "vol5": 1000}
        self.assertEqual(ev("redVolKQuality", {**base, "upperShadowPct": 20}), PASS)
        self.assertEqual(ev("redVolKQuality", {**base, "upperShadowPct": 60}), FAIL)
        self.assertEqual(ev("redVolKQuality", {**base, "upperShadowPct": 20, "chgPct": -1}), FAIL)
        t = {"instTurn": True, "vol": 1000, "vol5": 1000, "foreign5d": 0, "trust5d": 0}
        self.assertEqual(ev("instTurnStrong", {**t, "instNet": 50}), PASS)
        self.assertEqual(ev("instTurnStrong", {**t, "instNet": 10}), FAIL)
        self.assertEqual(ev("instTurnStrong", {**t, "instNet": 50, "foreign5d": -1000}), FAIL)
        S = default_settings()
        vs = dict(preset_variants(["neon"], S))
        self.assertEqual(len(vs), 9)
        allin = _j.dumps(vs["四刀全上"]["_playbooks"], ensure_ascii=False)
        for k in ("redVolKQuality", "biasMa5Ok", "breakMa20Deep"):
            self.assertIn(k, allin)
        self.assertNotIn('"instTurn"', allin)
        self.assertNotIn('"blowoffBlack"', allin)
        self.assertIn("highBlowoffBlack", allin)
        self.assertEqual(vs["不加碼（只看上車訊號）"]["_maxAdds"], 0)
        for o in vs.values():
            apply_variant(S, o)

    def test_flatturn(self):
        """月線由下彎轉平＋5 日線向上：條件方向、另開路線不影響原本的上車、對照組。"""
        import json as _j
        from twradar.backtest import apply_variant, preset_variants
        from twradar.conditions import BUILTIN, Ctx, PASS, FAIL, NA
        from twradar.rules import default_playbooks, flatturn_playbooks
        from twradar.settings import default_settings
        P = dict(DEFAULT_RULES)
        ev = lambda cid, rec: BUILTIN[cid].fn(Ctx(rec, {}, P)).state  # noqa: E731
        self.assertEqual(ev("ma20Flattening", {"ma20Ago20": 100, "ma20Ago10": 96, "ma20": 96.2}), PASS)   # −4% 後 +0.2%
        self.assertEqual(ev("ma20Flattening", {"ma20Ago20": 100, "ma20Ago10": 96, "ma20": 93}), FAIL)    # 還在下彎
        self.assertEqual(ev("ma20Flattening", {"ma20Ago20": 100, "ma20Ago10": 101, "ma20": 101}), FAIL)  # 之前沒下彎
        self.assertEqual(ev("ma20Flattening", {"ma20": 96}), NA)
        self.assertEqual(ev("ma5Rising", {"ma5": 101, "ma5Ago3": 100}), PASS)
        self.assertEqual(ev("ma5Rising", {"ma5": 99, "ma5Ago3": 100}), FAIL)
        pb = flatturn_playbooks("extra")
        labels = [r["label"] for r in pb["entry"]]
        self.assertEqual(labels.index("上車（月線轉平）"), labels.index("上車") + 1)
        orig = next(r for r in default_playbooks()["entry"] if r["label"] == "上車")
        self.assertEqual(next(r for r in pb["entry"] if r["label"] == "上車"), orig)
        only = next(r for r in flatturn_playbooks("only")["entry"] if r["label"] == "上車")["when"]["all"]
        self.assertNotIn("trendUp", only)
        self.assertIn("ma20Flattening", only)
        self.assertIn("redVolK", _j.dumps(flatturn_playbooks("extra", red_k=True)["entry"]))
        vs = dict(preset_variants(["flatturn"], default_settings()))
        self.assertEqual(len(vs), 6)
        for o in vs.values():
            apply_variant(default_settings(), o)

    def test_accel(self):
        """斜率變化×成交量變化×法人慣性：指標方向、條件、對照組。"""
        from twradar.analysis import _indicators
        from twradar.backtest import apply_variant, preset_variants
        from twradar.conditions import BUILTIN, Ctx, NA, PASS, FAIL
        from twradar.settings import default_settings
        P = dict(DEFAULT_RULES)
        ev = lambda cid, rec: BUILTIN[cid].fn(Ctx(rec, {}, P)).state  # noqa: E731
        # 月線：前 10 日 +3%、近 10 日 +1% → 減速；近 10 日 +3.5% → 加速；近 10 日 −1% → 不算（已下彎）
        self.assertEqual(ev("slopeDecel", {"ma20Ago20": 100, "ma20Ago10": 103, "ma20": 104.03}), PASS)
        self.assertEqual(ev("slopeDecel", {"ma20Ago20": 100, "ma20Ago10": 103, "ma20": 106.6}), FAIL)
        self.assertEqual(ev("slopeDecel", {"ma20Ago20": 100, "ma20Ago10": 103, "ma20": 101.97}), FAIL)
        self.assertEqual(ev("slopeDecel", {"ma20": 104}), NA)
        self.assertEqual(ev("volExpand", {"volAccel": 1.5}), PASS)
        self.assertEqual(ev("volExpand", {"volAccel": 1.0}), FAIL)
        self.assertEqual(ev("notVolQuiet", {"volAccel": 0.6}), FAIL)
        self.assertEqual(ev("notVolQuiet", {}), PASS)                  # 資料不足不擋停損
        self.assertEqual(ev("instEarly", {"instStreak": 3}), PASS)
        self.assertEqual(ev("instEarly", {"instStreak": 8}), FAIL)
        self.assertEqual(ev("instPersistent", {"instBuyDays10": 8}), PASS)
        self.assertEqual(ev("instBreak", {"instStreak": -2, "instPriorBuyDays10": 8}), PASS)
        self.assertEqual(ev("instBreak", {"instStreak": -2, "instPriorBuyDays10": 4}), FAIL)
        self.assertEqual(ev("instBreak", {"instStreak": -1, "instPriorBuyDays10": 9}), FAIL)
        # 指標：新到舊；近 5 日量 2 倍、法人前 10 日買 8 天後連 2 賣
        n = 45
        ds = [f"2026{1 + i // 28:02d}{1 + i % 28:02d}" for i in range(n)][::-1]
        q = [{"date": d, "close": 100 + (n - i) * 0.5, "open": 100, "high": 130, "low": 90, "change": 0.5,
              "volume": 2000 if i < 5 else 1000, "value": None} for i, d in enumerate(ds)]
        nets = [-5000, -3000] + [4000] * 8 + [-1000, 1000] * 10
        ins = [{"date": d, "foreign_net": nets[i] if i < len(nets) else 0, "trust_net": 0, "dealer_net": 0} for i, d in enumerate(ds)]
        rec = _indicators(q, ins, None, None, ds[0])
        self.assertEqual(rec["volAccel"], 2.0)
        self.assertIn("ma20Ago20", rec)
        self.assertEqual(rec["instStreak"], -2)
        self.assertEqual(rec["instPriorBuyDays10"], 9)   # 8 天 4000 張＋1 天 1000 張
        self.assertEqual(rec["instBuyDays10"], 8)
        vs = dict(preset_variants(["accel"], default_settings()))
        self.assertEqual(len(vs), 9)
        import json as _j
        self.assertIn("notVolQuiet", _j.dumps(vs["量縮時不因跌破月線出場"]["_playbooks"]))
        q = dict(preset_variants(["quiet"], default_settings()))
        self.assertEqual(len(q), 8)
        self.assertEqual(q["量縮不停損：門檻 0.7 倍"]["volQuietRatio"], 0.7)
        hold = {r["label"]: _j.dumps(r.get("when")) for r in q["量縮不停損：只套停損"]["_playbooks"]["hold"]}
        self.assertIn("notVolQuiet", hold["停損"])
        self.assertNotIn("notVolQuiet", hold["獲利出場"])
        hold = {r["label"]: _j.dumps(r.get("when")) for r in q["量縮不停損：只套獲利出場"]["_playbooks"]["hold"]}
        self.assertNotIn("notVolQuiet", hold["停損"])
        self.assertIn("notVolQuiet", hold["獲利出場"])
        for o in q.values():
            apply_variant(default_settings(), o)
        for o in vs.values():
            apply_variant(default_settings(), o)

    def test_audit(self):
        import json as _j
        from twradar.backtest import apply_variant, preset_variants
        from twradar.conditions import BUILTIN, Ctx, NA, PASS, FAIL
        from twradar.settings import default_settings
        P = dict(DEFAULT_RULES)
        ev = lambda rec: BUILTIN["redVolKClean"].fn(Ctx(rec, {}, P)).state  # noqa: E731
        base = {"candle": 1, "chgPct": 2, "upperShadowPct": 20, "vol": 2000, "vol5": 1000}
        self.assertEqual(ev(base), PASS)
        self.assertEqual(ev({**base, "chgPct": -1}), FAIL)            # 跳空開低的假紅K
        self.assertEqual(ev({**base, "upperShadowPct": 55}), FAIL)    # 避雷針
        self.assertEqual(ev({**base, "upperShadowPct": None}), NA)
        vs = dict(preset_variants(["audit"], default_settings()))
        self.assertEqual(len(vs), 8)
        self.assertEqual(vs["v0.6（不加碼）"]["_maxAdds"], 0)
        self.assertEqual(vs["全修復（不加碼）"]["_maxAdds"], 0)
        self.assertNotIn("_maxAdds", vs["全修復（含加碼）"])
        fb = _j.dumps(vs["Fix B：上車不追高＋乾淨紅K"]["_playbooks"], ensure_ascii=False)
        self.assertIn("redVolKClean", fb)
        self.assertIn("biasMa5Ok", fb)
        for o in vs.values():
            apply_variant(default_settings(), o)
        v8 = dict(preset_variants(["v08"], default_settings()))
        self.assertEqual(len(v8), 5)
        ab = _j.dumps(v8["A＋B（含加碼）"]["_playbooks"], ensure_ascii=False)
        for cid in ("inst5dBuy", "redVolKClean", "biasMa5Ok"):
            self.assertIn(cid, ab)
        self.assertEqual(v8["A＋B（不加碼）"]["_maxAdds"], 0)
        for o in v8.values():
            apply_variant(default_settings(), o)

    def test_portfolio(self):
        """兩筆交易、資金 2 份：A 從 100 漲到 110、B 從 50 跌到 45；扣費前組合應約 +0%。"""
        from twradar.backtest import portfolio

        class H:
            adj = {"A": {"d1": {"open": 100, "close": 100}, "d2": {"open": 110, "close": 110}, "d3": {"open": 110, "close": 110}},
                   "B": {"d1": {"open": 50, "close": 50}, "d2": {"open": 45, "close": 45}, "d3": {"open": 45, "close": 45}}}
        tr = [{"code": "A", "entry": "d1", "exit": "d2", "reason": "獲利出場"}, {"code": "B", "entry": "d1", "exit": "d2", "reason": "停損"},
              {"code": "B", "entry": "d1", "exit": "d3", "reason": "停損"}]
        D = ["20260105", "20260106", "20260107"]
        H.adj = {c: {D[int(k[1]) - 1]: v for k, v in x.items()} for c, x in H.adj.items()}
        for t in tr:
            t["entry"], t["exit"] = D[int(t["entry"][1]) - 1], D[int(t["exit"][1]) - 1]
        p = portfolio(tr, H(), D, D[2], 2, 0, 0)
        self.assertEqual(p["taken"], 2)
        self.assertEqual(p["skipped"], 1)          # 第三筆沒有空位
        self.assertAlmostEqual(p["total"], 0.0)    # (+10% − 10%) / 2
        p1 = portfolio(tr[:1], H(), D, D[2], 2, 0, 0)
        self.assertAlmostEqual(p1["total"], 5.0)   # 只用一半資金，賺 10%

    def test_largecap_conditions(self):
        from twradar.backtest import apply_variant, preset_variants
        from twradar.conditions import BUILTIN, Ctx, NA, PASS, FAIL
        from twradar.settings import default_settings
        P = dict(DEFAULT_RULES)
        ev = lambda cid, rec, **kw: BUILTIN[cid].fn(Ctx(rec, {}, {**P, **kw})).state  # noqa: E731
        self.assertEqual(ev("notExtendedMa20", {"close": 106, "ma20": 100}, maxBiasMa20Pct=4), FAIL)
        self.assertEqual(ev("notExtendedMa20", {"close": 103, "ma20": 100}, maxBiasMa20Pct=4), PASS)
        self.assertEqual(ev("ma20Trending", {"ma20": 101, "ma20Ago10": 100}, ma20SlopePct=2), FAIL)
        self.assertEqual(ev("ma20Trending", {"ma20": 103, "ma20Ago10": 100}, ma20SlopePct=2), PASS)
        self.assertEqual(ev("belowMa20Two", {"close": 95, "ma20": 100, "prevClose": 99, "ma20Prev": 100}), PASS)
        self.assertEqual(ev("belowMa20Two", {"close": 95, "ma20": 100, "prevClose": 101, "ma20Prev": 100}), FAIL)
        self.assertEqual(ev("belowMa20Two", {"close": 95, "ma20": 100}), NA)
        S = default_settings()
        vs = preset_variants(["largecap"], S)
        self.assertEqual(len(vs), 8)
        for _, o in vs:
            apply_variant(S, o)

    def test_v08_upgrade(self):
        """v0.7 的預設升級到 v0.8：月線相關出場在量縮時不觸發；虧損停損、保本線不受影響。"""
        import json as _j
        from twradar.rules import default_playbooks, upgrade, v07_playbooks
        s = {"rulesVersion": 7, "playbooks": v07_playbooks(), "params": []}
        upgrade(s)
        self.assertEqual(s["playbooks"], default_playbooks())
        hold = {r["label"]: r.get("when") for r in s["playbooks"]["hold"]}
        self.assertIn("notVolQuiet", _j.dumps(hold["停損"]))
        self.assertIn("notVolQuiet", _j.dumps(hold["獲利出場"]))
        self.assertIn("stopLoss", hold["停損"]["any"])          # 虧損停損照舊、不看量
        self.assertIn("giveback", hold["停損"]["any"])
        self.assertNotIn("notVolQuiet", _j.dumps(hold["出貨警訊"]))
        # 大盤非多頭、跌破下彎月線 2%：量正常 → 停損；量縮（洗盤）→ 不停損；虧損超過 10% 不論量都停損
        from twradar.analysis import evaluate
        from twradar.settings import default_settings
        S = {**default_settings(), "playbooks": default_playbooks()}
        P = dict(DEFAULT_RULES)
        st = {"code": "X", "holding": True, "cost": 100.0}
        r = {"close": 98.0, "ma20": 100.0, "ma20Prev": 100.5, "ma5": 99.0, "vol": 100, "vol5": 100, "instNet": -50,
             "mktClose": 97, "mktMa20": 99, "mktMa20Prev": 99.5}
        self.assertEqual(evaluate({**r, "volAccel": 1.0}, st, P, S)["hold"]["light"], "exit")
        self.assertNotEqual(evaluate({**r, "volAccel": 0.6}, st, P, S)["hold"]["light"], "exit")
        self.assertEqual(evaluate({**r, "volAccel": 0.6, "close": 88.0}, st, P, S)["hold"]["light"], "exit")

    def test_v07_upgrade(self):
        """v0.6 的預設升級到 v0.7：上車只看法人 5 日累計。"""
        import json as _j
        from twradar.rules import default_playbooks, upgrade, v06_playbooks
        s = {"rulesVersion": 6, "playbooks": v06_playbooks(), "params": []}
        upgrade(s)
        self.assertEqual(s["playbooks"], default_playbooks())
        up = next(r for r in s["playbooks"]["entry"] if r["label"] == "上車")
        self.assertNotIn("instTurn", _j.dumps(up))
        self.assertIn("inst5dBuy", up["when"]["all"])

    def test_v06_upgrade(self):
        """v0.5 的預設設定升級到 v0.6：否決加外資撤出；使用者設定的門檻不動。"""
        from twradar.rules import default_playbooks, upgrade, v05_playbooks
        s = {"rulesVersion": 5, "playbooks": v05_playbooks(), "params": [{"id": "foreignExitSignals", "value": 2}]}
        upgrade(s)
        self.assertEqual(s["playbooks"], default_playbooks())
        self.assertEqual(s["params"][0]["value"], 2)

    def test_flows_api(self):
        from twradar.jobs import Crawler
        from twradar.server import App
        days = weekdays(30)
        fx = FakeExchange(days)
        _, opts = start_fake(fx)
        cfg, db, st = setup_env(opts)
        cr = Crawler(db, cfg, st, transport=Fetcher(0, "test"))
        for d in days[-8:]:
            cr.crawl_day(d, final=True, analyze=False)
        db.put_macro([{"date": d, "fut_foreign": -90000 + i * 100, "usd_twd": 32.0, "breadth20": 40.0} for i, d in enumerate(days)])
        f = App(cfg, db, st, start_background=False).flows(20)
        self.assertEqual(len(f["dates"]), 8)
        self.assertEqual(f["series"]["futForeign"][-1], -90000 + 29 * 100)
        self.assertTrue(all(len(v) == 8 for v in f["series"].values()))
        self.assertIn("foreignState", f["climate"])
        t = App(cfg, db, st, start_background=False).stock_trades("2330", 20)
        self.assertEqual(t["code"], "2330")
        self.assertIsInstance(t["trades"], list)
        self.assertIsNone(App(cfg, db, st, start_background=False).stock_trades("9999", 20))


class VectorTests(unittest.TestCase):
    """大盤資金向量：方向、防未來函數、統計工具。"""

    def _db(self, n=160, seed=7, shock=False):
        import random
        from twradar.db import DB
        rnd = random.Random(seed)
        db = DB(Path(tempfile.mkdtemp()) / "t.sqlite3")
        days = weekdays(n)
        px, fut, fx = 20000.0, -50000, 32.0
        rows = []
        for i, d in enumerate(days):
            px *= 1 + rnd.gauss(0, .01)
            fut += rnd.randint(-1500, 1500)
            fx *= 1 + rnd.gauss(0, .002)
            spot = rnd.gauss(0, 100e8)
            if shock and i == n - 1:      # 最後一天：外資大買、空單大減、新台幣大貶
                spot, fut, fx = 2000e8, fut + 30000, fx * 1.03
            db.put_market({"date": d, "taiex": round(px, 2), "foreign_amt": spot})
            rows.append({"date": d, "fut_foreign": fut, "usd_twd": round(fx, 4)})
        db.put_macro(rows)
        return db, days

    def test_ust(self):
        """美債殖利率：FRED 解析、台股 d 日只用美國 d 之前的值、方向（上升＝偏空）、向量研究多了 [4]。"""
        from twradar.macro import Macro
        from twradar.providers.fred import parse
        from twradar.vector import load, render, study, vector
        from twradar.providers.fred import parse_tnx
        tnx = {"chart": {"result": [{"meta": {"gmtoffset": -18000}, "timestamp": [1795809600, 1795896000],   # 11/27、11/28 美東 10:00
                                     "indicators": {"quote": [{"close": [4.21, None]}]}}]}}
        self.assertEqual(parse_tnx(tnx), [{"date": "20261127", "ust10y": 4.21}])
        tnx["chart"]["result"][0]["indicators"]["quote"][0]["close"] = [42.1, None]       # 舊式 ×10 報價
        self.assertEqual(parse_tnx(tnx)[0]["ust10y"], 4.21)
        rows = parse(b"observation_date,DGS10\n2026-11-23,4.10\n2026-11-24,.\n2026-11-25,4.25\n")
        self.assertEqual(rows, [{"date": "20261123", "ust10y": 4.10}, {"date": "20261125", "ust10y": 4.25}])
        db, days = self._db()
        us = [{"date": d, "ust10y": 4.0 + i * 0.01} for i, d in enumerate(days)]   # 每天升 1 bp
        us[-1]["ust10y"] = 9.99                                                    # 和台股最後一天同一天的美國值：不能用
        db.put_us_rates(us)
        f = Macro(db, days[-1], days[-40]).fields(days[-1])
        self.assertEqual(f["ust10yDate"], days[-2])
        self.assertAlmostEqual(f["ust10y"], 4.0 + (len(days) - 2) * 0.01)
        self.assertEqual(f["ust10yChg1"], 1.0)
        self.assertEqual(f["ust10yChg5"], 5.0)
        s = load(db)
        self.assertAlmostEqual(s["ust"][-1], f["ust10y"])
        v = vector(s, 60)
        self.assertAlmostEqual(v["raw_ust"][-1], -5.0)       # 殖利率上升 5 bp → −5（偏空）
        r = study(db, windows=(60,), horizons=(10,))
        self.assertIn("[4] 美債 10 年期殖利率", render(r, (10,)))
        self.assertGreater(r["windows"][60]["ust"]["coverage"], 0)

    def test_z_direction(self):
        from twradar.vector import load, vector
        db, days = self._db(shock=True)
        v = vector(load(db), 60)
        self.assertGreater(v["z_spot"][-1], 1)     # 外資大買 → 正（偏多）
        self.assertGreater(v["z_fut"][-1], 1)      # 空單減少 → 正（偏多）
        self.assertLess(v["z_fx"][-1], -1)         # 新台幣貶值 → 負（偏空）
        self.assertLessEqual(max(abs(x) for x in v["z_spot"] if x is not None), 3.0)   # 截斷在 ±3
        self.assertGreater(v["disp"][-1], 1)       # 兩多一空 → 分歧度大

    def test_no_lookahead(self):
        from twradar.vector import load, vector
        db, days = self._db()
        full = vector(load(db), 60)
        for k in (70, 100, 130):
            part = vector(load(db, until=days[k]), 60)
            for key in ("z_spot", "z_fut", "z_fx", "net", "disp"):
                self.assertEqual(full[key][k], part[key][k], (key, k))

    def test_stats_tools(self):
        from twradar.vector import episodes, forward, ranks, spearman
        self.assertEqual(ranks([10, 20, 20, 30]), [1, 2.5, 2.5, 4])
        xs = list(range(20))
        self.assertAlmostEqual(spearman(xs, [x * x for x in xs])[0], 1.0)
        self.assertAlmostEqual(spearman(xs, [-x for x in xs])[0], -1.0)
        self.assertIsNone(spearman([1, 2], [3, 4])[0])
        ret, mdd = forward([100, 102, 95, 110], 2)
        self.assertAlmostEqual(ret[0], -5.0)
        self.assertAlmostEqual(mdd[0], -5.0)
        self.assertAlmostEqual(mdd[1], (95 / 102 - 1) * 100)
        self.assertEqual(ret[2:], [None, None])
        self.assertEqual(forward([100, 101, 103], 2)[1][0], 0.0)    # 沒跌：回落 0
        self.assertEqual(episodes([1, 2, 3, 30, 31]), 2)

    def test_study_render(self):
        from twradar.vector import render, study
        db, days = self._db(n=260)
        r = study(db, (60, 120), (10, 20))
        self.assertEqual(set(r["windows"]), {60, 120})
        self.assertTrue(r["start"] < r["split"] <= r["end"])
        txt = render(r)
        for k in ("Rank IC", "高內耗", "外資撤出成立", "W = 120", "OOS"):
            self.assertIn(k, txt)


class LongHistoryTests(unittest.TestCase):
    def test_parse(self):
        from twradar.longhist import parse
        idx = {"stat": "OK", "fields": ["日期", "開盤指數", "最高指數", "最低指數", "收盤指數"],
               "data": [["97/01/02", "8,491.24", "8,520.00", "8,300.11", "8,323.05"]]}
        self.assertEqual(parse("taiex", idx)[0]["close"], 8323.05)
        self.assertEqual(parse("taiex", idx)[0]["date"], "20080102")
        sd = {"stat": "OK", "fields": ["日期", "成交股數", "成交金額", "開盤價", "最高價", "最低價", "收盤價", "漲跌價差", "成交筆數"],
              "data": [["114/06/18", "1", "1", "47.00", "47.50", "46.80", "47.10", "+0.35", "1"],
                       ["114/06/19", "1", "1", "47.00", "47.50", "46.80", "46.90", "-0.20", "1"],
                       ["114/07/17", "1", "1", "47.00", "47.50", "46.80", "46.90", "X0.00", "1"]]}
        rows = parse("0050", sd)
        self.assertEqual([r["change"] for r in rows], [0.35, -0.2, None])
        self.assertEqual(parse("0050", {"stat": "很抱歉，沒有符合條件的資料!"}), [])

    def test_fix_jumps(self):
        from twradar.longhist import fix_jumps
        rows = [{"date": f"d{i}", "open": c, "high": c, "low": c, "close": c} for i, c in enumerate([200, 202, 50.5, 51, 52])]
        out, fixed = fix_jumps(rows)
        self.assertAlmostEqual(out[0]["close"], 50.0)          # 前面除以 4 接起來
        self.assertAlmostEqual(out[2]["close"] / out[1]["close"], 1.0)
        self.assertEqual(len(fixed), 1)
        ok = [{"date": f"d{i}", "open": c, "high": c, "low": c, "close": c} for i, c in enumerate([100, 109.9, 99])]
        self.assertEqual(fix_jumps(ok)[1], [])                   # 漲跌停以內不動

    def test_yahoo(self):
        from twradar.longhist import parse_yahoo
        js = {"chart": {"result": [{"meta": {"gmtoffset": 28800},
                                    "timestamp": [1199203200, 1199289600, 1199376000],   # 2008-01-02、03、04 00:00 台北
                                    "indicators": {"quote": [{"open": [60.0, 61.0, None], "high": [61, 62, None], "low": [59, 60, None],
                                                              "close": [60.5, 61.5, None]}],
                                                   "adjclose": [{"adjclose": [30.25, 30.75, None]}]}}], "error": None}}
        rows = parse_yahoo("0050", js)
        self.assertEqual([r["date"] for r in rows], ["20080102", "20080103"])
        self.assertAlmostEqual(rows[0]["close"], 30.25)
        self.assertAlmostEqual(rows[0]["open"], 30.0)          # 開盤照同一比例還原
        self.assertIsNone(rows[0]["change"])
        self.assertAlmostEqual(parse_yahoo("taiex", js)[1]["close"], 61.5)
        with self.assertRaises(FetchError):
            parse_yahoo("0050", {"chart": {"result": None, "error": {"code": "Not Found"}}})

    def test_adjust_and_study(self):
        from twradar.longhist import adjusted, bear_flags, simulate, stats
        rows = [{"date": f"2008{m:02d}{d:02d}", "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "change": 0.0}
                for m in (1, 2) for d in range(1, 11)]
        rows[10] = {**rows[10], "open": 25, "close": 25.0, "change": 0.0}            # 1 拆 4
        for r in rows[11:]:
            r.update(open=25.0, close=25.0)
        adj = adjusted(rows)
        self.assertAlmostEqual(adj[0]["close"], 25.0)
        tx = [{"date": f"d{i:03d}", "close": 100 + (i if i < 60 else 120 - i * 1.0)} for i in range(120)]
        f = bear_flags(tx)
        self.assertFalse(any(f["空頭（跌破下彎月線）"][:60]))
        self.assertTrue(f["空頭（跌破下彎月線）"][-1])
        self.assertTrue(f["空頭連 2 日"][-1])
        asset = [{"date": r["date"], "open": r["close"], "close": r["close"]} for r in tx]
        hold = simulate(asset, [r["date"] for r in tx], [False] * 120, fee=0, tax=0)
        timed = simulate(asset, [r["date"] for r in tx], f["空頭（跌破下彎月線）"], fee=0, tax=0)
        self.assertGreater(timed["curve"][-1][1], hold["curve"][-1][1])     # 跌段有躲掉
        self.assertEqual(hold["switches"], 1)


class TdccHistoryTests(unittest.TestCase):
    WEEKS = ["20261113", "20261106", "20261030", "20251121"]

    def test_parse_both_formats(self):
        from twradar.providers import tdcc_history as H
        for new in (True, False):
            rows = H.parse(_tdcc_page("t", self.WEEKS, _tdcc_table(1234, 60.5, new)), "2330", "20261113")
            self.assertEqual([r["level"] for r in rows], list(range(1, 16)) + [17])
            self.assertEqual((rows[-1]["people"], rows[-1]["pct"], rows[14]["pct"], rows[0]["people"]), (1234, 100.0, 60.5, 101))
            self.assertEqual({r["src"] for r in rows}, {"TDCC 查詢"})
        self.assertIsNone(H.parse(_tdcc_page("t", self.WEEKS, "<tr><td></td><td>查無此資料</td></tr>"), "9999", "20261113"))
        with self.assertRaises(FetchError):
            H.parse(_tdcc_page("t", self.WEEKS, "<tr><td>1</td><td>1-999</td><td>1</td><td>1</td><td>1</td></tr>"), "2330", "20261113")
        self.assertEqual(H.weeks_of(_tdcc_page("t", self.WEEKS)), self.WEEKS)

    def test_session_rotates_token_and_retries(self):
        from twradar.providers import tdcc_history as H
        seen, n = [], [0]

        def open_fn(url, data=None):
            n[0] += 1
            if data is None:
                return _tdcc_page(f"g{n[0]}", self.WEEKS)
            form = dict(urllib.parse.parse_qsl(data.decode()))
            seen.append((form["SYNCHRONIZER_TOKEN"], form["scaDate"], form["sqlMethod"], form["stockNo"]))
            if form["SYNCHRONIZER_TOKEN"] == "bad":           # 失效的 token：回應沒有表格
                return _tdcc_page("x", self.WEEKS)
            return _tdcc_page(f"p{n[0]}", self.WEEKS, _tdcc_table())
        s = H.Session(open_fn=open_fn, interval=0, sleep=lambda x: None)
        self.assertEqual(s.start(), self.WEEKS)
        s.query("2330", "20261113")
        s.query("2330", "20261106")
        self.assertEqual(seen[0][:4], ("g1", "20261113", "StockNo", "2330"))
        self.assertEqual(seen[1][0], "p2")                    # 用上一次回應的新 token
        s.form["SYNCHRONIZER_TOKEN"] = "bad"
        rows = s.query("2330", "20261030")                    # 格式不對 → 重新取得 token 再試
        self.assertEqual(len(rows), 16)
        self.assertTrue(seen[-1][0].startswith("g"))

    def test_streaks_and_backtest_no_lookahead(self):
        """大戶連升、股東人數連降的週數；回溯只用判定日之前的週別。"""
        from twradar.analysis import _holders
        mk = lambda d, whale, people: {**{i: {"date": d, "people": 10, "shares": 10, "pct": 1.0} for i in range(1, 15)},  # noqa: E731
                                       15: {"date": d, "people": 1, "shares": 1, "pct": whale},
                                       17: {"date": d, "people": people, "shares": 100, "pct": 100.0}}
        weeks = [mk("20261113", 60, 900), mk("20261106", 59, 950), mk("20261030", 58, 1000), mk("20261022", 59, 990)]
        h = _holders(weeks, {"whaleLots": 1000}, {"whaleLots": 1000}, None)
        self.assertEqual((h["whaleUpWeeks"], h["holdersDownWeeks"]), (2, 2))
        h = _holders([weeks[0], mk("20261009", 50, 2000)], {"whaleLots": 1000}, {"whaleLots": 1000}, None)   # 中間缺週：不算
        self.assertEqual((h["whaleUpWeeks"], h["holdersDownWeeks"]), (0, 0))


class BugfixRegressionTests(unittest.TestCase):
    """針對重試、除權息未實現報酬、同日開盤估價與 API 參數驗證的回歸測試。"""

    def test_fetcher_get_retry_preserves_method_after_bad_gzip(self):
        """GET 遇到損壞 gzip 重試時，不可把錯誤回應內容當成 POST body 重送。"""
        from unittest.mock import patch
        methods = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                methods.append("GET")
                if len(methods) == 1:
                    self.send_response(200)
                    self.send_header("Content-Encoding", "gzip")
                    self.end_headers()
                    self.wfile.write(b"not-a-valid-gzip")
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"ok")

            def do_POST(self):
                methods.append("POST")
                self.send_response(405)
                self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/data"
            with patch("twradar.net.time.sleep"):
                out = Fetcher(0, "test").get(url, retries=1)
            self.assertEqual(out, b"ok")
            self.assertEqual(methods, ["GET", "GET"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_paper_summary_ex_right_ret_pct(self):
        """實盤追蹤 summary() 持有中個股未實現報酬應依除權息／分割還原價計算。"""
        from twradar import paper
        _, db, _ = setup_env({}, codes=("2327",))
        with db.tx() as c:
            c.executemany("INSERT INTO market(date,taiex) VALUES(?,?)", [("20261110", 20000), ("20261111", 20000)])
            c.executemany(
                "INSERT INTO quotes(date,code,name,market,open,high,low,close,change,volume,value,src) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                [("20261110", "2327", "國巨", "TWSE", 400.0, 400.0, 400.0, 400.0, 0.0, 1000000, 400000000, "test"),
                 ("20261111", "2327", "國巨", "TWSE", 100.0, 105.0, 100.0, 105.0, 5.0, 4000000, 420000000, "test")],
            )
            c.execute("INSERT INTO paper_nav(book,date,equity,cash,npos,bench,version,cands,halted,peak) "
                      "VALUES(10,'20261111',1.005,0.9,1,1,'t',0,0,1.005)")
            c.execute("INSERT INTO paper_pos(book,code,entry_date,entry_px,alloc,score,rule,why,sig_date) "
                      "VALUES(10,'2327','20261110',400.0,0.1,10,'上車','','20261109')")
        s = paper.summary(db, books=(10,))
        pos = s["books"][0]["positions"][0]
        self.assertEqual(pos["retPct"], 5.0)

    def test_paper_same_day_buys_use_open_px(self):
        """實盤追蹤同一天開盤買進多檔時，剛買進部位應以當日開盤價計值（非昨日收盤價）。"""
        import copy
        from twradar import paper
        _, db, st = setup_env({}, codes=("2330", "2454"))
        S = copy.deepcopy(st.get())
        for p in S["params"]:
            if p["id"] in ("feePct", "taxPct"):
                p["value"] = 0.0
        with db.tx() as c:
            c.executemany("INSERT INTO market(date,taiex) VALUES(?,?)", [("20261110", 20000), ("20261111", 20000)])
            c.executemany(
                "INSERT INTO quotes(date,code,name,market,open,high,low,close,change,volume,value,src) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                [("20261110", "2330", "台積電", "TWSE", 100.0, 100.0, 100.0, 100.0, 0.0, 1000000, 100000000, "test"),
                 ("20261110", "2454", "聯發科", "TWSE", 50.0, 50.0, 50.0, 50.0, 0.0, 1000000, 50000000, "test"),
                 ("20261111", "2330", "台積電", "TWSE", 110.0, 110.0, 110.0, 110.0, 10.0, 1000000, 110000000, "test"),
                 ("20261111", "2454", "聯發科", "TWSE", 50.0, 50.0, 50.0, 50.0, 0.0, 1000000, 50000000, "test")],
            )
            c.execute("INSERT INTO paper_nav(book,date,equity,cash,npos,bench,version,cands,halted,peak) "
                      "VALUES(2,'20261110',1.0,1.0,0,1.0,'t',0,0,1.0)")
            c.executemany("INSERT INTO paper_order(book,code,side,sig_date,rule,why,score) VALUES(?,?,?,?,?,?,?)",
                          [(2, "2330", "buy", "20261110", "上車", "", 20.0),
                           (2, "2454", "buy", "20261110", "上車", "", 10.0)])
        paper.step(db, S, "20261111", books=(2,))
        allocs = {r["code"]: r["alloc"] for r in db.q("SELECT code, alloc FROM paper_pos WHERE book=2")}
        self.assertAlmostEqual(allocs["2330"], 0.5, places=6)
        self.assertAlmostEqual(allocs["2454"], 0.5, places=6)

    def test_portfolio_no_intraday_lookahead_on_same_day_buys(self):
        """回溯投資組合同一天開盤買進多檔時，不可偷看前一檔當日收盤價來決定後一檔部位大小。"""
        from twradar.backtest import portfolio

        class H:
            adj = {
                "A": {"20260102": {"open": 100, "close": 100}, "20260105": {"open": 100, "close": 200}, "20260106": {"open": 200, "close": 200}},
                "B": {"20260102": {"open": 100, "close": 100}, "20260105": {"open": 100, "close": 100}, "20260106": {"open": 200, "close": 200}},
            }
        tr = [{"code": "A", "entry": "20260105", "exit": "20260106", "reason": "期末未平倉"},
              {"code": "B", "entry": "20260105", "exit": "20260106", "reason": "期末未平倉"}]
        p = portfolio(tr, H(), ["20260102", "20260105", "20260106"], "20260106", slots=4, fee=0, tax=0)
        # 每檔投入 0.25，各翻倍成 0.50，加上剩餘現金 0.50 → 總資產 1.50（+50%）
        self.assertAlmostEqual(p["total"], 50.0, places=2)

    def test_server_invalid_params_and_body_limits(self):
        """API 數字參數不合法應回 400；過大請求應回 413；非物件 JSON 不應 500。"""
        from unittest.mock import patch
        from twradar.server import App, make_handler
        cfg, db, st = setup_env({}, codes=("2330",))
        app = App(cfg, db, st, start_background=False)
        app.worker.submit = lambda *a, **k: True
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        A = {"Authorization": "Bearer " + cfg.admin_token}
        R = {"Authorization": "Bearer " + cfg.read_token}

        def call(path, method="GET", raw=None, headers=None):
            req = urllib.request.Request(base + path, data=raw, method=method,
                                         headers={"Content-Type": "application/json", **(headers or {})})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read() or b"{}")
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read() or b"{}")
        try:
            self.assertEqual(call("/api/v1/stocks/2330/history?days=abc", headers=R)[0], 400)
            self.assertEqual(call("/api/v1/events?limit=abc", headers=R)[0], 400)
            self.assertEqual(call("/api/v1/backfill", "POST", b'{"days":"abc"}', A)[0], 400)
            self.assertEqual(call("/api/v1/backfill", "POST", b'{"days":true}', A)[0], 400)
            self.assertEqual(call("/api/v1/backfill", "POST", b'{"days":-3}', A)[0], 400)
            self.assertEqual(call("/api/v1/backfill", "POST", b'[]', A)[0], 200)
            with patch("twradar.server.MAX_BODY", 32):
                self.assertEqual(call("/api/v1/backfill", "POST", b'{"days":' + b"1" * 64 + b"}", A)[0], 413)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_breaker_deadlock_recovery(self):
        """回溯熔斷：觸發熔斷 → 全部出清變成現金 → 影子資金曲線回到其高點 −10% 以內後確實恢復上車。"""
        from types import SimpleNamespace
        from twradar.backtest import portfolio
        days = [f"2026{1 + i // 28:02d}{1 + i % 28:02d}" for i in range(60)]
        a = {d: {"open": 100 if i < 11 else 60, "high": 101 if i < 11 else 61,
                 "low": 99 if i < 11 else 59, "close": 100 if i < 11 else 60} for i, d in enumerate(days)}
        # C 於 days[16] 買進：若漲 50%，影子帳（2 份：0.4 投入 C → 0.6，加現金 0.4 → 1.0）回到高點 −0% > −10%
        c_up = {d: {"open": 50 if i < 20 else 75, "high": 51 if i < 20 else 76,
                    "low": 49 if i < 20 else 74, "close": 50 if i < 20 else 75} for i, d in enumerate(days)}
        c_flat = {d: {"open": 50, "high": 51, "low": 49, "close": 50} for d in days}
        b = {d: {"open": 50, "high": 51, "low": 49, "close": 50} for d in days}
        trades = [
            {"code": "A", "entry": days[10], "exit": days[13], "reason": "停損", "score": 10},
            {"code": "C", "entry": days[16], "exit": days[22], "reason": "獲利出場", "score": 10},
            {"code": "B", "entry": days[25], "exit": days[59], "reason": "期末未平倉", "score": 10},
        ]
        # 1. 影子曲線因 C 大漲回到 −10% 以內 → 真實帳（全現金 0.8）於 days[20] 解除熔斷，days[25] 的 B 恢復上車
        h_rec = SimpleNamespace(adj={"A": a, "B": b, "C": c_up}, qd={k: days for k in ("A", "B", "C")})
        res = portfolio(trades, h_rec, days, days[24], 2, 0, 0, rank=True, breaker=True)
        self.assertEqual(res["taken"], 2)          # A + 恢復後的 B
        self.assertEqual(res["haltedSkips"], 1)    # 熔斷期間跳過 C
        self.assertGreater(res["haltDays"], 0)
        # 2. 影子曲線沒漲回 −10% 以內（C 平盤，影子停在 0.80 = −20%）→ 維持熔斷，B 繼續跳過
        h_stay = SimpleNamespace(adj={"A": a, "B": b, "C": c_flat}, qd={k: days for k in ("A", "B", "C")})
        res_stay = portfolio(trades, h_stay, days, days[24], 2, 0, 0, rank=True, breaker=True)
        self.assertEqual(res_stay["taken"], 1)
        self.assertEqual(res_stay["haltedSkips"], 2)

    def test_paper_breaker_shadow_recovery(self):
        """實盤追蹤熔斷端到端：觸發熔斷 → 全部出清變成現金 → 影子曲線回到高點 −10% 以內 → 確實恢復上車成交。"""
        import copy
        from twradar import paper
        days = weekdays(35, "20261120")
        _, db, st = setup_env({}, codes=("2330", "2454", "2317"))
        S = copy.deepcopy(st.get())
        S["watchlist"] = [{"code": cd} for cd in ("2330", "2454", "2317")]
        # 簡化規則：收盤 > 開盤即上車、跌破 −10% 硬停損出場，聚焦驗證熔斷 → 出清 → 影子恢復 → 恢復上車
        S["playbooks"] = {
            "entry": [{"light": "add", "label": "上車", "when": "redVolK"}],
            "hold": [{"light": "exit", "label": "停損", "confirm": 1, "when": "stopLoss"},
                     {"light": "keep", "label": "續抱", "default": True}],
        }
        for p in S["params"]:
            if p["id"] in ("feePct", "taxPct"):
                p["value"] = 0.0
            elif p["id"] == "volRatio":
                p["value"] = 0.5
        # 2 份帳（books=(2,)）：
        # - d0 = days[-7]：預置持有 2330（alloc=0.5, entry=100, cash=0.5），d1 2330 跌到 60（組合 0.8 = −20%）→ 觸發熔斷並下賣單
        # - d2 = days[-5]：2330 開盤 60 賣出（真實帳全現金 0.80, npos=0）；同日 2454 收紅出訊號 → 真實帳熔斷不買，影子帳下買單
        # - d3 = days[-4]：影子帳開盤 100 買進 2454（投入 0.40）；2454 收 135（+35% → 影子淨值 0.4 + 0.54 = 0.94，距高點 −6% > −10%）→ 真實帳解除熔斷並重設高點 0.80
        # - d4 = days[-3]：2317 收紅出訊號 → 真實帳已恢復，下 2317 買單
        # - d5 = days[-2]：2317 開盤 50 成交買進（真實帳確實恢復上車！）
        d0, d1, d2, d3, d4, d5 = days[-7], days[-6], days[-5], days[-4], days[-3], days[-2]
        qrows = []
        prev_c = {"2330": 100.0, "2454": 100.0, "2317": 50.0}
        for d in days:
            # 2330：d0 前 100，d1 起跌至 60（不收紅；帶正確 change 以免被還原為除權息）
            p1 = 100.0 if d <= d0 else 60.0
            qrows.append((d, "2330", "台積電", "TWSE", p1, p1, p1, p1, p1 - prev_c["2330"], 1000000, 100000000, "test"))
            prev_c["2330"] = p1
            # 2454：d2 收紅（98→100）出訊號，d3 開 100 收 135 大漲拉回影子曲線
            if d == d2:
                o2, c2 = 98.0, 100.0
            elif d == d3:
                o2, c2 = 100.0, 135.0
            elif d > d3:
                o2, c2 = 135.0, 135.0
            else:
                o2, c2 = 100.0, 100.0
            qrows.append((d, "2454", "聯發科", "TWSE", o2, max(o2, c2), min(o2, c2), c2, c2 - prev_c["2454"], 1000000, 100000000, "test"))
            prev_c["2454"] = c2
            # 2317：d4 收紅（48→50）出訊號，d5 開 50 讓恢復後的真實帳買進
            o3, c3 = (48.0, 50.0) if d == d4 else (50.0, 50.0)
            qrows.append((d, "2317", "鴻海", "TWSE", o3, max(o3, c3), min(o3, c3), c3, c3 - prev_c["2317"], 1000000, 100000000, "test"))
            prev_c["2317"] = c3
        with db.tx() as c:
            c.executemany("INSERT INTO market(date,taiex) VALUES(?,?)", [(d, 20000) for d in days])
            c.executemany("INSERT INTO quotes(date,code,name,market,open,high,low,close,change,volume,value,src) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", qrows)
            c.execute("INSERT INTO paper_nav(book,date,equity,cash,npos,bench,version,cands,halted,peak) "
                      "VALUES(2,?,1.0,0.5,1,1.0,'t',0,0,1.0)", (d0,))
            c.execute("INSERT INTO paper_pos(book,code,entry_date,entry_px,alloc,score,rule,why,sig_date) "
                      "VALUES(2,'2330',?,100.0,0.5,10.0,'上車','',?)", (d0, days[-8]))
        # d1：2330 大跌觸發熔斷並產生賣單
        paper.step(db, S, d1, books=(2,))
        self.assertEqual(db.one("SELECT halted FROM paper_nav WHERE book=2 AND date=?", (d1,))["halted"], 1)
        # d2：2330 賣出後真實帳全現金、維持熔斷，不買 2454；影子帳買單排入 2454
        paper.step(db, S, d2, books=(2,))
        n2 = db.one("SELECT * FROM paper_nav WHERE book=2 AND date=?", (d2,))
        self.assertEqual(n2["npos"], 0)
        self.assertAlmostEqual(n2["cash"], 0.8, places=6)
        self.assertEqual(n2["halted"], 1)
        self.assertIsNone(db.one("SELECT 1 AS x FROM paper_order WHERE book=2 AND code='2454' AND side='buy'"))
        self.assertIsNotNone(db.one("SELECT 1 AS x FROM paper_shadow_order WHERE book=2 AND code='2454' AND side='buy'"))
        # d3：影子帳買進 2454 並大漲回高點 −6% → 真實帳雖仍為全現金 0.80，仍自動解除熔斷並重設 peak=0.80
        paper.step(db, S, d3, books=(2,))
        n3 = db.one("SELECT * FROM paper_nav WHERE book=2 AND date=?", (d3,))
        self.assertEqual(n3["npos"], 0)
        self.assertEqual(n3["halted"], 0)
        self.assertAlmostEqual(n3["peak"], 0.8, places=6)
        # d4→d5：2317 出訊號，真實帳確實恢復上車買進 2317
        paper.step(db, S, d5, books=(2,))
        bought = db.one("SELECT * FROM paper_log WHERE book=2 AND code='2317' AND side='買進' AND date=?", (d5,))
        self.assertIsNotNone(bought)
        s = paper.summary(db, books=(2,), S=S)["books"][0]
        self.assertFalse(s["halted"])
        self.assertIsNotNone(s["shadowDdPct"])

    def test_paper_disposal_excluded_and_backups(self):
        """次日處置股應直接自買單與候補剔除，由後續非處置股依分數遞補並保留前 3 檔候補；注意股僅加警示不剔除。"""
        import copy
        from twradar import paper
        days = weekdays(20, "20261112")
        d0, d1 = days[-2], days[-1]
        codes = ("2330", "2454", "2317", "2308", "2382", "3008")
        _, db, st = setup_env({}, codes=codes)
        S = copy.deepcopy(st.get())
        S["watchlist"] = [{"code": cd} for cd in codes]
        S["playbooks"] = {
            "entry": [{"light": "add", "label": "上車", "when": "redVolK"}],
            "hold": [{"light": "keep", "label": "續抱", "default": True}],
        }
        for p in S["params"]:
            if p["id"] == "volRatio":
                p["value"] = 0.5
        qrows, irows = [], []
        # 法人 5 日買超分數由高到低：2330(60) > 2454(50) > 2317(40) > 2308(30) > 2382(20) > 3008(10)
        scores = {"2330": 600000, "2454": 500000, "2317": 400000, "2308": 300000, "2382": 200000, "3008": 100000}
        for d in days:
            for cd in codes:
                o, cpx = (98.0, 100.0) if d == d1 else (100.0, 100.0)
                qrows.append((d, cd, f"股{cd}", "TWSE", o, cpx, o, cpx, 0.0, 1000000, 100000000, "test"))
                irows.append((d, cd, scores[cd], 0, 0, "test"))
        with db.tx() as c:
            c.executemany("INSERT INTO market(date,taiex) VALUES(?,?)", [(d, 20000) for d in days])
            c.executemany("INSERT INTO quotes(date,code,name,market,open,high,low,close,change,volume,value,src) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", qrows)
            c.executemany("INSERT INTO inst(date,code,foreign_net,trust_net,dealer_net,src) VALUES(?,?,?,?,?,?)", irows)
            # 1 份帳（book=1）：只有 1 個買進名額；2330 當日公告明日起處置、2454 為注意股
            c.execute("INSERT INTO paper_nav(book,date,equity,cash,npos,bench,version,cands,halted,peak) "
                      "VALUES(1,?,1.0,1.0,0,1.0,'t',0,0,1.0)", (d0,))
        nwd = paper._next_weekday(d1)
        db.put_alerts([
            {"date": d1, "code": "2330", "name": "股2330", "market": "TWSE", "kind": "處置",
             "start": nwd, "end": "20261130", "count": 1, "measure": "每五分鐘撮合", "reason": "連續注意", "src": "test"},
            {"date": d1, "code": "2454", "name": "股2454", "market": "TWSE", "kind": "注意",
             "start": d1, "end": d1, "count": 1, "measure": "", "reason": "週轉率過高", "src": "test"},
        ])
        paper.step(db, S, d1, books=(1,))
        s = paper.summary(db, books=(1,), S=S)["books"][0]
        # 2330 因明日處置被剔除 → 2454（注意股不剔除，附注意警示）遞補成買單；候補為接下來前 3 檔：2317, 2308, 2382
        self.assertEqual([o["code"] for o in s["orders"]], ["2454"])
        self.assertEqual(s["orders"][0]["alert"]["notices10"], 1)
        self.assertEqual([b["code"] for b in s["backups"]], ["2317", "2308", "2382"])
        self.assertEqual([e["code"] for e in s["excluded"]], ["2330"])
        self.assertIsNotNone(s["excluded"][0]["alert"]["disposal"])

    def test_buy_fee_not_double_counted(self):
        """實盤追蹤與回溯模擬傳入持有成本時不可重複計算買進手續費（避免提早觸發硬停損）。"""
        import copy
        from twradar import paper
        from twradar.backtest import BTConfig, History, simulate
        days = weekdays(25, "20261120")
        _, db, st = setup_env({}, codes=("2330",))
        S = copy.deepcopy(st.get())
        # 設定 feePct=2%、taxPct=0%：買 100 跌到 94 時，真實淨報酬 = 94*0.98/(100*1.02)-1 = -9.69%（不該停損）；
        # 若重複扣買進手續費會變成 -11.46% 而誤觸 -10% 硬停損。
        for p in S["params"]:
            if p["id"] == "feePct":
                p["value"] = 2.0
            elif p["id"] == "taxPct":
                p["value"] = 0.0
        # 讓收盤保持在月線之上（避免觸發月線停損），只測硬停損邊界：前 23 天 90、進場日開盤 100 收 94、隔日收 94
        qrows = []
        for i, d in enumerate(days):
            if i < len(days) - 2:
                o = cpx = 90.0
            elif i == len(days) - 2:
                o, cpx = 100.0, 94.0
            else:
                o = cpx = 94.0
            qrows.append((d, "2330", "台積電", "TWSE", o, max(o, cpx), min(o, cpx), cpx, 0.0, 1000000, 100000000, "test"))
        with db.tx() as c:
            c.executemany("INSERT INTO market(date,taiex) VALUES(?,?)", [(d, 20000 + i * 10) for i, d in enumerate(days)])
            c.executemany("INSERT INTO quotes(date,code,name,market,open,high,low,close,change,volume,value,src) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", qrows)
            c.execute("INSERT INTO paper_nav(book,date,equity,cash,npos,bench,version,cands,halted,peak) "
                      "VALUES(10,?,1.0,0.9,1,1.0,'t',0,0,1.0)", (days[-2],))
            c.execute("INSERT INTO paper_pos(book,code,entry_date,entry_px,alloc,score,rule,why,sig_date) "
                      "VALUES(10,'2330',?,100.0,0.1,10.0,'上車','',?)", (days[-2], days[-3]))
        paper.step(db, S, days[-1], books=(10,))
        self.assertIsNone(db.one("SELECT 1 AS x FROM paper_order WHERE book=10 AND code='2330' AND side='sell'"),
                          "真實淨虧損 -9.69% 不應因買進手續費被重複計算而觸發 -10% 停損")
        # 同樣驗證 backtest.simulate：單純停損規則下，94 元不應出場，93 元（-10.65%）才應出場
        P = {**DEFAULT_RULES, **{p["id"]: p["value"] for p in S["params"]}}
        hist = History(db, ["2330"], days[-1], since=days[0])
        S_only_sl = {**S, "playbooks": {
            "entry": [{"light": "add", "label": "上車", "when": "notHolding"}],
            "hold": [{"light": "exit", "label": "停損", "confirm": 1, "when": "stopLoss"},
                     {"light": "keep", "label": "續抱", "default": True}],
        }}
        uni = {days[-3]: {"2330": {"觀察清單"}}}
        tr = simulate(hist, "2330", days[-3:], uni, P, S_only_sl, BTConfig(days[-3], days[-1], days[-1]),
                      {}, None, {d: "多頭" for d in days})
        self.assertEqual(len(tr), 1)
        self.assertEqual(tr[0]["reason"], "期末未平倉")

    def test_paper_summary_alerts_backups_and_cash_weight(self):
        """實盤追蹤 summary 應回傳注意／處置標示、候補上車名單，以及依可用現金計算的每筆買單配置權重。"""
        from twradar import paper
        _, db, st = setup_env({}, codes=("2330", "2454", "2317"))
        d = "20261111"
        with db.tx() as c:
            c.execute("INSERT INTO market(date,taiex) VALUES(?,?)", (d, 20000))
            c.executemany(
                "INSERT INTO quotes(date,code,name,market,open,high,low,close,change,volume,value,src) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                [(d, "2330", "台積電", "TWSE", 1000.0, 1000.0, 1000.0, 1000.0, 0.0, 1000000, 1000000000, "test"),
                 (d, "2454", "聯發科", "TWSE", 1200.0, 1200.0, 1200.0, 1200.0, 0.0, 1000000, 1200000000, "test"),
                 (d, "2317", "鴻海", "TWSE", 200.0, 200.0, 200.0, 200.0, 0.0, 1000000, 200000000, "test")],
            )
            # 10 份帳：總資產 1.0，但現金只剩 0.15（第 1 筆買單佔 0.10，第 2 筆買單受現金限制佔 0.05）
            c.execute("INSERT INTO paper_nav(book,date,equity,cash,npos,bench,version,cands,halted,peak) "
                      "VALUES(10,?,1.0,0.15,8,1.0,'t',3,0,1.0)", (d,))
            c.executemany("INSERT INTO paper_order(book,code,side,sig_date,rule,why,score) VALUES(?,?,?,?,?,?,?)",
                          [(10, "2330", "buy", d, "上車", "法人買", 20.0),
                           (10, "2454", "buy", d, "上車", "法人買", 10.0)])
        db.put_alerts([
            {"date": d, "code": "2330", "name": "台積電", "market": "TWSE", "kind": "處置",
             "start": "20261110", "end": "20261120", "count": 1, "measure": "每五分鐘撮合", "reason": "多次注意", "src": "test"},
            {"date": d, "code": "2317", "name": "鴻海", "market": "TWSE", "kind": "注意",
             "start": d, "end": d, "count": 1, "measure": "", "reason": "漲幅過大", "src": "test"},
        ])
        db.set_setting("paperNames", {"2330": "台積電", "2454": "聯發科", "2317": "鴻海"})
        db.set_setting("paperBackups", {"10": {"date": d, "rows": [
            {"code": "2317", "sig_date": d, "rule": "上車", "why": "法人買", "score": 5.0},
        ]}})
        s = paper.summary(db, books=(10,), S=st.get())["books"][0]
        self.assertEqual([o["code"] for o in s["orders"]], ["2330", "2454"])
        self.assertIsNotNone(s["orders"][0]["alert"]["disposal"])
        self.assertAlmostEqual(s["orders"][0]["weight"], 0.10, places=6)
        self.assertAlmostEqual(s["orders"][1]["weight"], 0.05, places=6)
        self.assertAlmostEqual(s["availCashPct"], 15.0, places=1)
        self.assertEqual(len(s["backups"]), 1)
        self.assertEqual(s["backups"][0]["code"], "2317")
        self.assertEqual(s["backups"][0]["close"], 200.0)
        self.assertEqual(s["backups"][0]["alert"]["notices10"], 1)
        self.assertAlmostEqual(s["feePct"], 0.1425, places=4)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TpexDateIgnoredTests(unittest.TestCase):
    def test_ignored_date_triggers_fallback(self):
        days = weekdays(5, "20261111")
        fx = FakeExchange(days, otc_ok=False)
        _, opts = start_fake(fx)
        from twradar.jobs import Crawler
        cfg, db, st = setup_env(opts)
        cr = Crawler(db, cfg, st, transport=Fetcher(0, "test"))
        tpex = build(["tpex"], cr.f, opts)[0]
        with self.assertRaises(FetchError) as cm:
            tpex.fetch("quotes", days[-3])
        self.assertEqual(cm.exception.kind, "parse")
        run = cr.crawl_day(days[-3], final=False)
        self.assertEqual(run["steps"]["tpex_quotes"]["status"], "fallback")
        # 當天（網站最新一天）直接用官方資料
        self.assertEqual(len(tpex.fetch("quotes", days[-1])["quotes"]), 1)

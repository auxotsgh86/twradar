"""報酬拆解：策略的每日報酬 ＝ α（真本事）＋ β × 0050 每日報酬（跟著大盤）＋ 雜訊。

為什麼要做：組合贏 0050，可能只是「持股比例不同、碰巧時機好」或「承擔了不同的風險」。
迴歸把「跟著大盤動的部分（β）」拿掉，剩下的 α 才是選股與進出時點的貢獻。
- β：大盤漲 1%，策略平均漲幾 %（含現金部位的稀釋；常空手的策略 β 會小於 1）
- α：扣掉 β 之後，每天平均多賺多少（這裡換算成年化 %）
- t 值：α 是不是可能只是運氣。用 Newey–West（HAC）標準誤，容許報酬有自我相關與波動叢聚；|t| ≥ 2 才算有點證據
- β 對等組合：用同樣的 β 持有 0050（其餘放現金、零利率），同期會賺多少——策略要贏它，才算贏得有意義
只用標準函式庫。
"""
from __future__ import annotations

import math


def daily_returns(curve: list) -> dict[str, float]:
    """[(date, value)…] → {date: 當日報酬}（第一天沒有）。"""
    out, prev = {}, None
    for d, v in curve:
        if prev and v and prev[1]:
            out[d] = v / prev[1] - 1
        prev = (d, v)
    return out


def ols_hac(y: list[float], x: list[float], lags: int | None = None) -> dict | None:
    """y = a + b·x + e；回傳 a、b、Newey–West 標準誤、R²、殘差標準差。"""
    n = len(y)
    if n < 20:
        return None
    mx, my = sum(x) / n, sum(y) / n
    sxx = sum((xi - mx) ** 2 for xi in x)
    if sxx <= 0:
        return None
    b = sum((xi - mx) * (yi - my) for xi, yi in zip(x, y)) / sxx
    a = my - b * mx
    e = [yi - a - b * xi for xi, yi in zip(x, y)]
    sst = sum((yi - my) ** 2 for yi in y)
    r2 = 1 - sum(ei * ei for ei in e) / sst if sst > 0 else None
    L = lags if lags is not None else int(4 * (n / 100) ** (2 / 9))
    # (X'X)⁻¹ for X = [1, x]
    s1, sx, sxx2 = n, sum(x), sum(xi * xi for xi in x)
    det = s1 * sxx2 - sx * sx
    inv = ((sxx2 / det, -sx / det), (-sx / det, s1 / det))
    # S = Σ_l w_l Σ_t g_t g_{t-l}' (+ transpose)，g_t = e_t·[1, x_t]
    g = [(ei, ei * xi) for ei, xi in zip(e, x)]
    S = [[0.0, 0.0], [0.0, 0.0]]
    for lag in range(L + 1):
        w = 1.0 if lag == 0 else 1 - lag / (L + 1)
        for t in range(lag, n):
            u, v = g[t], g[t - lag]
            for i in range(2):
                for j in range(2):
                    c = u[i] * v[j]
                    S[i][j] += w * (c if lag == 0 else c + v[i] * u[j])
    # V = inv · S · inv
    M = [[sum(inv[i][k] * S[k][j] for k in range(2)) for j in range(2)] for i in range(2)]
    V = [[sum(M[i][k] * inv[k][j] for k in range(2)) for j in range(2)] for i in range(2)]
    se_a, se_b = math.sqrt(max(V[0][0], 0)), math.sqrt(max(V[1][1], 0))
    sd_e = math.sqrt(sum(ei * ei for ei in e) / max(n - 2, 1))
    return {"n": n, "a": a, "b": b, "seA": se_a, "seB": se_b, "r2": r2, "sdE": sd_e, "lags": L}


def _solve(A: list[list[float]], b: list[float]) -> list[float] | None:
    """高斯消去法解 A·x = b（小矩陣）。"""
    n = len(A)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(M[r][c]))
        if abs(M[p][c]) < 1e-18:
            return None
        M[c], M[p] = M[p], M[c]
        for r in range(n):
            if r != c:
                f = M[r][c] / M[c][c]
                for k in range(c, n + 1):
                    M[r][k] -= f * M[c][k]
    return [M[i][n] / M[i][i] for i in range(n)]


def _inv(A: list[list[float]]) -> list[list[float]] | None:
    n = len(A)
    cols = []
    for j in range(n):
        x = _solve(A, [1.0 if i == j else 0.0 for i in range(n)])
        if x is None:
            return None
        cols.append(x)
    return [[cols[j][i] for j in range(n)] for i in range(n)]


def ols_multi(y: list[float], xs: list[list[float]], lags: int | None = None) -> dict | None:
    """y = a + Σ b_k·x_k + e，Newey–West 標準誤。xs：每個因子一條序列。"""
    n, k = len(y), len(xs) + 1
    if n < 20 + k:
        return None
    X = [[1.0] + [x[t] for x in xs] for t in range(n)]
    XtX = [[sum(X[t][i] * X[t][j] for t in range(n)) for j in range(k)] for i in range(k)]
    inv = _inv(XtX)
    if inv is None:
        return None
    Xty = [sum(X[t][i] * y[t] for t in range(n)) for i in range(k)]
    beta = [sum(inv[i][j] * Xty[j] for j in range(k)) for i in range(k)]
    e = [y[t] - sum(beta[i] * X[t][i] for i in range(k)) for t in range(n)]
    my = sum(y) / n
    sst = sum((v - my) ** 2 for v in y)
    L = lags if lags is not None else int(4 * (n / 100) ** (2 / 9))
    g = [[e[t] * X[t][i] for i in range(k)] for t in range(n)]
    S = [[0.0] * k for _ in range(k)]
    for lag in range(L + 1):
        w = 1.0 if lag == 0 else 1 - lag / (L + 1)
        for t in range(lag, n):
            u, v = g[t], g[t - lag]
            for i in range(k):
                for j in range(k):
                    c = u[i] * v[j]
                    S[i][j] += w * (c if lag == 0 else c + v[i] * u[j])
    M = [[sum(inv[i][m] * S[m][j] for m in range(k)) for j in range(k)] for i in range(k)]
    V = [[sum(M[i][m] * inv[m][j] for m in range(k)) for j in range(k)] for i in range(k)]
    se = [math.sqrt(max(V[i][i], 0)) for i in range(k)]
    return {"n": n, "coef": beta, "se": se, "r2": 1 - sum(v * v for v in e) / sst if sst > 0 else None, "lags": L}


def _compound(rs: list[float]) -> float:
    v = 1.0
    for r in rs:
        v *= 1 + r
    return v - 1


def decompose(curve: list, bench: list, split: str | None = None, window: int = 60,
              extra: dict[str, dict[str, float]] | None = None) -> dict:
    """curve／bench：[(date, value)…]（可以是不同頻率的日期，只取兩邊都有的日子）。
    extra：另外的因子 {名稱: {date: 當日報酬}}（例如股票池等權）；有的話另做多因子拆解。"""
    rs, rb = daily_returns(curve), daily_returns(bench)
    days = sorted(set(rs) & set(rb) & set.intersection(*(set(v) for v in extra.values())) if extra else set(rs) & set(rb))
    parts = {"全期": days}
    if split:
        parts["樣本內"] = [d for d in days if d < split]
        parts["樣本外"] = [d for d in days if d >= split]
    out = {}
    for name, ds in parts.items():
        y, x = [rs[d] for d in ds], [rb[d] for d in ds]
        f = ols_hac(y, x)
        if not f:
            out[name] = {"n": len(ds)}
            continue
        matched = _compound([f["b"] * xi for xi in x])
        out[name] = {
            "n": f["n"], "from": ds[0], "to": ds[-1], "beta": round(f["b"], 3),
            "alphaAnnPct": round(f["a"] * 252 * 100, 2), "tAlpha": round(f["a"] / f["seA"], 2) if f["seA"] else None,
            "r2": round(f["r2"], 3) if f["r2"] is not None else None,
            "irAnn": round(f["a"] / f["sdE"] * math.sqrt(252), 2) if f["sdE"] else None,
            "totalPct": round(_compound(y) * 100, 2), "benchPct": round(_compound(x) * 100, 2),
            "betaMatchedPct": round(matched * 100, 2), "lags": f["lags"]}
        if extra:
            names = list(extra)
            out[name]["extraPct"] = {nm: round(_compound([extra[nm][d] for d in ds]) * 100, 2) for nm in names}
            m = ols_multi(y, [x] + [[extra[nm][d] for d in ds] for nm in names])
            if m:
                c, se = m["coef"], m["se"]
                fitted = _compound([sum(c[1 + j] * f_ for j, f_ in enumerate([xi] + [extra[nm][d] for nm in names]))
                                    for xi, d in zip(x, ds)])
                out[name]["multi"] = {"alphaAnnPct": round(c[0] * 252 * 100, 2), "tAlpha": round(c[0] / se[0], 2) if se[0] else None,
                                      "betas": {"0050": round(c[1], 3), **{nm: round(c[2 + j], 3) for j, nm in enumerate(names)}},
                                      "tBetas": {"0050": round(c[1] / se[1], 2) if se[1] else None,
                                                 **{nm: round(c[2 + j] / se[2 + j], 2) if se[2 + j] else None for j, nm in enumerate(names)}},
                                      "r2": round(m["r2"], 3) if m["r2"] is not None else None,
                                      "factorMatchedPct": round(fitted * 100, 2)}
    # 滾動 β 與 α：看是不是穩定（不是只靠某一段）
    roll_b, roll_a = [], []
    for i in range(window, len(days) + 1, 5):
        ds = days[i - window:i]
        f = ols_hac([rs[d] for d in ds], [rb[d] for d in ds], lags=0)
        if f:
            roll_b.append(f["b"])
            roll_a.append(f["a"] * 252 * 100)
    if roll_b:
        q = lambda xs, p: sorted(xs)[min(len(xs) - 1, int(p * len(xs)))]   # noqa: E731
        out["滾動"] = {"window": window, "n": len(roll_b),
                       "beta": [round(q(roll_b, p), 2) for p in (0.1, 0.5, 0.9)],
                       "alphaAnnPct": [round(q(roll_a, p), 1) for p in (0.1, 0.5, 0.9)],
                       "alphaPositivePct": round(sum(a > 0 for a in roll_a) / len(roll_a) * 100, 1)}
    return out


def render(title: str, d: dict) -> list[str]:
    L = [f"── {title} ──"]
    L.append(f"{'':<6}{'天數':>6}{'β':>7}{'α 年化%':>9}{'α t 值':>8}{'R²':>7}{'策略%':>9}{'0050%':>9}{'β 對等%':>9}")
    for k in ("全期", "樣本內", "樣本外"):
        x = d.get(k)
        if not x:
            continue
        if "beta" not in x:
            L.append(f"{k:<6}{x['n']:>6}  （資料不足 20 天）")
            continue
        L.append(f"{k:<6}{x['n']:>6}{x['beta']:>7}{x['alphaAnnPct']:>+9.2f}{x['tAlpha'] if x['tAlpha'] is not None else '—':>8}"
                 f"{x['r2']:>7}{x['totalPct']:>+9.2f}{x['benchPct']:>+9.2f}{x['betaMatchedPct']:>+9.2f}")
    multi = [(k, d[k]) for k in ("全期", "樣本內", "樣本外") if d.get(k, {}).get("multi")]
    if multi:
        nm = [x for x in multi[0][1]["multi"]["betas"] if x != "0050"]
        L.append(f"兩因子（0050＋{'、'.join(nm)}）：α 是扣掉兩者之後剩下的；因子對等＝用同樣曝險持有兩個因子的報酬")
        L.append(f"{'':<6}{'β 0050':>8}{'β ' + nm[0]:>10}{'α 年化%':>9}{'α t 值':>8}{'R²':>7}{'策略%':>9}"
                 f"{nm[0] + '%':>9}{'因子對等%':>10}")
        for k, x in multi:
            m = x["multi"]
            L.append(f"{k:<6}{m['betas']['0050']:>8}{m['betas'][nm[0]]:>10}{m['alphaAnnPct']:>+9.2f}"
                     f"{m['tAlpha'] if m['tAlpha'] is not None else '—':>8}{m['r2']:>7}{x['totalPct']:>+9.2f}"
                     f"{x['extraPct'][nm[0]]:>+9.2f}{m['factorMatchedPct']:>+10.2f}")
    r = d.get("滾動")
    if r:
        L.append(f"滾動 {r['window']} 日（{r['n']} 段）：β 10/50/90 分位 {r['beta']}；α 年化 10/50/90 分位 {r['alphaAnnPct']}；"
                 f"α 為正的比例 {r['alphaPositivePct']}%")
    return L

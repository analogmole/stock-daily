"""주식 데일리 — 자료 수집 프로그램 (GitHub 에서 하루 네 번 자동 실행)

받는 곳
  국내 전 종목 · 지수   FinanceData/fdr_krx_data_cache (거래소 시세를 날마다 올려 두는 공개 저장소)
  미국 지수 · 환율 등   야후 파이낸스  → 막히면 FRED(미 연준)
  국내 금리             한국은행 ECOS
  코스피 PBR            거래소 정보데이터시스템 → 막히면 마지막 실측의 1주당 순자산으로 추정
  종목 차트             최근은 거래소 자료, 그 이전은 네이버 증권 → 막히면 야후 (한 번 받은 것은 저장해 두고 다시 씀)
  테마                  네이버 증권(모바일) → 막히면 지난번 편입종목으로 계산 → 그것도 없으면 업종 순위
  뉴스                  언론사 RSS (제목 · 링크만)

원칙
  · 칸마다 따로 받는다. 한 곳이 막혀도 나머지는 갱신하고, 막힌 칸은 지난 자료를 날짜와 함께 그대로 둔다.
  · 받은 값이 이상하면(종목 수가 너무 적음, 지수가 0 등) 버린다.
  · site/data.json 은 임시 파일에 다 쓴 뒤 한 번에 바꾼다.
"""
from __future__ import annotations

import csv
import datetime as dt
import email.utils
import html
import io
import json
import math
import os
import re
import subprocess
import sys
import shutil
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import schedule_kr as SK  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "site" / "data.json"
STATE = Path(os.environ.get("STATE_DIR", ROOT / "state"))
KRX_REPO = "https://github.com/FinanceData/fdr_krx_data_cache"
KRX_DIR = Path(os.environ.get("KRX_DIR", ROOT / "krx"))
KST = dt.timezone(dt.timedelta(hours=9))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
      "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8"}

# 내 기준 (바꾸고 싶으면 여기만 고치면 됩니다)
BUY_DROP = {"^KS11": 0.30, "^KQ11": 0.40}   # 직전 최고점에서 이만큼 내려오면 매수선
STRONG_PBR = 0.9                             # 코스피 PBR 이 이 값 이하면 강력 매수
VIX_LEVELS = [30, 20, 12]                    # 30 이상 공포 · 20 이하 안정 · 12 이하 극안정
FX_YEARS = 3                                 # 환율 평균을 내는 기간(년)
MIN_CAP = 3000                               # 상대강도에 넣을 최소 시가총액(억원)
MIN_VALUE = 10                               # 최소 하루 평균 거래대금(억원)
STOCK_DAYS = 1000                            # 종목 차트에 담을 거래일 수 (약 4년)
THEMES = 20                                  # 테마 순위에 담을 개수
SURGE = 2.0                                  # 거래량 급증 배수 (전일의 200%)
LOOKBACK = 21
PERIODS = {"rel3m": 63, "rel6m": 126, "rel9m": 189, "rel12m": 252}
WEIGHTS = {"rel3m": .4, "rel6m": .2, "rel9m": .2, "rel12m": .2}


def log(*a):
    print(*a, flush=True)


def get(url, tries=3, timeout=15, **kw):
    last = None
    h = {**UA, **kw.pop("headers", {})}
    for i in range(tries):
        try:
            r = requests.get(url, headers=h, timeout=timeout, **kw)
            if r.status_code in (400, 401, 403, 404):
                r.raise_for_status()
            r.raise_for_status()
            return r
        except Exception as e:
            last = e
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code in (400, 401, 403, 404):
                break
            time.sleep(1.5 * (i + 1))
    raise last


def rnd(v, d=2):
    v = float(v)
    if not math.isfinite(v):
        raise ValueError("숫자가 아님")
    return round(v, d)


# ===================================================================== 국내 전 종목
def krx_files():
    """공개 저장소에서 필요한 폴더만 받는다."""
    if not (KRX_DIR / ".git").exists():
        subprocess.run(["git", "clone", "--quiet", "--depth", "1", "--filter=blob:none", "--sparse", KRX_REPO, str(KRX_DIR)],
                       check=True, timeout=300)
    subprocess.run(["git", "-C", str(KRX_DIR), "sparse-checkout", "set", "data/listing/krx", "data/index/ks11",
                    "data/index/kq11", "data/index/year_ks11", "data/index/year_kq11", "data/listing/desc"],
                   check=True, timeout=600)
    fs = sorted((KRX_DIR / "data/listing/krx").glob("20*.csv"))
    if len(fs) < 70:
        raise RuntimeError(f"거래소 시세 파일이 너무 적음({len(fs)})")
    return fs


BARS = {}          # 봉차트용 시가 · 고가 · 저가 · 종가
CHART_DAYS = 1250  # 차트에 담을 거래일 수 (약 5년, 480일선까지 그리기 위해)


def load_index(name):
    frames = []
    y = dt.datetime.now(KST).year
    for yy in range(y - 5, y + 1):
        f = KRX_DIR / f"data/index/year_{name}/{yy}.csv"
        if f.exists():
            frames.append(pd.read_csv(f, encoding="utf-8-sig"))
    for f in sorted((KRX_DIR / f"data/index/{name}").glob("20*.csv"))[-15:]:
        try:
            frames.append(pd.read_csv(f, encoding="utf-8-sig"))
        except Exception:
            pass
    d = pd.concat(frames)
    d = d[["Date", "Open", "High", "Low", "Close"]].copy()
    for c in ("Open", "High", "Low", "Close"):
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d = d.dropna(subset=["Close"])
    d = d[d["Close"] > 0].drop_duplicates("Date", keep="last").sort_values("Date")
    s = pd.Series(d["Close"].to_numpy(float), index=pd.to_datetime(d["Date"]))
    if len(s) < 250:
        raise RuntimeError(f"지수 자료 부족 {name}")
    d.index = s.index
    BARS[name] = d[["Open", "High", "Low", "Close"]]
    return s


def load_krx(files, kospi):
    """날짜별 전 종목 파일 → 종목별 표. 거래소 기준가가 전날 종가와 크게 다른 날을 찾아 수정주가로 바꾼다(액면분할 · 권리락)."""
    use = ["Code", "Name", "Market", "Close", "ChagesRatio", "Open", "High", "Low", "Volume", "Amount", "Marcap"]
    days, last = [], None
    want = {d.strftime("%Y-%m-%d") for d in kospi.index[-265:]}
    for f in files:
        if f.stem not in want:
            continue
        d = pd.read_csv(f, encoding="utf-8-sig", usecols=use, dtype={"Code": str})
        for c in use[3:]:
            d[c] = pd.to_numeric(d[c], errors="coerce")
        d = d.dropna(subset=["Close"])
        d = d[d["Close"] > 0].drop_duplicates("Code")
        if len(d) < 1500:
            continue
        d["Date"] = pd.Timestamp(f.stem)
        days.append(d)
        last = d
    if len(days) < 70:
        raise RuntimeError("거래소 시세를 읽은 날이 너무 적음")
    a = pd.concat(days)
    piv = {c: a.pivot(index="Date", columns="Code", values=c) for c in ("Close", "ChagesRatio", "Volume", "Amount", "Open", "High", "Low")}
    close = piv["Close"]
    base = close / (1 + piv["ChagesRatio"] / 100)            # 거래소가 정한 그날의 기준가
    f = base / close.ffill().shift(1)                         # 전날 종가와 6% 넘게 다르면 액면분할 · 권리락
    f = f.where((f - 1).abs() > .06, 1.0).fillna(1.0)
    ses = list(kospi.index)
    for i in range(1, len(close)):                            # 중간에 빠진 거래일이 있으면 이틀 치 등락을 분할로 오해하지 않게
        if ses.index(close.index[i]) - ses.index(close.index[i - 1]) > 1:
            f.iloc[i] = f.iloc[i].where((f.iloc[i] - 1).abs() > .45, 1.0)
    later = f[::-1].cumprod()[::-1].shift(-1).fillna(1.0)     # 그날 뒤에 있었던 조정을 모두 곱함
    adj = close * later
    info = last.set_index("Code")
    info["cap"] = info["Marcap"] / 1e8
    info["mk"] = np.where(info["Market"].str.startswith("KOSDAQ"), "KOSDAQ", info["Market"])
    ok = (info["mk"].isin(["KOSPI", "KOSDAQ"]) & info.index.str.endswith("0")
          & ~info["Name"].str.contains("스팩|기업인수목적", regex=True))
    return {"date": piv["Close"].index[-1], "adj": adj, "piv": piv, "later": later, "vol": piv["Volume"], "amt": piv["Amount"],
            "info": info[ok], "all": info}


def ols(y):
    n = len(y)
    x = np.arange(n, dtype=float)
    sxx = ((x - x.mean()) ** 2).sum()
    b = ((x - x.mean()) * (y - y.mean())).sum() / sxx
    res = y - (y.mean() + b * (x - x.mean()))
    sst = ((y - y.mean()) ** 2).sum()
    return float(b), float(np.clip(1 - (res ** 2).sum() / sst, 0, 1)) if sst > 0 else 0.0


def spark(s):
    s = s.dropna().iloc[-60:]
    return [rnd(v, 1) for v in (s / s.iloc[0] * 100)]


def korea(out):
    files = krx_files()
    ix = {"KOSPI": load_index("ks11"), "KOSDAQ": load_index("kq11")}
    k = load_krx(files, ix["KOSPI"])
    ref = k["date"]
    for m in ix:
        ix[m] = ix[m][ix[m].index <= ref]
        if ix[m].index[-1] != ref:
            raise RuntimeError(f"{m} 지수 날짜({ix[m].index[-1].date()})와 종목 날짜({ref.date()})가 다름")
    for sym, m, nm in (("^KS11", "KOSPI", "코스피"), ("^KQ11", "KOSDAQ", "코스닥")):
        out["cards"][sym] = card(ix[m], nm, 2)
        out["ch"][sym] = chart(ix[m], BUY_DROP[sym], BARS[{"KOSPI": "ks11", "KOSDAQ": "kq11"}[m]])

    adj, vol, amt, info = k["adj"], k["vol"], k["amt"], k["info"]
    big = info[info["cap"] >= MIN_CAP].sort_values("cap", ascending=False)
    val = (amt.iloc[-LOOKBACK:].mean() / 1e8)
    chg = k["all"]["ChagesRatio"]
    rows_a, rows_b = [], []
    mkt = {}
    for m, s in ix.items():
        b, _ = ols(np.log(s.iloc[-LOOKBACK:].to_numpy()))
        mkt[m] = (math.exp(b * LOOKBACK) - 1) * 100
    for code, r in big.iterrows():
        s = adj[code].ffill(limit=1).dropna()
        if len(s) < LOOKBACK + 2 or s.index[-1] != ref or not val.get(code, 0) >= MIN_VALUE:
            continue
        i = ix[r["mk"]].reindex(s.index)
        if i.isna().any():
            s, i = s[i.notna()], i.dropna()
        base = {"i": code, "n": r["Name"], "k": r["mk"], "p": rnd(chg[code]), "c": float(r["Close"]), "s": spark(s)}
        w, wi = s.iloc[-LOOKBACK:].to_numpy(), i.iloc[-LOOKBACK:].to_numpy()
        b, _ = ols(np.log(w))
        rs = w / wi
        ex = (math.exp(b * LOOKBACK) - 1) * 100 - mkt[r["mk"]]
        if b > 0 and ex > 0:
            rows_a.append({**base, "ex": ex, "r2": ols(np.log(rs / rs[0]))[1], "hi": rs[-1] / rs.max()})
        if len(s) >= 70:
            rel = {key: (s.iloc[-1] / s.iloc[-1 - n]) / (i.iloc[-1] / i.iloc[-1 - n]) * 100 - 100
                   for key, n in PERIODS.items() if len(s) > n}
            tw = sum(WEIGHTS[x] for x in rel)
            rows_b.append({**base, "sc": sum(rel[x] * WEIGHTS[x] for x in rel) / tw, "m3": rnd(rel["rel3m"], 1)})
    if len(rows_b) < 100:
        raise RuntimeError("상대강도 계산 종목이 너무 적음")
    A, B = pd.DataFrame(rows_a), pd.DataFrame(rows_b)
    if len(A):
        A["r"] = ((.65 * A.ex.rank(pct=True) + .20 * A.r2.rank(pct=True) + .15 * A.hi.rank(pct=True)) * 100).round().astype(int)
        A["m3"] = A.ex.round(1)
        A = A.assign(z=.65 * A.ex.rank(pct=True) + .20 * A.r2.rank(pct=True) + .15 * A.hi.rank(pct=True)).sort_values("z", ascending=False)
    B["r"] = (B.sc.rank(pct=True) * 98 + 1).round().astype(int)
    B = B.sort_values("sc", ascending=False)
    keep = ["i", "n", "k", "r", "p", "c", "m3", "s"]
    out["rsA"] = A[keep].head(20).to_dict("records") if len(A) else []
    out["rsB"] = B[keep].head(20).to_dict("records")

    # 시장 폭 · 거래량 급증
    codes = [c for c in big.index if adj[c].iloc[-1] == adj[c].iloc[-1]]
    p = chg[codes].dropna()
    ma20 = adj[codes].iloc[-20:].mean()
    out["br"] = {"up": int((p > 0).sum()), "dn": int((p < 0).sum()), "fl": int((p == 0).sum()),
                 "a20": int(round(float((adj[codes].iloc[-1] >= ma20).mean()) * 100))}
    sur = []
    for c in codes:
        a, b = vol[c].iloc[-1], vol[c].iloc[-2]
        if not (b > 0 and a / b >= SURGE):
            continue
        r = info.loc[c]
        o, h, lo, cl = (float(r[x]) for x in ("Open", "High", "Low", "Close"))
        tail = cl > o and lo > 0 and h / lo - 1 >= .1 and h - cl > cl - o
        sur.append({"i": c, "n": r["Name"], "k": r["mk"], "x": rnd(a / b, 1), "p": rnd(chg[c]),
                    "t": "윗꼬리" if tail else "양봉" if cl > o else "음봉"})
    sur.sort(key=lambda z: -z["x"])
    out["surN"], out["sur"] = len(sur), sur[:20]
    out["big"] = [{"i": c, "n": r["Name"], "k": r["mk"], "c": float(r["Close"]), "p": rnd(chg[c])} for c, r in big.head(20).iterrows()]
    now = dt.datetime.now(KST)
    out["live"] = bool(ref.date() == now.date() and now.hour * 60 + now.minute < 15 * 60 + 45)
    out["ref"] = str(ref.date())
    return k


# ===================================================================== 카드 · 차트
def card(s, name, dec):
    s = s.dropna()
    last, prev = float(s.iloc[-1]), float(s.iloc[-2])
    y = s[s.index < pd.Timestamp(s.index[-1].year, 1, 1)]
    return {"n": name, "v": rnd(last, dec), "p": rnd((last / prev - 1) * 100), "c": rnd(last - prev, max(dec, 2)),
            "d": str(s.index[-1].date()), "y": s.index[-1].year, "ytd": rnd((last / y.iloc[-1] - 1) * 100) if len(y) else None}


def chart(s, drop=None, bars=None):
    y = s.iloc[-CHART_DAYS:]
    r = {"d": [t.strftime("%y%m%d") for t in y.index], "c": [rnd(v, 1) for v in y]}
    if bars is not None:
        b = bars.reindex(y.index)
        b = b.where(b > 0)
        o = b["Open"].fillna(y)
        h = pd.concat([b["High"], o, y], axis=1).max(axis=1)      # 고가 · 저가는 항상 몸통을 포함
        lo = pd.concat([b["Low"], o, y], axis=1).min(axis=1)
        r.update(o=[rnd(v, 1) for v in o], h=[rnd(v, 1) for v in h], l=[rnd(v, 1) for v in lo])
    line = s.max() * (1 - drop) if drop else None
    hit = s[(s.index > s.idxmax()) & (s <= line)] if drop else []
    return {**r, "hit": hit.index[0].strftime("%y%m%d") if len(hit) else None, "peak": rnd(s.max()),
            "pd": str(s.idxmax().date()), "from": rnd((s.iloc[-1] / s.max() - 1) * 100),
            "line": rnd(s.max() * (1 - drop), 1) if drop else None}


def krx_pbr():
    """거래소가 발표한 코스피 PBR 최근 두 달 치 (한 번만 묻고, 거절되면 다시 묻지 않는다)"""
    now = dt.datetime.now(KST)
    r = requests.post("https://data.krx.co.kr/comm/bldAttendant/getJsonData.cmd", timeout=20,
                      headers={**UA, "Referer": "https://data.krx.co.kr/contents/MDC/MDI/outerLoader/index.cmd", "X-Requested-With": "XMLHttpRequest"},
                      data={"bld": "dbms/MDC/STAT/standard/MDCSTAT00702", "indTpCd": "1", "indTpCd2": "001",
                            "strtDd": (now - dt.timedelta(days=60)).strftime("%Y%m%d"), "endDd": now.strftime("%Y%m%d")})
    r.raise_for_status()
    rows = []
    for x in r.json().get("output") or []:
        d, c, p = str(x.get("TRD_DD", "")).replace("/", "-"), _n(x.get("CLSPRC_IDX")), _n(x.get("WT_STKPRC_NETASST_RTO"))
        if c and p and .2 < p < 10:
            rows.append((d, c, p))
    if not rows:
        raise RuntimeError("거래소 PBR 응답이 비어 있음")
    return sorted(rows)


def pbr(out):
    """코스피 PBR : 거래소 실측이 있으면 그대로, 없으면 코스피 ÷ 마지막 1주당 순자산(BPS)"""
    j = json.loads((Path(__file__).resolve().parent / "pbr.json").read_text(encoding="utf-8"))
    was = out.get("pbr") or {}
    b = {k: float(v) for k, v in j["bps"].items()}
    ref, last = j["확인일"], float(b[max(b)])
    if was.get("ref", "") > ref:                            # 앞서 거래소에서 받은 값이 더 새것이면 이어서 쓴다
        b.update(was["b"])
        ref, last = was["ref"], float(was["bps"])
    c, src = out["cards"]["^KS11"], "추정"
    try:
        rows = krx_pbr()
        by = {}
        for d, cl, p in rows:
            by.setdefault(d[2:4] + d[5:7], []).append(cl / p)
        new = float(np.median([cl / p for _, cl, p in rows[-5:]]))      # PBR 이 소수 둘째 자리라 닷새 중간값으로
        if not last * .5 < new < last * 2:
            raise RuntimeError(f"1주당 순자산이 지나치게 달라짐({last:.0f} → {new:.0f})")
        b.update({k: rnd(np.median(v)) for k, v in by.items()})
        ref, last = rows[-1][0], new
        b[max(b)] = rnd(new)
        if rows[-1][0] == c["d"]:
            src = "거래소"
    except Exception as e:
        log("  거래소 PBR 실패 → 추정:", repr(e)[:160])
    v = rows[-1][2] if src == "거래소" else c["v"] / last
    out["pbr"] = {"v": rnd(v), "d": c["d"], "bps": rnd(last), "line": rnd(last * STRONG_PBR), "cut": STRONG_PBR,
                  "b": dict(sorted(b.items())), "ref": ref, "src": src}


# ===================================================================== 종목 차트 (종목마다 파일 하나, 화면에서 누를 때만 받음)
DEAD = {}


def hist_naver(code, mk):
    t = get(f"https://fchart.stock.naver.com/sise.nhn?symbol={code}&timeframe=day&count={STOCK_DAYS + 60}&requestType=0", tries=2).content.decode("euc-kr", "ignore")
    rows = re.findall(r'data="(\d{8})\|([\d.]+)\|([\d.]+)\|([\d.]+)\|([\d.]+)\|(\d+)"', t)
    return pd.DataFrame([[float(x) for x in r[1:]] for r in rows], index=pd.to_datetime([r[0] for r in rows]), columns=list("ohlcv"))


def hist_yahoo(code, mk):
    j = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{code}.{'KQ' if mk == 'KOSDAQ' else 'KS'}?range=5y&interval=1d", tries=2).json()
    r = j["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    return pd.DataFrame({a: q[n] for a, n in zip("ohlcv", ("open", "high", "low", "close", "volume"))}, dtype=float,
                        index=[pd.Timestamp(dt.datetime.fromtimestamp(x, KST).date()) for x in r["timestamp"]])


def history(code, mk, fresh=False):
    """오래된 시세. 저장해 둔 것이 있으면 한 달 남짓 그대로 쓴다."""
    f = STATE / "hist" / f"{code}.csv"
    old = None
    if f.exists():
        try:
            old = pd.read_csv(f, index_col=0, parse_dates=True)
            if not fresh and time.time() - f.stat().st_mtime < (30 + int(code[:5], 36) % 15) * 86400:
                return old
        except Exception:
            old = None
    for fn in (hist_naver, hist_yahoo):
        if DEAD.get(fn.__name__, 0) >= 8:                    # 잇달아 막히면 그곳은 그만 묻는다
            continue
        try:
            d = fn(code, mk).dropna(subset=["c"])
            d = d[(d["c"] > 0) & ~d.index.duplicated(keep="last")].sort_index()
            if d.empty:
                raise RuntimeError("자료 없음")
            DEAD[fn.__name__] = 0
            f.parent.mkdir(parents=True, exist_ok=True)
            d.to_csv(f)
            time.sleep(.15)
            return d
        except Exception as e:
            DEAD[fn.__name__] = DEAD.get(fn.__name__, 0) + 1
            if DEAD[fn.__name__] in (1, 8):
                log("  지난 시세 실패:", fn.__name__, code, repr(e)[:120])
    return old


def join(new, old):
    """거래소 자료(최근) 앞에 지난 시세를 이어 붙인다. 겹치는 날의 비율로 액면분할 차이를 맞춘다."""
    if old is None or old.empty:
        return new, True
    both = new.index.intersection(old.index)[:15]
    if len(both) < 5:
        return new, old.index[0] >= new.index[0]
    q = new.loc[both, "c"] / old.loc[both, "c"]
    f = float(q.median())
    if ((q / f - 1).abs() > .03).sum() > 2:
        return new, False
    old = old[(old.index <= new.index[-1]) & ~old.index.isin(new.index)].copy()
    old[list("ohlc")] *= f
    old["v"] /= f
    return pd.concat([old, new]).sort_index(), True


def stock_charts(out, k):
    if k is None:
        raise RuntimeError("국내 시세가 없어 지난 차트를 그대로 둠")
    need = {r["i"] for key in ("rsA", "rsB", "sur", "big") for r in out.get(key, []) if "i" in r}
    need |= {a[2] for key in ("th", "th3") for g in out.get(key, []) for a in g["l"] if len(a) > 2}
    need = sorted(c for c in need if c in k["adj"].columns and c in k["all"].index)
    dst = STATE / "chart"
    dst.mkdir(parents=True, exist_ok=True)

    def one(code):
        p, w, mk = k["piv"], k["later"][code], k["all"].at[code, "mk"]
        d = pd.DataFrame({a: p[n][code] for a, n in zip("ohlcv", ("Open", "High", "Low", "Close", "Volume"))}).dropna(subset=["c"])
        for a in "ohlc":
            d[a] = d[a].where(d[a] > 0, d["c"]) * w
        d["v"] = d["v"].fillna(0) / w
        a, ok = join(d, history(code, mk))
        if not ok:                                            # 저장분과 맞지 않으면 한 번 새로 받아 본다
            a, ok = join(d, history(code, mk, True))
        for c in "ohl":
            a[c] = a[c].where(a[c] > 0, a["c"])
        a["h"], a["l"] = a[list("ohlc")].max(axis=1), a[list("ohlc")].min(axis=1)
        a = a.iloc[-STOCK_DAYS:]
        r = {"i": code, "n": k["all"].at[code, "Name"], "k": mk, "d": [t.strftime("%y%m%d") for t in a.index]}
        r.update({c: [int(round(x)) for x in a[c].fillna(0)] for c in "ohlcv"})
        (dst / f"{code}.json").write_text(json.dumps(r, ensure_ascii=False, separators=(",", ":"), allow_nan=False), encoding="utf-8")
        return len(a) > len(d) or ok and len(d) < 150
    done = []

    def safe(code):
        try:
            return one(code)
        except Exception as e:
            log("  차트 실패:", code, repr(e)[:120])
            return None
    with ThreadPoolExecutor(4) as ex:
        done = list(ex.map(safe, need))
    for f in dst.glob("*.json"):
        if f.stem not in need:
            f.unlink()
    good = sum(x is not None for x in done)
    log(f"  종목 차트 {good}/{len(need)}개, 지난 시세까지 이어진 것 {sum(bool(x) for x in done)}개")
    if good < len(need) * .8:
        raise RuntimeError(f"{len(need)}개 중 {good}개만 만듦")
    if sum(bool(x) for x in done) < len(need) * .6:
        raise RuntimeError("오래된 시세를 받지 못해 최근 것만 표시")


def publish():
    """만들어 둔 종목 차트를 화면 폴더로. 저장소에는 올리지 않아 용량이 늘지 않는다."""
    if (STATE / "chart").is_dir():
        shutil.copytree(STATE / "chart", OUT.parent / "c", dirs_exist_ok=True)


# ===================================================================== 해외 · 환율
def yahoo(sym, rng="3y"):
    last = None
    for host in ("query1", "query2"):
        try:
            j = get(f"https://{host}.finance.yahoo.com/v8/finance/chart/{requests.utils.quote(sym)}?range={rng}&interval=1d", tries=2).json()
            r = j["chart"]["result"][0]
            tz = dt.timezone(dt.timedelta(seconds=r["meta"].get("gmtoffset", 0)))
            t = [pd.Timestamp(dt.datetime.fromtimestamp(x, tz).date()) for x in r["timestamp"]]
            q = r["indicators"]["quote"][0]
            d = pd.DataFrame({"Open": q.get("open"), "High": q.get("high"), "Low": q.get("low"), "Close": q["close"]}, index=t, dtype=float)
            d = d.dropna(subset=["Close"])
            d = d[~d.index.duplicated(keep="last")]
            s, BARS[sym] = d["Close"], d
            if len(s) < 30:
                raise RuntimeError("자료 부족")
            return s
        except Exception as e:
            last = e
    raise last


def fred(sid, years=3):
    start = (dt.date.today() - dt.timedelta(days=366 * years)).isoformat()
    d = pd.read_csv(io.StringIO(get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}&cosd={start}", tries=1, timeout=10).text))
    d.columns = ["d", "v"]
    d["v"] = pd.to_numeric(d["v"], errors="coerce")
    d = d.dropna()
    if d.empty:
        raise RuntimeError("FRED 자료 없음")
    return pd.Series(d["v"].to_numpy(float), index=pd.to_datetime(d["d"]))


WORLD = [("^GSPC", "S&P 500", 2, "SP500"), ("^IXIC", "나스닥", 2, "NASDAQCOM"), ("^DJI", "다우", 2, "DJIA"),
         ("^SOX", "필라델피아 반도체", 2, None), ("KRW=X", "원/달러", 2, "DEXKOUS"), ("^VIX", "VIX", 2, "VIXCLS"),
         ("^TNX", "미국 10년", 3, "DGS10"), ("GC=F", "금", 1, None), ("CL=F", "WTI", 2, "DCOILWTICO")]


def world(out):
    bad = []
    for sym, name, dec, sid in WORLD:
        try:
            BARS.pop(sym, None)
            try:
                s = yahoo(sym, "5y" if sym in ("^GSPC", "^IXIC") else "3y")
            except Exception as e:
                if not sid:
                    raise
                log("  야후 실패 → FRED:", name, type(e).__name__)
                s = fred(sid)
            new = card(s, name, dec)
            old = out["cards"].get(sym)
            if old and old["d"] > new["d"]:            # 대체 자료가 지난 자료보다 오래됐으면 바꾸지 않음
                raise RuntimeError("받은 자료가 더 오래됨")
            if new["v"] <= 0:
                raise RuntimeError("값 이상")
            out["cards"][sym] = new
            if sym in ("^GSPC", "^IXIC"):
                out["ch"][sym] = chart(s, None, BARS.get(sym))
            if sym == "^VIX":
                y = s[s.index >= s.index[-1] - pd.DateOffset(years=1)]
                out["vix"] = {"d": [t.strftime("%y%m%d") for t in y.index], "c": [rnd(v) for v in y], "avg": rnd(s.mean(), 1),
                              "pos": int(round(float((y < s.iloc[-1]).mean()) * 100)), "lv": VIX_LEVELS}
            if sym == "KRW=X":
                w = s[s.index >= s.index[-1] - pd.DateOffset(years=FX_YEARS)]
                out["fx3"] = {"avg": rnd(w.mean(), 1), "hi": rnd(w.max()), "lo": rnd(w.min()), "from": str(w.index[0].date())}
        except Exception as e:
            bad.append(name)
            log("  실패:", name, repr(e)[:120])
        time.sleep(.3)
    if bad:
        raise RuntimeError(", ".join(bad))


def rates(out):
    now = dt.datetime.now(KST)
    base = "https://ecos.bok.or.kr/api/StatisticSearch/sample/json/kr/1/10"
    bad = []

    def ecos(stat, cyc, a, b, item):
        rows = (get(f"{base}/{stat}/{cyc}/{a}/{b}/{item}").json().get("StatisticSearch") or {}).get("row") or []
        if len(rows) < 2:
            raise RuntimeError("ECOS 응답 없음")
        return [[r["TIME"], float(r["DATA_VALUE"])] for r in rows][-2:]
    for key, item in (("3", "010200000"), ("10", "010210000")):
        try:
            out["kb"][key] = ecos("817Y002", "D", (now - dt.timedelta(days=13)).strftime("%Y%m%d"), now.strftime("%Y%m%d"), item)
        except Exception as e:
            bad.append(f"국고채 {key}년")
            log("  실패:", bad[-1], repr(e)[:120])
    try:
        out["kr"] = ecos("722Y001", "M", (now - dt.timedelta(days=270)).strftime("%Y%m"), now.strftime("%Y%m"), "0101000")
    except Exception as e:
        bad.append("한국 기준금리")
        log("  실패:", bad[-1], repr(e)[:120])
    try:
        try:                                                # 뉴욕 연준 공식 자료 → 막히면 FRED
            j = get("https://markets.newyorkfed.org/api/rates/unsecured/effr/last/1.json").json()["refRates"][0]
            lo, hi = float(j["targetRateFrom"]), float(j["targetRateTo"])
            if not 0 <= lo < hi < 25:
                raise RuntimeError("값 이상")
            new = {"DFEDTARL": [j["effectiveDate"], lo], "DFEDTARU": [j["effectiveDate"], hi]}
        except Exception as e:
            log("  뉴욕 연준 실패 → FRED:", repr(e)[:100])
            new = {}
            for sid in ("DFEDTARU", "DFEDTARL"):
                s = fred(sid, 1)
                new[sid] = [str(s.index[-1].date()), float(s.iloc[-1])]
        out["fed"].update(new)
    except Exception as e:
        bad.append("미국 기준금리")
        log("  실패:", bad[-1], repr(e)[:120])
    if bad:
        raise RuntimeError(", ".join(bad))


# ===================================================================== 테마
def _n(v):
    try:
        return float(str(v).replace(",", "").replace("%", "").replace("+", ""))
    except ValueError:
        return None


def naver_members():
    """테마 목록 + 편입종목 (주 1회만 새로 받고 나머지 날은 저장해 둔 것을 쓴다)"""
    f = STATE / "themes.json"
    old = None
    if f.exists():
        try:
            old = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            old = None
    if old and time.time() - old["t"] < 6 * 86400 and len(old["g"]) > 50:
        return old["g"]
    try:
        api = "https://m.stock.naver.com/api/stocks/theme"
        h = {"Referer": "https://stock.naver.com/market/stock/kr/theme/1"}
        groups, seen = [], set()
        for page in range(1, 12):
            try:
                js = get(f"{api}?page={page}&pageSize=100", headers=h, tries=2).json()
            except Exception:
                if page == 1:
                    raise
                break
            got = [g for g in js.get("groups") or [] if str(g.get("no")) not in seen]
            if not got:
                break
            seen |= {str(g["no"]) for g in got}
            groups += got
            time.sleep(.2)
        res, miss = [], 0
        for g in groups:
            try:
                js = get(f"{api}/{g['no']}?page=1&pageSize=100", headers=h, tries=2).json()
                codes = [str(x.get("itemCode") or "")[:6] for x in js.get("stocks") or []]
                if codes:
                    res.append({"n": str(g["name"]).strip(), "c": [c for c in codes if c]})
            except Exception:
                miss += 1
                if miss > 15:
                    raise RuntimeError("편입종목 수집 중단")
            time.sleep(.2)
        if len(res) < 50:
            raise RuntimeError(f"테마가 너무 적음({len(res)})")
        STATE.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"t": time.time(), "g": res}, ensure_ascii=False), encoding="utf-8")
        return res
    except Exception as e:
        log("  네이버 테마 실패:", repr(e)[:160])
        if old:
            log("  → 저장해 둔 편입종목 사용")
            return old["g"]
        raise


def sectors():
    """대체: 거래소 기업 정보의 업종"""
    f = sorted((KRX_DIR / "data/listing/desc").glob("20*.csv"))[-1]
    d = pd.read_csv(f, encoding="utf-8-sig", dtype={"Code": str}, usecols=["Code", "Industry"]).dropna(subset=["Industry"])
    res = []
    for n, g in d.groupby("Industry"):
        if 5 <= len(g) <= 250:
            nm = re.sub(r"\s*(제조업|업)$", "", str(n).split(";")[0].strip()) or str(n)
            res.append({"n": nm, "c": g["Code"].tolist()})
    return res


def themes(out, k):
    if k is None:
        raise RuntimeError("국내 시세가 없어 계산하지 못함")
    try:
        groups, kind = naver_members(), "테마"
    except Exception:
        groups, kind = sectors(), "업종"
    chg, info, adj = k["all"]["ChagesRatio"], k["all"], k["adj"]
    n3 = 63
    base = adj.iloc[-1 - n3]
    r3 = (adj.iloc[-1] / base - 1) * 100
    today, pop = [], []
    for g in groups:
        cs = [c for c in dict.fromkeys(g["c"]) if c in info.index and chg.get(c) == chg.get(c)]
        if len(cs) >= 3:
            p = chg[cs]
            top = p.sort_values(ascending=False).head(3)
            today.append({"n": g["n"], "p": rnd(p.mean()), "u": int((p > 0).sum()), "t": len(cs),
                          "l": [[info.at[c, "Name"], rnd(v), c] for c, v in top.items()]})
        q = [c for c in cs if r3.get(c) == r3.get(c)]
        if len(q) >= 3:
            cap, v = info.loc[q, "Marcap"], r3[q]
            top = v.sort_values(ascending=False).head(3)
            pop.append({"n": g["n"], "p": rnd((cap * v).sum() / cap.sum(), 1), "l": [[info.at[c, "Name"], rnd(x, 1), c] for c, x in top.items()]})
    if len(today) < 5:
        raise RuntimeError("계산된 묶음이 너무 적음")
    today.sort(key=lambda z: -z["p"])
    pop.sort(key=lambda z: -z["p"])
    out.update(th=today[:THEMES], th3=pop[:THEMES], th3d=str(adj.index[-1 - n3].date()), thd=str(k["date"].date()), thk=kind)


# ===================================================================== 뉴스
FEEDS = [("한국경제", "https://www.hankyung.com/feed/finance", False), ("매일경제", "https://www.mk.co.kr/rss/50200011/", False),
         ("연합뉴스", "https://www.yna.co.kr/rss/market.xml", False), ("한국경제", "https://www.hankyung.com/feed/economy", True),
         ("한국경제", "https://www.hankyung.com/feed/international", True)]
KEY = {"코스피": 5, "코스닥": 5, "뉴욕증시": 6, "나스닥": 5, "S&P": 4, "증시": 3, "연준": 5, "FOMC": 6, "금리": 4, "금통위": 6, "한은": 4,
       "환율": 4, "유가": 4, "관세": 4, "반도체": 4, "삼성전자": 3, "SK하이닉스": 3, "하이닉스": 2, "엔비디아": 3, "외국인": 3, "물가": 3, "CPI": 5,
       "고용": 2, "실적": 2, "수출": 2, "급등": 2, "급락": 3, "마감": 3, "사상 최고": 3, "이란": 2, "중국": 1, "AI": 1, "2차전지": 2, "이차전지": 2, "바이오": 1}
DROP = re.compile(r"\[(포토|부고|인사|사설|칼럼|게시판|표)\]|부고|별세|운세|분양|이벤트|무료|리딩방|추천주|클럽|수훈|매수 타이밍|주요공시")


def grams(t):
    t = re.sub(r"\(종합\d?\)|[^가-힣A-Za-z0-9%]", "", t)
    return {t[i:i + 2] for i in range(len(t) - 1)}


def same(a, b):
    """같은 소식을 다룬 제목인지 (두 글자씩 잘라 겹치는 비율)"""
    x, y = grams(a), grams(b)
    return bool(x and y) and len(x & y) / min(len(x), len(y)) >= .36


def news(out):
    now = dt.datetime.now(KST)
    got, err = [], 0
    for src, url, strict in FEEDS:
        try:
            root = ET.fromstring(get(url, tries=2).content)
            for it in root.iter("item"):
                t = re.sub(r"\s+", " ", html.unescape(html.unescape(re.sub(r"<[^>]+>", "", it.findtext("title") or "")))).strip()
                u = (it.findtext("link") or "").strip().replace("http://", "https://", 1)
                try:
                    w = email.utils.parsedate_to_datetime((it.findtext("pubDate") or "").strip())
                    w = (w if w.tzinfo else w.replace(tzinfo=KST)).astimezone(KST)
                except Exception:
                    continue
                age = (now - w).total_seconds() / 3600
                if not t or not u.startswith("https://") or DROP.search(t) or not -1 < age < 40 or ("출발" in t and age > 6):
                    continue
                sc = sum(v for q, v in KEY.items() if q in t)
                if sc < (5 if strict else 2):
                    continue
                got.append((sc - age * .22, {"t": t[:120], "s": src, "u": u, "w": w.strftime("%Y-%m-%d %H:%M")}))
        except Exception as e:
            err += 1
            log("  뉴스 실패:", src, repr(e)[:120])
    got.sort(key=lambda x: -x[0])
    res = []
    for _, a in got:
        if any(a["u"] == b["u"] or same(a["t"], b["t"]) for b in res):
            continue
        res.append(a)
        if len(res) >= 15:
            break
    if len(res) < 3:
        raise RuntimeError("쓸 만한 기사가 부족함")
    out["iss"] = res


# ===================================================================== 한 줄 요약
def headline(out):
    C, now = out["cards"], dt.datetime.now(KST)

    def mv(sym, nm=None, d=2):
        c = C[sym]
        return f"{nm or c['n']} {abs(c['p']):.{d}f}% " + ("상승" if c["p"] > 0 else "하락" if c["p"] < 0 else "보합")
    us = C["^GSPC"]["d"] >= out["ref"]                 # 더 나중에 끝난 장을 앞에
    out["hl"] = f"{mv('^IXIC')}, {mv('^GSPC')}" if us else f"{mv('^KS11')}, {mv('^KQ11')}"
    cand = [(abs(C["CL=F"]["p"]) / 2, mv("CL=F", "유가(WTI)", 1)), (abs(C["^SOX"]["p"]) / 1.6, mv("^SOX", "미국 반도체 지수", 1)),
            (abs(C["KRW=X"]["p"]) / .5, mv("KRW=X", "원/달러 환율", 1)), (abs(C["GC=F"]["p"]) / 1.2, mv("GC=F", "금", 1))]
    t = C["^TNX"]
    if abs(t["c"]) >= .005:
        cand.append((abs(t["c"]) / .05, f"미국 10년 금리 {abs(t['c']):.2f}%p " + ("상승" if t["c"] > 0 else "하락")))
    if C["^VIX"]["v"] >= 25:
        cand.append((3, f"공포지수 {C['^VIX']['v']:.0f}"))
    cand.sort(key=lambda x: -x[0])
    s = (mv("^KS11") + ", " + mv("^KQ11") if us else mv("^IXIC") + ", " + mv("^GSPC")) + ". " + ", ".join(x[1] for x in cand[:2]) + "."
    if not SK.kr_open(now.date()):
        s += f" 오늘은 국내 증시가 쉬고 {SK.next_open(now.date()).month}월 {SK.next_open(now.date()).day}일에 열립니다."
    out["sub"] = s


# ===================================================================== 실행
def main():
    now = dt.datetime.now(KST)
    old = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    out = json.loads(json.dumps(old)) if old else {}
    for key in ("cards", "ch", "kb", "fed"):
        out.setdefault(key, {})
    status, k = {}, None

    def run(name, fn, *a):
        nonlocal out
        snap = json.dumps(out, ensure_ascii=False)
        log("▶", name)
        try:
            r = fn(out, *a)
            json.dumps(out, ensure_ascii=False, allow_nan=False)
            status[name] = ""
            return r
        except Exception as e:
            status[name] = str(e)[:80] or type(e).__name__
            log("  ✕", name, repr(e)[:300])
            if name not in ("해외 지수·환율", "금리"):      # 이 둘은 받은 항목만 갱신 (나머지 항목은 지난 값 유지)
                out = json.loads(snap)
    k = run("국내 종목", korea)
    if "^KS11" in out["cards"]:
        run("코스피 PBR", pbr)
    run("해외 지수·환율", world)
    run("금리", rates)
    run("테마", themes, k)
    run("종목 차트", stock_charts, k)
    publish()
    run("뉴스", news)
    out["cal"] = SK.calendar(now.date(), out)
    run("요약", headline)
    ok = [n for n, e in status.items() if not e and n not in ("요약",)]
    out["bad"] = [n for n, e in status.items() if e]
    if ok:
        out["at"] = now.strftime("%Y-%m-%d %H:%M")
    need = ("cards", "ch", "rsB", "th", "iss", "ref", "hl")
    if any(x not in out for x in need):
        log("처음 실행에 필요한 자료가 모자랍니다:", [x for x in need if x not in out])
        return 1
    txt = json.dumps(out, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(txt, encoding="utf-8")
    os.replace(tmp, OUT)
    log("\n결과")
    for n, e in status.items():
        log(f"  {'○' if not e else '✕'} {n} {e}")
    sm = os.environ.get("GITHUB_STEP_SUMMARY")
    if sm:
        with open(sm, "a", encoding="utf-8") as f:
            f.write("### 주식 데일리 갱신 결과\n\n| 항목 | 결과 |\n|---|---|\n" + "".join(
                f"| {n} | {'갱신됨' if not e else '지난 자료 유지: ' + e} |\n" for n, e in status.items()))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

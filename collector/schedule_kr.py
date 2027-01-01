"""지표 · 시장 일정. 해마다 한 번, 아래 표에 다음 해 날짜를 더하면 됩니다. (모두 한국시간)

  공식 일정 : 한국은행 금통위, 미 연준 FOMC, 미국 고용 · CPI · PPI · PCE
  예정      : 한국 지표는 해마다 거의 같은 발표 관행으로 계산한 날짜라 하루 이틀 바뀔 수 있음
"""
from __future__ import annotations

import calendar as _cal
from datetime import date, timedelta

HOLIDAYS = {  # 국내 증시 휴장 (주말 제외)
    "2027-01-01", "2027-02-08", "2027-02-09", "2027-03-01", "2027-05-05", "2027-05-13", "2027-08-16",
    "2027-09-14", "2027-09-15", "2027-09-16", "2027-10-04", "2027-10-11", "2027-12-27", "2027-12-31"}
US_HOLIDAYS = {"2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18", "2027-07-05",
               "2027-09-06", "2027-11-25", "2027-12-24"}
MPC = ["2027-01-14", "2027-02-25", "2027-04-09", "2027-05-27", "2027-07-15", "2027-08-26", "2027-10-15", "2027-11-25"]
FOMC = [("2027-01-28", "04:00"), ("2027-03-18", "03:00"), ("2027-04-29", "03:00"), ("2027-06-10", "03:00"),
        ("2027-07-29", "03:00"), ("2027-09-16", "03:00"), ("2027-11-18", "04:00")]   # 10월 회의는 금리 결정 없음
JOBS = ["01-08", "02-05", "03-05", "04-02", "05-07", "06-04", "07-02", "08-06", "09-03", "10-08", "11-05", "12-03"]
CPI = ["01-13", "02-11", "03-10", "04-13", "05-12", "06-10", "07-14", "08-11", "09-14", "10-14", "11-10", "12-10"]
PPI = ["01-14", "02-12", "03-12", "04-14", "05-13", "06-11", "07-15", "08-10", "09-10", "10-15", "11-12", "12-15"]
PCE = ["01-28", "02-25", "03-31", "04-29", "05-27", "06-25", "07-29", "08-25", "09-30", "10-28", "11-24", "12-22"]


def kr_open(d):
    return d.weekday() < 5 and d.isoformat() not in HOLIDAYS


def next_open(d):
    d += timedelta(days=1)
    while not kr_open(d):
        d += timedelta(days=1)
    return d


def _nb(d):
    while not kr_open(d):
        d += timedelta(days=1)
    return d


def _wd(d, wd):
    return d + timedelta(days=(wd - d.weekday()) % 7)


def _nth(y, m, wd, n, hol):
    d = _wd(date(y, m, 1), wd) + timedelta(weeks=n - 1)
    while d.weekday() >= 5 or d.isoformat() in hol:
        d -= timedelta(days=1)
    return d


def _ustime(d):
    """미국 동부 08:30 → 한국시간 (3월 둘째 일요일~11월 첫째 일요일은 서머타임)"""
    y = d.year
    a = _wd(date(y, 3, 1), 6) + timedelta(days=7)
    b = _wd(date(y, 11, 1), 6)
    return "21:30" if a <= d < b else "22:30"


def calendar(today, out=None, days=75):
    E, end = [], today + timedelta(days=days)

    def add(d, t, e, c, x="", key=0):
        d = d if isinstance(d, date) else date.fromisoformat(d)
        if today <= d <= end:
            E.append({"d": d.isoformat(), "t": t, "e": e, "c": c, "x": x, "key": key})
    K, U = "한국", "미국"
    kr = (out or {}).get("kr")
    fed = (out or {}).get("fed") or {}
    for d in MPC:
        add(d, "", "금융통화위원회 기준금리 결정", K, f"현재 {kr[-1][1]:.2f}%" if kr else "", 1)
    for d, t in FOMC:
        add(d, t, "FOMC 금리 결정", U, f"현재 {fed['DFEDTARL'][1]:.2f}~{fed['DFEDTARU'][1]:.2f}%" if len(fed) == 2 else "", 1)
    for lst, nm, key in ((JOBS, "고용보고서", 1), (CPI, "소비자물가(CPI)", 1), (PPI, "생산자물가(PPI)", 0), (PCE, "PCE 물가", 1)):
        for i, md in enumerate(lst):
            d = date.fromisoformat("2027-" + md)
            pm = (d.month - 2) % 12 + 1
            add(d, _ustime(d), f"{pm}월 {nm}", U, "", key)
    y, m = today.year, today.month
    for _ in range(5):
        pm = (m - 2) % 12 + 1
        add(date(y, m, 1), "09:00", f"{pm}월 수출입동향", K, "예정", 1)
        d = _wd(date(y, m, 2), 1)
        add(d if d.day <= 6 and kr_open(d) else _nb(date(y, m, 2)), "08:00", f"{pm}월 소비자물가동향", K, "예정", 1)
        add(_nb(_wd(date(y, m, 10), 2)), "08:00", f"{pm}월 고용동향", K, "예정", 0)
        add(_nb(date(y, m, 21)), "09:00", f"{m}월 1~20일 수출", K, "예정", 0)
        if m in (1, 4, 7, 10):
            add(_nb(_wd(date(y, m, 22), 3)), "08:00", f"{(m // 3 - 1) % 4 + 1}분기 GDP 속보", K, "예정", 1)
        q = m in (3, 6, 9, 12)
        add(_nth(y, m, 3, 2, HOLIDAYS), "", "네 마녀의 날 (선물·옵션 동시만기)" if q else "옵션 만기일", K, "", int(q))
        add(_nth(y, m, 4, 3, US_HOLIDAYS), "", "세 마녀의 날 (선물·옵션 동시만기)" if q else "옵션 만기일", U, "", int(q))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    for h in sorted(HOLIDAYS):
        add(h, "", "국내 증시 휴장", K, "", 0)
    if today.month == 1 and today.day < 8:
        add(_nb(date(today.year, 1, 2)), "", "새해 첫 거래일", K, "", 1)
    seen, r = set(), []
    for e in sorted(E, key=lambda e: (e["d"], e["t"] or "00")):
        q = (e["d"], e["e"], e["c"])
        if q not in seen:
            seen.add(q)
            r.append(e)
    return r

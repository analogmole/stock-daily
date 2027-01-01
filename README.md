# 주식 데일리

휴대폰으로 매일 보는 시장 요약 앱입니다. GitHub 가 정해진 시간에 자료를 받아 화면을 새로 올립니다.

- 갱신 시각: 매일 아침 7:13 · 7:43, 평일 오후 4:23 · 5:07 (늦어질 수 있음)
- 바로 갱신: 위쪽 **Actions** → 왼쪽 **주식 데일리 갱신** → **Run workflow**
- 일정 추가: `collector/schedule_kr.py` 위쪽 표 (해마다 한 번, 다음 해 날짜)
- 내 기준 바꾸기: `collector/collect.py` 위쪽 '내 기준' (매수선 −30% · −40%, 환율 3년 평균 등)

| 폴더 | 내용 |
|---|---|
| `collector` | 자료 수집 · 계산 |
| `site` | 휴대폰 화면 (`data.json` 은 자동으로 바뀜) |
| `.github/workflows` | 자동 실행 시각 |

국내 시세는 [FinanceData/fdr_krx_data_cache](https://github.com/FinanceData/fdr_krx_data_cache)를 사용합니다. 개인 참고용이며 투자 권유가 아닙니다.

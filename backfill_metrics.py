"""이미 저장된 data/{date}.json 에 히스토리 지표와 주도 테마를 채워 넣는다.

새 지표(hist_upper_cnt·hist_vol10m_cnt·ma_state·pos_3y)와 themes 는 매일 도는
stock_tracker.py 가 새로 만드는 날부터 들어간다. 이 스크립트는 그 전에 쌓인
최근 며칠치를 같은 기준으로 한 번에 채워, 사이트를 열자마자 보이게 한다.
(네트워크를 쓰지 않는다 — data/history/{code}.json 만 읽는다.)

usage:
  python backfill_metrics.py                 # dates.json 기준 최근 7거래일
  python backfill_metrics.py --days 10       # 최근 10거래일
  python backfill_metrics.py 20261204 20261210
  python backfill_metrics.py --no-push       # 커밋만 하고 푸시하지 않는다
"""
import argparse
import json
import os

import stock_tracker as st


def fill(date):
    path = os.path.join('data', f'{date}.json')
    if not os.path.exists(path):
        print(f"  {date} — 파일 없음, 건너뜀")
        return False
    with open(path, 'r', encoding='utf-8') as f:
        payload = json.load(f)
    stocks = payload.get('stocks') or []
    st.attach_history_metrics(stocks, date)
    themes = st.extract_themes(stocks)
    payload['stocks'] = stocks
    payload['themes'] = themes
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False)
    states = {}
    for s in stocks:
        states[s.get('ma_state') or '—'] = states.get(s.get('ma_state') or '—', 0) + 1
    print(f"  {date} — {len(stocks)}종목 / 테마 {len(themes)}개: "
          + (', '.join(f"{t['name']}({t['count']})" for t in themes) or '없음'))
    print(f"    이평선/바닥: " + ', '.join(f"{k} {v}" for k, v in
          sorted(states.items(), key=lambda kv: -kv[1])))
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('dates', nargs='*', help='YYYYMMDD (없으면 dates.json 최근 N일)')
    ap.add_argument('--days', type=int, default=7)
    ap.add_argument('--no-push', action='store_true')
    args = ap.parse_args()

    dates = args.dates
    if not dates:
        with open('data/dates.json', 'r', encoding='utf-8') as f:
            dates = json.load(f)[:args.days]

    print(f"지표·테마 백필: {', '.join(dates)}")
    changed = [d for d in dates if fill(d)]
    if not changed:
        print("채울 파일이 없습니다")
        return

    os.system('git add -A')
    if os.system('git diff --staged --quiet') == 0:
        print('커밋할 변경 없음')
        return
    os.system(f'git commit -m "data: {changed[0]}~{changed[-1]} 히스토리 지표·주도 테마 백필"')
    if not args.no_push:
        os.system('git push origin main')


if __name__ == '__main__':
    main()

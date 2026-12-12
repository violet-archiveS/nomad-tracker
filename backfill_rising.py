"""이미 저장된 data/{date}.json 의 market_summary 에 '필터 통과 상승 종목 공통 재료'를 채운다.

새로 도는 stock_tracker.py 는 이 값을 처음부터 넣지만, 이미 쌓인 날짜에는 없어서
사이트가 그날그날 계산으로 때우고 있었다. 네트워크 없이 저장된 stocks 의
change·today_materials 만 다시 세어 채운다.

usage:
  python backfill_rising.py                 # data/*.json 전부
  python backfill_rising.py 20261208 20261211
  python backfill_rising.py --materials 20261204 20261207   # 재료 태그까지 다시 뽑는다
  python backfill_rising.py --no-push
"""
import argparse
import glob
import json
import os

import stock_tracker as st

SKIP = {'dates.json', 'event_news_cache.json'}


def fill(path, materials=False):
    with open(path, 'r', encoding='utf-8') as f:
        payload = json.load(f)
    if not isinstance(payload, dict) or 'stocks' not in payload:
        return None
    stocks = payload.get('stocks') or []
    changed = False
    if materials:
        # 저장된 뉴스 제목에서만 다시 뽑는다(네트워크 없음). 예전 파일에는 이 값이 없다.
        for s in stocks:
            got = st.extract_materials(
                [n.get('title') for n in (s.get('news') or [])], s.get('name'))
            if s.get('today_materials') != got:
                s['today_materials'] = got
                changed = True
    ms = payload.get('market_summary') or {}
    res = st.rising_material_counts(stocks)
    if (ms.get('rising_materials') == res['items']
            and ms.get('rising_stock_count') == res['rising_stock_count']
            and not changed):
        return None
    ms['rising_stock_count'] = res['rising_stock_count']
    ms['rising_materials'] = res['items']
    payload['market_summary'] = ms
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False)
    return f"{len(stocks)}종목 중 상승 {res['rising_stock_count']} — " + \
        ', '.join(f"{m['label']}({m['count']})" for m in res['items'][:5])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('dates', nargs='*', help='YYYYMMDD (없으면 data/*.json 전부)')
    ap.add_argument('--no-push', action='store_true')
    ap.add_argument('--materials', action='store_true',
                    help='저장된 뉴스에서 today_materials 도 다시 뽑는다')
    args = ap.parse_args()

    if args.dates:
        paths = [os.path.join('data', f'{d}.json') for d in args.dates]
    else:
        paths = sorted(glob.glob(os.path.join('data', '*.json')))

    done = []
    for path in paths:
        if not os.path.exists(path) or os.path.basename(path) in SKIP:
            continue
        info = fill(path, materials=args.materials)
        if info:
            done.append(os.path.basename(path))
            print(f"  {os.path.basename(path)} — {info}")
    print(f"✓ {len(done)}개 파일 갱신")
    if not done:
        return

    os.system('git add -A')
    if os.system('git diff --staged --quiet') == 0:
        print('커밋할 변경 없음')
        return
    os.system('git commit -m "data: 시황에 필터 통과 상승 종목 공통 재료 채움"')
    if not args.no_push:
        os.system('git push origin main')


if __name__ == '__main__':
    main()

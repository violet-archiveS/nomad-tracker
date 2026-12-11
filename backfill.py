"""빠진 거래일 데이터 백필 + 비어 있는 뉴스 재수집.

usage:
  python backfill.py dates 20260526 20261203        # 그 기간에서 빠진 거래일을 채운다
  python backfill.py dates 20260526 20261203 --dry  # 실제로 채우지 않고 대상만 보여준다
  python backfill.py news                           # news가 비어 있는 기존 파일의 뉴스를 다시 받는다
  python backfill.py news --limit 5                 # 오래된 파일부터 5개만

- 거래일 판정은 KRX 원본 캐시(fdr_krx_data_cache)로 한다. 캐시는 휴장일에도 파일이
  있지만 종가가 전부 '-'라서, 종가가 숫자인 행이 하나도 없으면 휴장일로 본다.
- --no-push 를 주면 커밋만 하고 푸시하지 않는다.
"""
import argparse
import glob
import json
import os
from datetime import datetime, timedelta

import pandas as pd

import stock_tracker as st

DATA_DIR = 'data'


def krx_has_trading(day):
    """그 날짜 KRX 캐시에 실제 체결(종가 숫자)이 있는지."""
    raw = st._read_krx_cache(datetime.strptime(day, '%Y%m%d'))
    if raw is None or len(raw) == 0 or 'Close' not in raw.columns:
        return False
    close = pd.to_numeric(raw['Close'], errors='coerce')
    return int(close.notna().sum()) > 0


def data_days():
    return {os.path.basename(f)[:8] for f in glob.glob(os.path.join(DATA_DIR, '2026*.json'))}


def missing_days(start, end):
    have = data_days()
    day, out = start, []
    while day <= end:
        stamp = day.strftime('%Y%m%d')
        if day.weekday() < 5 and stamp not in have:
            out.append(stamp)
        day += timedelta(days=1)
    return out


def git_commit_push(message, push=True):
    os.system('git add -A')
    if os.system(f'git diff --staged --quiet') == 0:
        print('커밋할 변경 없음')
        return
    os.system(f'git commit -m "{message}"')
    if push:
        os.system('git push origin main')


def backfill_dates(start, end, push=True, dry=False):
    days = missing_days(start, end)
    print(f"기간 {start:%Y%m%d}~{end:%Y%m%d} 빠진 평일 {len(days)}일: {', '.join(days)}")

    filled, holidays = [], []
    for stamp in days:
        if not krx_has_trading(stamp):
            holidays.append(stamp)
            print(f"  - {stamp} 휴장일(체결 없음) → 건너뜀")
            continue
        if dry:
            print(f"  + {stamp} 백필 대상")
            filled.append(stamp)
            continue
        print(f"\n=== {stamp} 백필")
        st.run(stamp, push=False)
        filled.append(stamp)

    print(f"\n백필 {'대상' if dry else '완료'} {len(filled)}일: {', '.join(filled)}")
    if holidays:
        print(f"휴장일로 건너뜀 {len(holidays)}일: {', '.join(holidays)}")
    if filled and not dry:
        git_commit_push(f"data: 누락 거래일 {len(filled)}일 백필 ({start:%Y%m%d}~{end:%Y%m%d})", push)
    return filled


def refill_news(push=True, limit=None, commit=True, date_from=None, date_to=None):
    paths = sorted(glob.glob(os.path.join(DATA_DIR, '2026*.json')))
    targets = []
    for path in paths:
        with open(path, encoding='utf-8') as f:
            doc = json.load(f)
        if date_from and doc['date'] < date_from:
            continue
        if date_to and doc['date'] > date_to:
            continue
        todo = [s for s in doc.get('stocks', []) if not s.get('news')]
        if todo:
            targets.append((path, doc, todo))
    if limit:
        targets = targets[:limit]
    total = sum(len(t[2]) for t in targets)
    print(f"뉴스가 빈 종목이 있는 파일 {len(targets)}개 / 대상 종목 {total}개")

    for path, doc, todo in targets:
        day = doc['date']
        print(f"\n=== {day} ({len(todo)}종목)")
        filled = 0
        for i, stock in enumerate(todo):
            news = st.get_news(stock['name'], day)
            stock['news'] = news
            filled += 1 if news else 0
            print(f"  [{i+1}/{len(todo)}] {stock['name']} — {len(news)}건")
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(doc, f, ensure_ascii=False)
        print(f"  ✓ {path} 뉴스 {filled}/{len(todo)}종목 채움")

    if targets and commit:
        git_commit_push(f"data: {len(targets)}개 파일 빈 뉴스 재수집", push)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=['dates', 'news'])
    parser.add_argument('start', nargs='?')
    parser.add_argument('end', nargs='?')
    parser.add_argument('--dry', action='store_true')
    parser.add_argument('--no-push', action='store_true')
    parser.add_argument('--no-commit', action='store_true')
    parser.add_argument('--limit', type=int)
    parser.add_argument('--from', dest='date_from')
    parser.add_argument('--to', dest='date_to')
    args = parser.parse_args()

    if args.mode == 'dates':
        if not args.start or not args.end:
            parser.error('dates 모드에는 시작일과 종료일이 필요합니다 (예: 20260526 20261203)')
        backfill_dates(datetime.strptime(args.start, '%Y%m%d'),
                       datetime.strptime(args.end, '%Y%m%d'),
                       push=not args.no_push, dry=args.dry)
    else:
        refill_news(push=not args.no_push, limit=args.limit, commit=not args.no_commit,
                    date_from=args.date_from, date_to=args.date_to)

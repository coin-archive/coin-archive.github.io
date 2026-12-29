#!/usr/bin/env bash
# GitHub Actions '노션 → 사이트 업데이트' 버튼이 실행하는 셸 단계.
#  1) scripts/sync_notion.py 로 노션 데이터를 읽어 data.js 갱신(내용이 같으면 파일 유지)
#  2) data.js 가 바뀐 경우에만 커밋하고 origin main 으로 푸시
set -euo pipefail
cd "$(dirname "$0")/.."

python3 scripts/sync_notion.py data.js

if git diff --quiet -- data.js; then
  echo "data.js 변경 없음 — 커밋하지 않습니다."
  exit 0
fi

git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
git add data.js
git commit -m "노션 데이터 자동 동기화"
git pull --rebase origin main
git push

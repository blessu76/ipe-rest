#!/usr/bin/env bash
# 배포용 _site 만들기: 사이트에 필요 없는 개발 자원(scripts/ tests/ vendor/ .github/ *.md .git*)은 제외한다.
# 빌드 뒤 scripts/adsense.json 의 게시자 ID 가 있으면 _site 의 모든 HTML 의 </head> 앞에 애드센스 소유 확인
# 메타 태그를 1개 넣는다(scripts/adsense_meta.py). 값이 비면 아무것도 바꾸지 않고, 형식이 틀리거나 설정이
# 없거나 JSON 이 깨지면 빌드를 멈춘다.
# 사용: scripts/build_site.sh [출력폴더(기본 _site)]
set -euo pipefail
cd "$(dirname "$0")/.."
OUT="${1:-_site}"
rm -rf "$OUT"
mkdir -p "$OUT"
rsync -a \
  --exclude='/_site/' \
  --exclude='/scripts/' \
  --exclude='/tests/' \
  --exclude='/vendor/' \
  --exclude='/.github/' \
  --exclude='/.git' \
  --exclude='/.gitignore' \
  --exclude='*.md' \
  --exclude='.DS_Store' \
  ./ "$OUT"/
python3 scripts/adsense_meta.py "$OUT" --config scripts/adsense.json

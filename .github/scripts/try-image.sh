#!/usr/bin/env bash
# Starts an image and looks whether it does what it is for: the browser the
# Amazon module needs opens a page, and the app answers. Used before an image
# is published, and for pull requests that change what the image is built from.
set -euo pipefail
image=${1:?the image to try}

docker run --rm "$image" python -c "
from playwright.sync_api import sync_playwright
with sync_playwright() as pw:
    browser = pw.chromium.launch()
    page = browser.new_page()
    page.set_content('<p>ok</p>')
    assert page.inner_text('p') == 'ok'
    browser.close()
print('browser ok')
"

docker run -d --name candidate -p 8000:8000 "$image" > /dev/null
trap 'docker rm -f candidate > /dev/null' EXIT
for attempt in $(seq 1 30); do
  if curl -fsS -o /dev/null http://127.0.0.1:8000/api/meta && curl -fsS -o /dev/null http://127.0.0.1:8000/; then
    echo "app ok"
    exit 0
  fi
  sleep 2
done
docker logs candidate
exit 1

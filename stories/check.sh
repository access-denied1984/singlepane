#!/usr/bin/env bash
# The story tests: install the locked packages, build the stories, run them in a browser.
# CI and the machine check both call this file.
set -euo pipefail

if ! command -v node >/dev/null 2>&1; then
    echo "Node 24 is needed for the story tests: node not found" >&2
    exit 1
fi

cd "$(dirname "${BASH_SOURCE[0]}")"
npm ci
# system packages need root: only the CI runner installs them
npx playwright install ${GITHUB_ACTIONS:+--with-deps} chromium
npm run test-storybook

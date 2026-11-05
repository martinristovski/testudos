#!/usr/bin/env bash
# Install the built wheel the way a user would, then run it end to end.
#
#   scripts/install_check.sh <resolution> <python>
#
# Called by .github/workflows/install-check.yml once per resolution, after
# `uv build --wheel --out-dir dist`. testudos' declared requirements are passed
# as direct ones: with only the wheel direct, `lowest-direct` lowers testudos
# and nothing else.
set -euo pipefail

resolution=$1
python=$2
root=$(pwd)
wheel=$(ls "$root"/dist/testudos-*.whl)

mapfile -t requirements < <(python3 -c '
import tomllib
project = tomllib.load(open("pyproject.toml", "rb"))["project"]
for r in project["dependencies"] + project["optional-dependencies"]["coverage"]:
    print("--with=" + r)
')
# The other resolution's install, if it ran first.
uv tool uninstall testudos > /dev/null 2>&1 || true
uv tool install --python "$python" --resolution "$resolution" \
  "${requirements[@]}" "testudos[coverage] @ file://$wheel"
# What was resolved, for the log: the point of this check.
uv pip list --python "$(uv tool dir)/testudos/bin/python"

cd "$root/.github/smoke-project"
rm -rf .testudos results.json
testudos --help > /dev/null
testudos versions --format json --offline
testudos run --python 3.12 --dry-run
# Two versions: the suite covers one branch on each side of 3.13, so only the
# combined report reaches 100%.
testudos run --python 3.12 --python 3.13 --coverage --coverage-fail-under 100 \
  --junit-xml .testudos/junit --format json --output results.json
python3 -c "import json; d = json.load(open('results.json')); assert d['success'], d"
test -f .testudos/junit/3.12.xml
test -f .testudos/junit/3.13.xml

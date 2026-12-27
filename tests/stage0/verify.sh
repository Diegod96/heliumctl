#!/bin/sh
set -eu
cd "$(dirname "$0")"
export PYTHONDONTWRITEBYTECODE=1
npm ci --ignore-scripts --no-fund --no-audit
npm test
(
    cd host
    cargo fmt --check
    cargo clippy --locked --all-targets -- -D warnings
    cargo test --locked
    cargo build --locked
)
swiftc consent.swift -o dist/consent
python3 -m unittest discover -v

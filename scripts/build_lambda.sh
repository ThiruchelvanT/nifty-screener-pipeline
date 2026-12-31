#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_DIR="$ROOT_DIR/.build/lambda_pkg"
OUT_ZIP="$ROOT_DIR/dist/sniper_lambda.zip"

rm -rf "$BUILD_DIR" "$OUT_ZIP"
mkdir -p "$BUILD_DIR" "$ROOT_DIR/dist"

echo "Installing Linux x86_64 (Python 3.12) wheels for AWS Lambda..."
python3 -m pip install \
  --platform manylinux2014_x86_64 \
  --implementation cp \
  --python-version 3.12 \
  --only-binary=:all: \
  --upgrade \
  --target "$BUILD_DIR" \
  "numpy>=1.26,<2.2" \
  "pandas>=2.1,<2.3" \
  "SQLAlchemy>=2.0,<2.1" \
  "pg8000>=1.31" \
  "requests>=2.31"

echo "Copying oracle_core and Silver intraday modules..."
cp -R "$ROOT_DIR/oracle_core" "$BUILD_DIR/oracle_core"
mkdir -p "$BUILD_DIR/pipelines/silver"
touch "$BUILD_DIR/pipelines/__init__.py" "$BUILD_DIR/pipelines/silver/__init__.py"
cp "$ROOT_DIR/pipelines/silver/intraday_transforms.py" "$BUILD_DIR/pipelines/silver/"
cp "$ROOT_DIR/pipelines/silver/lambda_sniper.py" "$BUILD_DIR/pipelines/silver/"

# Strip caches/tests to keep deployment zip lean
find "$BUILD_DIR" -type d -name "__pycache__" -exec rm -rf {} +
find "$BUILD_DIR" -type d -name "*.dist-info" -exec rm -rf {} +

(cd "$BUILD_DIR" && zip -qr "$OUT_ZIP" .)
echo "Built $OUT_ZIP ($(du -h "$OUT_ZIP" | cut -f1))"

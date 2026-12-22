$ErrorActionPreference = "Stop"
uv run pytest -q -p no:cacheprovider
exit $LASTEXITCODE

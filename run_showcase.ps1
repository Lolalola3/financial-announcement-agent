$ErrorActionPreference = "Stop"
uv run announcement-agent doctor
uv run announcement-agent demo --offline
uv run announcement-agent retrieval-build --tokenizer bigram
uv run announcement-agent retrieval-search "OLED"

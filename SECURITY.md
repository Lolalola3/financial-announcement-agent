# Security policy

Do not commit API keys, cookies, authentication headers, local model profiles,
raw private documents, or production databases. Live model credentials must be
provided through `DEEPSEEK_API_KEY` or the gitignored `config/llm.local.toml`.

For a suspected vulnerability, open a private GitHub security advisory rather
than a public issue. Include a minimal reproduction without credentials or
announcement full text.

This repository processes public disclosure documents as untrusted input. The
LLM boundary has no tools and cannot write files, access the database, or browse
the network.

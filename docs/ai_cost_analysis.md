# CashProof — Historical OpenAI AI Parsing Cost Analysis

Scenario: **12 bank statement PDFs × 30 pages each**, parsed by
`analyzer/parsers/pdf_parser.py`.

> The active PDF parser now uses Anthropic Claude (`ANTHROPIC_API_KEY` and
> `CLAUDE_MODEL`). The OpenAI pricing and estimates below are historical
> reference only and must not be used to estimate Claude costs. OpenAI code
> remains commented in the parser for rollback.

## Runtime usage logging

Each successful Claude Messages API response writes a `[CLAUDE_USAGE]` line to
the application server's stdout/log stream. It includes input, output, and total
tokens plus the estimated input, output, and combined cost in USD; prompt text
and credentials are not logged. No usage data is displayed in the UI.

The estimate uses Anthropic's published API rates checked on 2026-12-04:

| Model ID | Input / million tokens | Output / million tokens |
|---|---:|---:|
| `claude-sonnet-5-5` | $2 | $10 |
| `claude-haiku-4-5` | $1 | $5 |
| `claude-haiku-5-5` (up to 100K input tokens) | $0.10 | $0.50 |
| `claude-haiku-5-5` (over 100K input tokens) | $0.50 | $2.50 |

This request path does not enable prompt caching. If `CLAUDE_MODEL` is changed
to a model without configured rates, token counts are still logged but cost is
marked unavailable rather than guessed. Actual billed amounts can differ due
to pricing changes, discounts, or account-specific terms; see
[Anthropic pricing](https://platform.claude.com/docs/en/about-claude/pricing).

The parser allows up to **32,768 output tokens per API response**. This is a
per-call limit, not a shared budget across uploaded files; adding more files
does not require multiplying it. The configured Haiku 4.5 model supports up
to 64K output tokens (Sonnet 5.5 supports 128K). The cap only allows longer
responses and does not itself incur charges for unused tokens.
`CLAUDE_MAX_TOKENS` can override the default.

## 1. System Overview

Two AI tasks per PDF:

| Task | Description | Calls per file |
|---|---|---|
| Metadata extraction | Bank name, account number, dates, balances | 1 |
| Transaction extraction | Chunked at 5 pages/call (`PDF_PAGE_CHUNK_SIZE`) | ceil(30/5) = 6 |

- Text-mode: 7 calls/file → 84 calls for 12 files
- Vision-mode (scanned): 31 calls/file → 372 calls for 12 files

## 2. Model Pricing (per 1M tokens)

| Model | Input | Output | Cached input |
|---|---|---|---|
| GPT-5.5 | $5.00 | $30.00 | ~$1.25 |
| GPT-4.1 | $2.00 | $8.00 | ~$0.50 |
| GPT-4.1 mini | $0.40 | $1.60 | ~$0.10 |

> Verify against the current OpenAI / Azure OpenAI pricing page before relying on these.

## 3. Token Estimates (per 30-page file)

| Mode | Calls | Input tokens | Output tokens |
|---|---|---|---|
| Text PDF | 7 | 32,480 | 7,400 |
| Vision PDF (~1,600 tokens/page @150 DPI) | 31 | ~64,000 | ~36,200 |

## 4. Per-File Cost

| Mode | GPT-5.5 | GPT-4.1 | GPT-4.1 mini |
|---|---|---|---|
| Text | $0.384 | $0.124 | $0.025 |
| Vision | $1.406 | $0.418 | $0.084 |

## 5. Total for 12 Files (base)

| Scenario | GPT-5.5 | GPT-4.1 | GPT-4.1 mini |
|---|---|---|---|
| All text | $4.61 | $1.49 | $0.30 |
| All vision | $16.87 | $5.01 | $1.00 |
| Mixed 50/50 | $10.74 | $3.25 | $0.65 |

## 6. Final Cost with +30% Overhead

Overhead: retries (+15%), suspicious-page reprocessing (+10%), chunk-truncation fallback (+5%).
INR at ₹84/USD.

| Scenario | GPT-5.5 | GPT-4.1 | GPT-4.1 mini |
|---|---|---|---|
| All text | $5.99 (₹503) | $1.94 (₹163) | $0.39 (₹33) |
| All vision | $21.93 (₹1,842) | $6.51 (₹547) | $1.30 (₹109) |
| Mixed | $13.96 (₹1,173) | $4.23 (₹355) | $0.85 (₹71) |

## 7. Savings vs GPT-5.5

| Scenario | GPT-4.1 | GPT-4.1 mini |
|---|---|---|
| All text | ~68% | ~93.5% |
| All vision | ~70% | ~94% |
| Mixed | ~70% | ~94% |

## 8. Assumptions & Caveats

- Same token counts used for all models; only pricing changes.
- GPT-5.5 may bill hidden reasoning tokens, so real savings with GPT-4.1 could be larger.
- Image token counts may differ per model; confirm with real usage data.
- These historical estimates assumed `AzureOpenAI` (`AZURE_OPENAI_API_KEY`,
  `AZURE_OPENAI_ENDPOINT`, and `OPENAI_MODEL`). They no longer describe the active parser.
- The active model is selected with `CLAUDE_MODEL`; confirm current Anthropic pricing separately.
- Validate extraction accuracy on sample statements, especially scanned PDFs with mini.
- GPT-5.5 retirement (Oct 14, 2026) per the original analysis — migration recommended.

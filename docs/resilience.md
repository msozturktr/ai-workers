# Resilience and provider notes

- 429, 5xx and timeouts are retried up to 4 times, honouring `Retry-After` and otherwise
  backing off exponentially. Errors that OpenRouter returns inside an HTTP 200 body count as
  failures.
- When a role's provider fails (missing key, input too large, error), the job falls back to the
  other providers. In a `fanout`, one failing job never affects the others.
- Groq's per-model token bucket is tracked in the server and synced from the
  `x-ratelimit-remaining-tokens` headers. A request waits up to 30 s for free capacity (it also
  parses "try again in Xs" from 429 bodies); if the bucket will not refill in time the job moves
  to the next model or provider instead of hitting 429 and falling back to paid Gemini.
  `fanout` runs 6 jobs at a time by default (max 12). Measured: a fanout over 9 source files
  went from 103 s to 24 s after the limiter was rewritten.
- Cooldowns (circuit breaker): a model that returns a daily limit, a long `Retry-After` or
  `model_not_found` is skipped until the cooldown ends. Cooldowns and the learned
  characters-per-token ratios (per provider/model and script class, ASCII or international) are
  persisted in `~/.config/ai-workers/state.json`.
- HTTP connections are kept alive and pooled (a small Groq call dropped from ~0.32 s to ~0.16 s).
  Set `AI_WORKERS_NO_KEEPALIVE=1` to disable it.
- Mechanical roles (`classifier`, `translator`, `extractor`) and `summarizer` ask Groq's gpt-oss
  models for `reasoning_effort: low`, which cut reasoning tokens by ~60% in tests without hurting
  the answer (for `summarizer`: -22% output tokens, -30% latency).
- Gemini 3.x flash models think by default and bill the hidden thinking tokens. Measured on a
  10K-token input with `max_tokens` 4096: default 19.6 s with ~3,900 thinking tokens (the answer
  was truncated), `reasoning_effort: low` 18.0 s, `none`/`minimal` 2.3 s with no thinking
  (`none` is rejected by flash-lite, `minimal` works everywhere). So `translator`, `classifier` and
  `extractor` send `minimal` to Gemini (and `low` to Groq) and `coder` sends `low`. `summarizer`,
  `researcher` and `reviewer` keep thinking: on a Turkish transcript `minimal` missed items the
  default caught (5.8 s vs 18 s, +2.8K thinking tokens). Because Gemini's `max_tokens` includes
  thinking (only actual usage is billed), auto `max_tokens` adds a 16K thinking allowance there.
  A role's `reasoning_effort` may be a string (Groq only) or a `{provider: effort}` object. Thinking tokens
  are recorded in the ledger and shown in the usage report.
- Results larger than 60K characters (Claude Code rejects tool results above ~25K tokens) are
  truncated; the full text is saved under `~/.config/ai-workers/results/` (newest 50 kept) and
  the path is returned so it can be condensed by a worker.
- Groq requires a `User-Agent` header; without it Cloudflare answers HTTP 403 (error 1010).
- Reasoning models spend tokens on thinking: with `max_tokens` below ~512 the answer can be
  empty, and ai-workers reports that as a warning. Truncated answers are flagged as well.
- Free-tier model names change often (e.g. OpenRouter's `openai/gpt-oss-*:free` disappeared,
  `gemini-2.5-flash-lite` is closed to new accounts). Check the live list with `models` rather
  than guessing.

# Changelog

### 1.6.2

- `NONE` answers pass `extractor` JSON validation (plain or fenced) instead of walking the whole fallback chain; `drop_none` also omits fenced `NONE` (measured: the 8-file scan returned 804 instead of 1,357 chars, no fallback for NONE jobs).
- A worker echoing the `### FILE: <name>` input header as its first line is stripped (affected `output_file` translations).
- Themes: Mission Control trajectory schematic no longer overlaps with 4+ stations, top bar wraps on narrow windows, console font for warning strips, telemetry rows start under the header, call title shows the call id; Synthwave flow diagram groups attempts per provider/model with ok/failed/skipped counts, full token KPI, 2-column KPIs on narrow windows; Modern attempts KPI with a sub-line; the efficiency line hides the cache part when there were no cache hits.
- Token savings re-measured on three task shapes (summary ~90%, scan ~99%, translation ~92%).

### 1.6.1

- `ai-workers doctor --live` probes every model the config can route to with the exact parameters roles send (`--no-openrouter` to save quota).
- Per-provider `reasoning_effort` (`{provider: effort}`); light roles (translator, classifier, extractor) send `minimal` to Gemini (19.6 s to 2.3 s, no hidden thinking tokens).
- Thinking tokens recorded in the ledger and the usage report (counted in Gemini tpm accounting).
- `extractor` JSON validation, flash-lite fallback for light roles, UI efficiency panel, `reduce` uses auto `max_tokens`.
- Gemini thinking allowance in auto `max_tokens`; `summarizer` keeps Gemini thinking (quality, measured).
- Until a chars-per-token ratio is learned for a provider and script class, inputs up to 20% over the estimated limit are tried anyway (a rejected request is free and teaches the ratio); ratios are no longer learned from prompts under 2000 chars (template overhead skewed them).
- Fallback headers group same-provider errors (`groq (3 models): input too large: ~8321 tokens`).
- Modern theme overview scrolls again.
- fanout `drop_none` (CLI `--drop-none`): scan mode, jobs answering NONE are omitted (measured: 20-file scan returned 317 instead of 2802 chars); small file items can be packed.

### 1.6.0

- Routing: role model, then same-provider pool (Groq gpt-oss-120b, qwen3.8-27b, gpt-oss-20b), then other providers.
- Automatic `max_tokens` per role (`max_tokens`, `min_tokens`, `out_ratio`).
- Token-bucket limiter synced from rate-limit headers; waits up to 30 s, else next provider.
- Cooldowns and learned chars-per-token ratios persisted in `state.json`.
- 7-day result cache (`no_cache` to skip); cache hits counted in the usage report.
- `output_file` / `output_dir` / `overwrite`: write results to disk, return path + preview.
- `fanout` `reduce` / `reduce_role`: map-reduce into one answer.
- `fanout` packing of short classifier/extractor/translator items (up to 20 per request).
- Keep-alive HTTP pool (`AI_WORKERS_NO_KEEPALIVE=1` disables it); default fanout concurrency 6.
- CLI: `run -o/--no-cache`, `fanout --output-dir/--reduce/--no-cache`, `--max-tokens` auto.
- `summarizer` uses `reasoning_effort: low`; usage report gains per-model Groq buckets and an Efficiency section.

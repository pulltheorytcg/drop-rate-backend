# Card-reading provider (OpenAI or Claude)

The scanner's photo reader sits behind one seam (`recognition_vision.vision_clients_from_settings`).
Each default below is today's behaviour: OpenAI reads every photo and there is no fallback reader.

| Variable | Default | Meaning |
| --- | --- | --- |
| `TCG_RECOGNITION_VISION_PROVIDER` | `openai` | `openai` or `anthropic`: which company's model reads card and book photos. |
| `TCG_ANTHROPIC_API_KEY` | (unset) | Claude API key. Set in Railway only; never in code, logs, tests or chat. |
| `TCG_RECOGNITION_ANTHROPIC_MODEL` | `claude-sonnet-5-5` | Claude model for the reader (`claude-haiku-5-5` is the fast one). |
| `TCG_RECOGNITION_ANTHROPIC_MAX_TOKENS` | `6000` | Reply limit, thinking included. |
| `TCG_RECOGNITION_ANTHROPIC_EFFORT` | (model default) | `low`, `medium` or `high`. |
| `TCG_RECOGNITION_ANTHROPIC_THINKING` | `default` | `off` turns thinking off (Haiku: `disabled`; Sonnet: `between_tools`). Not allowed for Opus. |
| `TCG_RECOGNITION_VISION_FALLBACK` | `false` | `true`: when the main reader hits a limit, an outage, a timeout or a dropped connection, the other provider reads the photo (only if its key is set). |

## What stays the same

- The same instructions, the same JSON schema (minus the length and range keywords Claude's structured
  output does not accept; the parsed reply is still clipped and validated as before), the same
  `RecognitionObservation`, and every decision rule after the reading.
- Errors: a provider rate limit or spend limit is HTTP 429 on `RecognitionVisionError` (with
  `limit_kind` `RATE_LIMITED` or `QUOTA_EXHAUSTED`), so the scan ends as busy, never "No match found".
- Book research (publisher cover web search) and graded-slab reading stay on OpenAI for now.
- The fast first pass (`TCG_RECOGNITION_FAST_MODEL`) is an OpenAI model and is not used with Claude.

## What is recorded

`provider_evidence.vision_telemetry` gains, for Claude readings: `provider`, `cache_creation_input_tokens`,
`first_token_ms` and `identity_fields_ms` (when name, number, set and language had streamed).
`input_tokens` counts every input token, cached ones included, as for OpenAI; `cached_input_tokens` is the
cached part and `reasoning_tokens` the thinking part of `output_tokens`. A reading answered by the
fallback reader carries `provider` (the one that answered) and `failover` (which reader failed, its HTTP
status and limit kind). `recognition_runs.ai_provider` and `ai_model` name the configured reader.

## Request shape (Claude)

The fixed instructions are the system prompt with `cache_control`, first and byte-identical on every
scan; the photo follows in the user turn. The reply is streamed (`messages.stream`), which is how the
first-token and identity-field times are measured; nothing is shown on screen early yet. The SDK makes
no hidden retries (`max_retries=0`), as the OpenAI reader makes none.

## Founder replay (`recognition_provider_replay.py`)

Compares Claude with the stored OpenAI readings on the kept scan photos before any live switch.

- `POST /api/v1/recognition/provider-replay/plan`: dry run. Gives the photo counts (all kept photos, and those
  with a policy-allowed seller label), whether the key is set, and the estimated cost per model. No AI call.
- `POST /api/v1/recognition/provider-replay/run`: paid. Needs `confirm: "RUN_CLAUDE_REPLAY"` and
  `max_spend_usd` (at most 10 per call), with at most 120 photos and a 90-second budget per call. Unfinished
  photos come back in `skipped_run_ids`; call again with `run_ids` set to them. Models: `claude-haiku-5-5`
  and `claude-sonnet-5-5`. Optional `effort` and `thinking`.
- `mode: "agreement"`: Claude's reading is compared field by field with the stored OpenAI reading of the
  same photo. `mode: "scored"`: only photos with a label the label policy allows (never CardSight-accepted,
  never automatic). Both readings are scored against the label and put through the same text-only catalogue
  matcher for first suggestion and top three.
- Per model, the report gives agreement or accuracy per field, failures by kind, p50/p95 total time, time to
  first token and to the identity fields, the token split (input, cached, cache writes, output, thinking),
  and the cost per scan from the API's usage. The stored OpenAI timings and tokens for the same photos are
  shown alongside. Nothing is written to scans, labels or settings; two audit rows are written per call.

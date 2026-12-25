# Video Understanding Architecture — ADR-001

**Phase:** Phase 3 — frame-based provider integration in progress; not accepted
**Status:** The Qwen frame adapter was live-tested with synthetic frames. For You hydration parsing and a local-owner-only TikTok playback locator now resolve real feed candidates through an exact-host allowlist. Runtime readiness is still `NOT_CONFIGURED`: this environment has no dedicated `VIDEO_UNDERSTANDING_BASE_URL` and `VIDEO_UNDERSTANDING_API_KEY`, so no media was downloaded for analysis and no TikTok frames were sent to a provider. No end-to-end video-analysis success is claimed.
**Checkpoint baseline:** branch `codespace-automatic-computing-machine-qvp7qw7rg9ww3xj5q`, HEAD `1c14bf1de59ffdef967c767bf6391001fc992ee0`, upstream `origin/codespace-automatic-computing-machine-qvp7qw7rg9ww3xj5q` (one commit ahead, zero behind at Phase 2C start). `.vscode/settings.json` has an unrelated worktree modification and is out of scope.

## Context

The current TikTok path discovers For You entries and Favorites links, normalizes metadata, and passes text candidate cards to an LLM judge. The judge prompt explicitly says it cannot watch the video. Video Understanding remains an evidence sidecar and does not change Discovery or Ranking. The UI displays thumbnails, but those images are not included in the judge request. See [`clip_engine.py`](../../viral_tools/backend/clip_engine.py), [`tiktok_search.py`](../../viral_tools/backend/tiktok_search.py), [`tiktok_favorites.py`](../../viral_tools/backend/tiktok_favorites.py), and [`tools.jsx`](../../viral_tools/web/src/tools.jsx).

Favorites are a **reference-video dataset**; For You entries are a **candidate-video dataset**. Both must use the same authorized media resolution, preprocessing, provider, evidence validation, and caching interfaces. Existing Discovery, filtering, and Ranking remain authoritative.

## Decision

Add a `VideoUnderstandingService` as an evidence-enrichment stage after existing candidate filtering/shortlisting and before existing AI judging. It accepts either reference or candidate requests, resolves authorized media, preprocesses actual media, calls a modality-capable provider, validates all returned evidence references, and returns backend-assigned status and `VideoEvidence`.

Proposed package boundary (subject to implementation details):

```text
backend/video_understanding/
  contracts.py
  media_resolver.py
  preprocessing.py       # probe, frame/audio extraction, scene detection
  providers/
    base.py
    <verified-adapter>.py
  reasoning.py           # temporal reasoning and story analysis
  service.py
  cache.py
```

Phase 2C orchestration reuses the existing resolver, preprocessor, provider invocation wrapper, and validator. `service.py` separates the workflow coordinator, evidence preparation, provider gateway, failure handling, and result assembly. Application readiness is checked before media retrieval; without a configured multimodal provider it returns `NOT_CONFIGURED` and emits no AI claims. This is not a successful video analysis.

`clip_engine.py` consumes one service interface, conceptually:

```text
VideoUnderstandingService.analyze(VideoUnderstandingRequest) -> VideoUnderstandingResult
```

It must not create another Discovery or Ranking engine.

### Phase 2D application integration finding

The existing candidate enrichment seam is after `hard_filter`/`pick_for_judging` and before `judge_clips` in `clip_engine.run_research()`. The API delegates to that engine through `clip_api.search_clips()`. The repository still has no production `AuthorizedMediaLocator` or secure resolver factory/host allowlist, so production media access and candidate activation remain blocked. The Qwen provider adapter is available as an explicit dependency but is not wired into the production search path. Existing discovery, filtering, metadata judgment, and ranking remain unchanged.

TikTok Playwright searches now require either a direct loopback peer with no forwarded-client headers or a server-middleware authorization context. This route-level restriction protects the server-owned TikTok session from unauthenticated public callers; it is not a substitute for application authentication behind a public proxy. The default local Uvicorn deployment should remain bound to loopback.

Phase 2D's local end-to-end verification uses an ephemeral local HTTPS fixture, the real `SecureMediaResolver`, the real sandboxed `VideoPreprocessor`, and the provider-not-configured path. It verifies retrieved-byte, extracted-frame/audio hashes and provenance, and reports `NOT_CONFIGURED` without AI claims. This verifies the local pipeline boundary only; it is not production TikTok access or AI video understanding.

## Architecture flow

```text
POST /search
  → existing SearchRequest / clip_engine.run_research
      ├─ Favorites export → bounded reference-video sample
      └─ existing For You discovery → existing filters → candidate shortlist
           both use:
           → VideoUnderstandingService
               → MediaResolver (authorized media only)
               → VideoProbe
               → FrameExtractor / AudioExtractor / SceneDetector
               → EvidenceService
               → provider configured?
                   ├─ no → NOT_CONFIGURED; retain extraction provenance only
                   └─ yes → ProviderGateway
                       → backend validates evidence and assigns status
                       → ResultAssembler
           → existing judge_clips consumes metadata + validated evidence
           → existing filters, thresholds and ranking
```

Favorites samples are not returned as recommendations. For You remains the candidate source. Both sources share the same service but carry explicit roles so evidence and cache records retain provenance.

## Data contracts

All timestamps, hashes, IDs, modality claims, and source facts must be derived from actual retrieval/probe/extraction/provider records. Unknown values remain `null`. A page URL or thumbnail is never proof of video retrieval.

- **`MediaSource`** — role (`REFERENCE` / `CANDIDATE`), platform, source video ID, page URL, resolver method, authorization outcome and provenance. `AUTHORIZED` on the request is not proof of authorization; the trusted server-side locator must independently authorize the exact source and return a matching source/platform, authorized decision and non-empty provenance ID. Keep ephemeral media URLs/credentials internal and redact them from logs.
- **Resolved-media provenance** — retain the locator’s authorization provenance ID, actual media SHA-256 and the normalized hostname sequence used for the initial request and each redirect. Hostnames do not include paths, query strings or signed URL material.
- **`MediaProbeResult`** — probe outcome, SHA-256 of retrieved bytes, byte size, container/MIME, video/audio streams, codec, dimensions, actual duration, and failure reason.
- **`ExtractedFrame`** — ID and image hash from a successfully extracted frame; source-media hash; timestamp derived from actual PTS/timebase; optional detected scene reference. No record is created for a failed or merely requested frame.
- **`AudioSegment`** — ID and hash from successfully extracted audio; source-media hash; actual start/end offsets; audio-analysis/transcription provenance. A transcript alone is not proof that non-speech audio was analyzed.
- **`VideoAnalysisRequest`** — request/candidate ID, source role, `MediaSource`, required modalities, and bounded preprocessing/sampling policy.
- **`VideoAnalysisResult`** — backend-assigned status, evidence, provider request/response provenance, coverage, uncertainty, and structured failures.
- **`VideoEvidence`** — source and provenance; media hash; actual duration; extracted-frame count and actual timestamps; audio availability and coverage; video sampling coverage/mode; provider/model and config versions; evidence references; uncertainties; failure reasons; and separately labeled metadata context.
- **Phase 3 provider selection:** Cloudflare Workers AI `@cf/qwen/qwen3.8-27b` is the frame-based visual-description provider. It receives ordered JPEG frames as data URLs through the OpenAI-compatible `/ai/v1/chat/completions` endpoint; the adapter verifies frame hashes, media identity, decoder timestamps, order, and payload format before sending. The adapter sends frames only: extracted audio and candidate metadata are not forwarded, and an audio-bearing source is explicitly reported as `PARTIAL_VIDEO_ANALYSIS`. Thumbnail-only input is rejected. This model is not treated as native-video or audio-capable.
- **Phase 3 live synthetic test (2026-12-24):** The real `VideoUnderstandingService` and sandboxed FFmpeg preprocessing processed a locally generated, user-approved six-second color-bar clip and sent three timestamped extracted frames to the live Cloudflare endpoint. Cloudflare returned response ID `id-1798123467307`; backend validation accepted the visual claim against all three extracted frame IDs. The result was correctly `PARTIAL_VIDEO_ANALYSIS` / `PARTIAL`, because only three frames were submitted and this does not meet the eight-frame minimum coverage policy. This is provider-path evidence only, not production media authorization or application acceptance.
- **`VideoAnalysisStatus`** — `VIDEO_CONTENT_ANALYZED`, `PARTIAL_VIDEO_ANALYSIS`, `THUMBNAIL_ONLY`, `METADATA_ONLY`, `MEDIA_UNAVAILABLE`, `MEDIA_ACCESS_DENIED`, `UNSUPPORTED_MEDIA`, `ANALYSIS_FAILED`.

Provider output must use only evidence IDs supplied in that provider request. The backend validates every ID against extraction records, verifies each frame’s media hash and provenance, and ensures the provider input included the referenced modality. A claim with a missing, fabricated, or mismatched evidence reference is rejected and cannot affect ranking. Provider output never chooses the final status.

The provider response contains claims and a response ID only; it cannot acknowledge which frame or audio IDs it processed. A trusted invocation wrapper records the exact in-memory payload manifest and submitted evidence IDs, invokes the adapter, and mints a process-local HMAC-signed `ProviderExecutionEvidence` only after the adapter returns successfully. Backend validation checks that receipt against the request, media hash, modalities, payload hashes, and response ID; only receipt-bound submitted IDs count toward the sampling policy. The receipt attests to the trusted adapter invocation and completed return, not independent observation of the remote model’s internal attention or reasoning. Provider adapters are therefore part of the trusted computing boundary.

The orchestration outcome is separate from `VideoAnalysisStatus`: `SUCCEEDED` is reserved for backend-validated `VIDEO_CONTENT_ANALYZED`; `PARTIAL` for validated partial analysis; `REJECTED` for invalid requests or authorization refusal; `INVALID_MEDIA` for unsupported/probe-invalid media; `MEDIA_UNAVAILABLE` for missing media; `PROVIDER_TIMEOUT` for timed-out calls; `INVALID_RESPONSE` for malformed provider responses; `NEEDS_REVIEW` for rejected claims or evidence-integrity issues; `FAILED` for other explicit pipeline/provider failures; and `NOT_CONFIGURED` when preprocessing completed but no multimodal provider was supplied. In the latter case, extracted timestamps, scene boundaries, hashes, and provenance may be returned, but no visual/audio claims are invented.

Timestamp tolerance is derived from the successful probe’s verified frame-rate rational (`denominator / numerator`). Missing, malformed, or non-positive frame-rate values prevent frame timestamp validation; a caller-supplied per-frame tolerance is not accepted.

## Video Analysis Acceptance Policy

These are proposed **v1 policy defaults for review**, not statements about current behavior. Sampling is not continuous viewing, even when every criterion below passes.

### Sampling profiles

Use the probed duration to create a deterministic temporal sample plan, including samples near both endpoints. The backend and provider invocation boundary enforce a global maximum of **48 submitted video frames**, independent of provider-declared image capacity or the number of sampling slots. If the scene/timeline criteria cannot fit within this budget, return partial analysis rather than silently widening gaps.

| Probed duration | Maximum adjacent sampled-frame gap |
|---|---:|
| `0 < duration ≤ 30 s` | 2 s |
| `30 s < duration ≤ 90 s` | 5 s |
| `90 s < duration ≤ 180 s` | 10 s |
| `duration > 180 s` | `UNSUPPORTED_MEDIA` in v1 |

### Criteria

1. **Minimum valid frames:** at least **8 successfully extracted, distinct frames**. A clip with fewer than 8 valid frames is not complete under v1, even if the source is short; actual partial evidence may still be returned as `PARTIAL_VIDEO_ANALYSIS`.
2. **Timestamp integrity:** every accepted frame must have a finite timestamp within `[0, actual_duration]`, sourced from the decoder’s actual PTS/timebase and matching the extraction manifest within one source-frame duration. Timestamps must be monotonic; duplicate timestamps do not count toward the minimum. Missing or unverifiable timestamps fail the criterion.
3. **Video sampling coverage:** backend-generated planned sample slots must have at least **90% successful extraction and provider analysis**. The first and last accepted sample must each be within one profile maximum gap of the corresponding video endpoint. Report this as **sample-slot coverage**, not “percent of the video watched.”
4. **Maximum gaps:** all adjacent accepted timestamps must satisfy the duration profile above. An exceeded gap makes the result partial; it must not be hidden by an average coverage percentage.
5. **Scene-change coverage:** for boundaries reported by the configured scene detector, at least **90%** must have an analyzed frame within **±1 second** of the detected boundary. Report this as detected-scene coverage only: it does not prove that the detector found every real scene change. If the detector successfully reports zero boundaries, coverage is `null`/not applicable—not 100%; if detection fails or the 48-frame cap prevents meeting the threshold, status is partial.
6. **Audio coverage:** when a probed audio stream exists, at least **90% of its actual duration** must be processed by an audio-capable analysis path. Transcript-only processing does not count as complete audio-content analysis. If there is no audio stream, mark audio unavailable with coverage `null`; do not penalize visual completion. If audio exists but fails this threshold, complete status is not permitted.
7. **Claim grounding:** every material visual/audio claim must cite one or more valid frame/audio evidence references. Claims without valid references are rejected before scoring.

### Status assignment

- **`VIDEO_CONTENT_ANALYZED`** only when authorized media bytes were retrieved and hashed, the video is supported, all frame/timestamp/sample-slot/endpoint/gap/scene criteria pass, and (if audio exists) audio coverage passes. This means analysis met the declared sampling policy; it **never means continuous full-video viewing**.
- **`PARTIAL_VIDEO_ANALYSIS`** when actual video frames or audio were analyzed but any completion criterion fails, including missing available audio, insufficient frame count/coverage, excessive gaps, incomplete scene coverage, or the sampling budget cap.
- **`THUMBNAIL_ONLY`** only if a thumbnail was actually submitted to and analyzed by an image-capable provider, with zero analyzed video frames. It is never an actual-video success.
- **`METADATA_ONLY`** when only captions, creator, tags, views, comments, URLs, or other metadata were processed and no image/audio/video evidence was analyzed.
- **`MEDIA_UNAVAILABLE`** when the source has no retrievable media bytes.
- **`MEDIA_ACCESS_DENIED`** for explicit authorization/access refusal, login wall, CAPTCHA or similar restriction. Do not retry by bypassing controls.
- **`UNSUPPORTED_MEDIA`** when retrieved bytes cannot be handled under the supported format/duration policy.
- **`ANALYSIS_FAILED`** when media processing/provider analysis fails without usable analyzed evidence. If some valid evidence was analyzed before failure, preserve it and use `PARTIAL_VIDEO_ANALYSIS`.

State transitions:

```text
DISCOVERED → RESOLVING
  ├─ no bytes → MEDIA_UNAVAILABLE
  ├─ access refused / CAPTCHA → MEDIA_ACCESS_DENIED
  └─ authorized bytes → PROBING
       ├─ unsupported format/duration → UNSUPPORTED_MEDIA
       └─ supported media → PREPROCESSING → EVIDENCE_COLLECTION
            └─ provider configured?
                 ├─ no → NOT_CONFIGURED (extraction evidence only)
                 └─ yes → PROVIDER_ANALYSIS → VALIDATION
                      ├─ thumbnail only analyzed → THUMBNAIL_ONLY
                      ├─ metadata only → METADATA_ONLY
                      ├─ actual evidence, acceptance criteria fail → PARTIAL_VIDEO_ANALYSIS
                      ├─ provider/processing failure, no usable analysis → ANALYSIS_FAILED
                      └─ actual evidence and all criteria pass → VIDEO_CONTENT_ANALYZED
```

The backend—not the model—computes acceptance metrics and assigns the terminal status.

## Media security boundary

All values below are proposed v1 hard limits and must be enforced by the backend/worker, not requested of the model.

- **SSRF / DNS rebinding:** allow only explicitly supported HTTPS media hosts and resolution methods. Allowlist entries are exact normalized hostnames; wildcard entries and implicit subdomain matching are rejected. Disable automatic redirects. On every redirect, revalidate scheme, exact hostname and DNS results. Reject loopback, private, link-local, multicast, reserved, unspecified and cloud-metadata IP ranges for IPv4 and IPv6. Pin the connection to a validated public address while preserving TLS hostname verification/SNI; do not perform a second unconstrained DNS resolution at connect time.
- **Redirects:** maximum **5** hops; every hop must pass the same exact-host, DNS/IP and HTTPS checks. Record the normalized hostname chain with the resolution provenance. Reject credentials in URLs, nonstandard ports unless explicitly allowlisted, and redirects to unrelated hosts.
- **Network isolation:** FFmpeg runs with separate user, PID and network namespaces, as UID/GID `65534` with capabilities dropped. It receives only a local, bounded input file and has no network access. Disable network-capable FFmpeg protocols; use fixed argument arrays, never shell interpolation.
- **Resource limits:** maximum download **100 MiB**; maximum media duration **180 seconds**; maximum submitted frames **48**; maximum decoded frame dimension **8 megapixels** before downscaling; maximum worker memory **512 MiB**; maximum worker CPU time **60 seconds**; maximum worker wall time **60 seconds**; maximum worker task count **128** using a per-worker cgroup v2 `pids.max`. Probe output, diagnostics, frame images, audio output, and file descriptors are bounded. Provider calls have a separate **60-second** timeout. The worker fails closed if required user/PID namespaces or the delegated cgroup process controller are unavailable. Exceeding a limit produces an explicit failure/partial status, not an unbounded retry.
- **Malformed/malicious media:** run as an unprivileged isolated worker/container with CPU, memory, file-descriptor and process limits. Cap probe/analyze duration and decompression; reject malformed stream tables and inconsistent duration/PTS; never execute embedded content. Terminate timed-out workers and discard temporary media securely.
- **Secrets and privacy:** redact cookies, authorization headers, signed media URLs, transcripts and raw provider payloads from logs. Do not commit raw media, frames, audio, transcripts or evidence caches. Keep cache permissions/retention bounded and documented.

## Metadata-only fallback and UI safeguards

Existing metadata ranking may continue when media retrieval or analysis is unavailable, but its result must remain explicitly `METADATA_ONLY` (or the applicable access/unavailable status). Metadata cannot produce frame/audio evidence or upgrade status. A thumbnail can produce only `THUMBNAIL_ONLY`.

Preserve `NEEDS_VISUAL_CHECK` unless backend-validated actual video evidence exists. Even after evidence exists, communicate sampling and uncertainty; do not imply continuous viewing or human verification. Keep `match_score`/`taste_score` distinct from evidence status and do not let ungrounded claims affect ranking.

## Favorites reference sampling and Video Cache

Use a deterministic, bounded Favorites subset for visual reference analysis. Prefer diversity across the available creator/tag metadata, with the selection policy and sample size recorded in the analysis version. Cache each analyzed reference independently so subsequent searches reuse it; do not reprocess the full collection on every request.

The evidence cache key must include platform/source ID, verified media SHA-256, provider/model, sampling/preprocessing policy version and analysis schema version. URL-only keys are insufficient. A metadata/export fingerprint can decide when to reconsider a reference, but only a verified media hash identifies the bytes analyzed. Cache invalidation on any relevant version/hash change; never treat a cache hit as proof of current media access. The Favorites data export remains a separate repository-security issue; this ADR neither reads nor changes it.

## Error handling

Return per-video status, structured failure code/stage and any valid partial evidence. Do not broadly catch errors and return a success-shaped object. Validate the provider response envelope and claim structure before minting invocation evidence; reject invalid provider evidence references before scoring, record that rejection, and omit the affected claims. Provider/network timeouts, blocked media, unsupported formats, decode limits and malformed media must remain distinguishable. Metadata-only fallback is allowed only when labeled as such.

Phase 2E keeps `VideoAnalysisStatus` and the evidence validator authoritative; workflow outcomes add failure specificity without upgrading analysis status. A provider timeout or invalid response cannot produce a successful result. Invalid provider claims produce `NEEDS_REVIEW` while retaining validator-produced evidence and rejected claim IDs.

## ADR-001

**Decision:** Insert a bounded, auditable `VideoUnderstandingService` between existing shortlisting and existing judging. Process Favorites as cached references and For You as candidates through the same authorized-media and evidence pipeline. Let backend validation determine statuses and acceptance. Preserve current discovery, filtering and ranking.

**Rejected alternatives:**

- Ask a text LLM to open or infer content from a page URL.
- Treat a thumbnail as a video frame or as proof of video analysis.
- Analyze every Favorite on each search.
- Duplicate Discovery or Ranking in a new engine.
- Claim full/continuous viewing from sparse frame samples.
- Bypass authentication, CAPTCHA or provider/media access restrictions.

**Consequences:** The feature requires authorized media access, isolated decoding, a verified multimodal provider, explicit evidence contracts, bounded cost/latency, and new tests for provenance and acceptance. Until those are implemented and validated, existing results remain metadata-based and retain `NEEDS_VISUAL_CHECK`.

## Review gate

The Phase 3 Qwen adapter has passed isolated provider tests and a live synthetic-frame request. A live zero-scroll For You check returned three candidates (two organic), and the locator resolved one candidate to an authorized playback source without exposing its signed URL. The exact observed media hosts are the only TikTok hosts allowed by the resolver. Runtime provider execution remains blocked because dedicated video-provider credentials are not configured; the general `LLM_API_KEY` is intentionally not reused for Cloudflare. No actual TikTok media hash, extracted frame evidence, or provider request ID exists for this run. Qwen does not process audio, so any eventual frame-based result with omitted audio remains partial. Full AI video understanding is not complete.

# Jhalmo — Design Spec

**Date:** 2026-09-09
**Status:** Approved for implementation planning
**Author:** nazmul.alom@mustaruusu.com (with Claude)

---

## 1. What we are building

Jhalmo is a web app that turns a written story into a short AI-generated film. The
user writes prose; AI drafts a script and cast; the user edits and approves everything;
AI generates character images, shot images, voice, and music; then each shot image is
animated by an image-to-video model and assembled into a finished MP4.

The user is in control at every stage. AI drafts, the human approves.

**Product shape:** a real SaaS with accounts, prepaid credits, and per-call metering.

**Target output:** 1–3 minutes, 10–30 shots per film.

> **Direction change (2026-12-05, M7).** The film is no longer animated stills under a
> voice-over. Each shot is a real video of the **cast performing it**: the characters act
> and speak their own lines, lip-synced, and look the same in every shot. The user may
> also start from a short premise and have AI write the full story. The pipeline stays
> Story → Script → Cast → Shots → Film; what changes is what a clip is made from — the
> shot's text, the reference sheets of every character in it, and the speaker's voice
> line. See **section 14**, which overrides sections 1, 4.2, 8, 10 and 11 where they
> disagree, and the M7 plan in `docs/superpowers/plans/2026-12-05-m7-performed-scenes.md`.

---

## 2. Core concept: the Project

A **Project** is the container a user creates, names, and moves through all five stages.
Users have many Projects, each parked at a different stage. `/project/{id}`, table `projects`.

The word "storyboard" is deliberately avoided as the container name, because the
storyboard is one artifact *inside* a Project (stage 2's output).

### The five stages

| # | Stage | User sees | AI does |
|---|-------|-----------|---------|
| 1 | **Story** | A prose editor | nothing — the user writes |
| 2 | **Script** | Scenes, each broken into shots with an image prompt, a motion prompt, and narration/dialogue | reads the story, writes the shot list |
| 3 | **Cast** | Character list with canonical descriptions and a locked "character sheet" image each | writes descriptions, generates sheets |
| 4 | **Shots** | One still image + one audio clip per shot | generates each still using character sheets as visual references; generates speech |
| 5 | **Film** | A free **Preview** draft, then the paid **Final** render | animates each still into a real video clip, assembles clips + audio into an MP4 |

Users move backwards freely. Editing stage 2 never deletes stage 4 work — it marks the
affected artifacts **stale** (see section 4.1).

---

## 3. Architecture

Four services plus three pieces of infrastructure.

| Service | Runtime | Responsibility | Must NOT |
|---------|---------|----------------|----------|
| **web** | Next.js (App Router, TypeScript) | UI, editors, autosave, progress display | call an AI provider; touch the database |
| **api** | Python / FastAPI | auth, CRUD, staleness recomputation, credit quote/hold/settle, job enqueue | call an AI provider; run long work in-request |
| **worker** | Python (arq on Redis) | run jobs, call AI providers through adapters, upload assets, settle credits | serve HTTP; contain UI logic |
| **render** | Node + Remotion | take a fully-resolved scene spec, return an MP4 | read the database; know about users, credits, or auth |

| Infrastructure | Choice | Why |
|---|---|---|
| Database | Postgres | relational, JSONB for provider params, source of truth |
| Queue | Redis (arq) | simple, already needed for caching and rate limits |
| Object storage | S3-compatible (Cloudflare R2) | cheap egress matters when serving video |

### 3.1 Why the render service is deliberately dumb

The Node service is the only place we are forced to use a second language (Remotion is
React). To keep the cross-language contract small, it is stateless and has no database
access. It receives one versioned JSON document — the **scene spec** — containing signed
URLs for every asset it needs, and returns an MP4.

Two endpoints:

- `POST /render` — body is a scene spec; returns `{ render_id, status }`
- `GET /render/{render_id}` — returns `{ status, progress, output_url?, error? }`

### 3.2 Scene spec (the Python-to-Node contract)

Versioned. The worker resolves everything before sending; the render service resolves
nothing.

```json
{
  "version": 1,
  "kind": "preview",
  "fps": 30,
  "width": 1920,
  "height": 1080,
  "music_url": "https://.../music.mp3",
  "music_gain_db": -18.0,
  "shots": [
    {
      "id": "shot_01",
      "duration_sec": 4.5,
      "still_url": "https://.../shot01.png",
      "clip_url": null,
      "motion": { "kind": "kenburns", "from": [0, 0, 1.0], "to": [0.03, 0.02, 1.12] },
      "transition_in": { "kind": "cut" },
      "audio": [
        { "url": "https://.../narr01.mp3", "start_sec": 0.2, "gain_db": 0 }
      ]
    }
  ]
}
```

- `kind: "preview"` → `still_url` + `motion` are used, `clip_url` is null.
- `kind: "final"` → `clip_url` is used, `motion` is ignored.

> **Correction (M5, implemented).** `music_gain_db` was added above: the score is one track
> across the whole film and has to sit under the narration, so how far under it sits is part
> of the contract rather than a number buried in the composition (M5-D12).
>
> The `kind: "final"` line describes M6. The composition M5 shipped does **not** branch on
> `clip_url` yet — nothing in M5 can produce one, so the branch could never run and could
> never be tested, and an unexercised path inside the renderer is the worst place to have one
> (the M5 decision record explains why this narrows M5-D11). Both halves of the contract carry
> the field, and the assembler writes `clip_url: null`, so M6 adds a conditional and nothing
> else.

The two render modes share one spec shape and one Remotion composition, differing only in
whether a shot's visual source is a still or a clip. This is what makes Preview cheap to
build.

### 3.3 Provider adapters

Every AI call goes through one narrow adapter interface. Model names live in
configuration, never in code. Swapping a provider is a config change.

```python
class ProviderResult:
    bytes_: bytes | None
    text: str | None
    cost_usd: Decimal
    provider: str
    model: str
    raw: dict          # provider response, stored for debugging

class LLMProvider:      def complete(self, messages, json_schema) -> ProviderResult
class ImageProvider:    def generate(self, prompt, refs: list[str], params) -> ProviderResult
class VideoProvider:    def animate(self, image_url, motion_prompt, duration_sec, params) -> ProviderResult
class SpeechProvider:   def speak(self, text, voice_id, params) -> ProviderResult
class MusicProvider:    def compose(self, prompt, duration_sec, params) -> ProviderResult
```

Each adapter is responsible for reporting its own `cost_usd`. That number feeds credit
settlement, so it must be real, not estimated.

---

## 4. Key design decisions

### 4.1 Content-addressed artifacts and explicit staleness

**This is the central architectural bet.** It is cheap to build in from the start and
near-impossible to retrofit.

**Two hashes, not one.** This distinction is load-bearing and the original
version of this spec got it wrong — see the note at the end of this section.

| Column | On which rows | Meaning |
|---|---|---|
| `content_hash` | every artifact a user can edit | SHA-256 of the canonical JSON of the artifact's **own current fields** — what it *says* right now |
| `input_hash` | every *generated* artifact | SHA-256 of the canonical JSON of what **produced** it: the `content_hash` of each upstream artifact, plus the provider, model and params |

Generated rows additionally carry:

| Column | Meaning |
|---|---|
| `state` | `empty` / `generating` / `fresh` / `stale` / `failed` |
| `provider`, `model` | what actually made it |
| `params` (JSONB) | seed, resolution, guidance, etc. |
| `credits_spent` | shown in the UI |
| `asset_id` | the file in object storage |

**Downstream depends on upstream's `content_hash`, never its `input_hash`.**
That is the whole point. `input_hash` records provenance and does not change
when a human edits the row; `content_hash` does. Wiring downstream to
provenance would mean a user could rewrite a shot's prompt and its image
would never be marked stale.

Two properties fall out of this:

1. **Idempotent generation.** A job is keyed on `(kind, target_id, input_hash)`. Running
   it again with an unchanged hash is a cache hit: instant, zero credits.
2. **Explicit staleness.** When an upstream artifact changes, downstream hashes recompute
   and no longer match what is stored, so those rows flip to `stale`. They are **not**
   auto-regenerated, because regeneration costs money. The UI surfaces it:
   *"Elena changed. 14 shot images are out of date — refresh for 42 credits."*

**Implementation:** a single `recompute_staleness(project_id)` function in the api service,
called in the same transaction as any edit. At 30 shots per Project this is a trivial
in-memory graph walk; no incremental machinery needed.

**Dependency graph:**

```
story ──> scene ──> shot ──> shot_image ──> shot_clip
                        └──> audio_clip (speech)

story ──> character ──> character_image
                              │
                              └──> (used as a reference by shot_image)

shot_clip + audio_clip + music ──> render
```

A `shot_image`'s `input_hash` includes the **`content_hash`** of every
`character_image` it used as a reference, and of the `shot` it depicts. That is the link
that catches "the character changed" — the case that otherwise silently ships a film
where a face changes halfway through.

> **Correction, made while planning M2.** Earlier versions of this section said a
> downstream artifact's hash includes its upstream's `input_hash`. That is wrong, and
> this section's own example is what disproves it: *"Elena changed"* means a human
> **edited** Elena's description. Editing does not change the row's `input_hash` —
> that records which generation produced the row, not what the row now says. Under the
> old rule those 14 shot images would never have been marked stale, and the headline
> feature would have silently failed in exactly the case it was written for. Downstream
> depends on `content_hash`.
>
> One consequence for code already shipped: M1's `stories.input_hash` was always a
> *content* hash — a story has no generation behind it, the user simply wrote it. M2
> renames that column to `content_hash` rather than leaving the name lying about what
> it holds.

### 4.2 Preview vs Final render

Image-to-video is roughly 7× the cost of everything else combined (section 7). Users must
not spend $6 blind.

| | **Preview** | **Final** |
|---|---|---|
| Visual source | the shot stills, animated by Remotion (pan/zoom/parallax) | a real AI video clip per shot |
| Audio | full — narration, dialogue, music, SFX | identical |
| Cost | ~free | ~$6 per film |
| Time | seconds | minutes |
| Purpose | iterate on pacing, shot order, audio, script | the deliverable |

Preview is not a throwaway feature — it is the approval gate that makes the credit
system humane, and it reuses the same scene spec and Remotion composition as Final.

### 4.3 Credits: quote, hold, settle

Every billable action follows three steps:

1. **Quote** — the api computes the cost from a versioned pricing table and returns it.
   The UI shows it *before* the user clicks. Never surprise the user.
2. **Hold** — a negative `credit_ledger` row of kind `hold`, linked to the job. If the
   balance is insufficient, the job is refused before any provider is called.
3. **Settle** — the worker finishes and writes a `settle` row for the difference between
   the held estimate and the adapter's real reported cost. A failed job writes a full
   `refund`.

> **Correction (M3, implemented).** Step 3 above is wrong as written, and M3 implements
> the rule below instead (M3-D3, M3-D5). Read literally, "the difference between the held
> estimate and the adapter's real reported cost" means charging users provider cost price,
> which deletes the margin §7 depends on. The implemented rule is:
>
> - The quote is a **fixed retail price per action** and a **ceiling**, not an estimate.
> - Settlement compares *work actually done* against *work quoted*, both in credits —
>   never dollars against dollars. Where less work was done than quoted, the difference is
>   refunded; where more was done, the overage is **absorbed and logged at WARNING**, so a
>   balance can never go further negative than the number the user agreed to.
> - The adapter's real `cost_usd` is still recorded, on `jobs.cost_usd` (M3-D6). It is
>   margin data, not the billing input.
>
> A failed job still refunds in full, including a provider content refusal, which is
> terminal rather than retried.

**The balance is never a mutable integer.** It is `SUM(delta)` over an append-only
`credit_ledger`. Boring, auditable, and impossible to corrupt by a lost update.

**Unit:** 1 credit = $0.01 retail. A full film is roughly 2,500–3,000 credits.

### 4.4 Everything is saved, always

An explicit product requirement:

- Autosave on debounce (~800 ms after typing stops) for every text field.
- A user may have many Projects open, each parked at any stage.
- Close the tab mid-sentence; reopen next week; land exactly where you left off.
- Nothing is destroyed by an edit. Downstream work goes `stale`, never deleted, so
  reverting an edit restores the cache hit and costs nothing.

### 4.5 Content moderation

A public SaaS that generates images and video needs a gate. Minimum viable version:

- Prompt-level check on the story text at stage 2 and on every image/video prompt,
  using the LLM provider with a classification schema.
- Blocked prompts fail the job **before** a hold is taken, with a clear reason.
- `projects.moderation_state` records `pending` / `passed` / `flagged` so flagged content
  can be reviewed rather than silently deleted.

Not a full trust-and-safety system — just enough that a bad prompt cannot reach a
provider and get the account banned.

---

## 5. Data model

### 5.1 Identity and billing

**`users`**
`id` uuid pk · `email` unique · `password_hash` · `created_at` · `deleted_at`

**`credit_ledger`** (append-only; balance = `SUM(delta)` per user)
`id` uuid pk · `user_id` fk · `delta` int (negative = spend) ·
`kind` enum(`purchase`, `grant`, `hold`, `settle`, `refund`) · `job_id` fk nullable ·
`project_id` fk nullable · `description` · `created_at`

Index: `(user_id, created_at)`.

### 5.2 The Project and its content

**`projects`**
`id` uuid pk · `user_id` fk · `title` · `stage` enum(`story`, `script`, `cast`, `shots`, `film`) ·
`status` enum(`draft`, `complete`, `archived`) · `aspect_ratio` · `style_preset` ·
`moderation_state` · `created_at` · `updated_at` · `deleted_at`

**`stories`** (1:1 with project; a separate table so revisions can be added later)
`id` · `project_id` fk unique · `text` · `content_hash` · `updated_at`

**`scenes`**
`id` · `project_id` fk · `order_index` · `heading` · `summary` · `location` ·
`time_of_day` · `content_hash` · `input_hash` · `state`

**`shots`**
`id` · `scene_id` fk · `order_index` ·
`image_prompt` text · `motion_prompt` text ·
`duration_sec` numeric (**constraint: ≤ 5.0**) ·
`camera` enum(`wide`, `medium`, `close`, `insert`, `establishing`) ·
`dialogue_kind` enum(`none`, `narration`, `off_screen`, `on_screen`) ·
`speech_text` text · `speaker_character_id` fk nullable ·
`content_hash` · `input_hash` · `state`

**`shot_characters`** (join table — which characters appear in a shot)
`shot_id` fk · `character_id` fk · pk `(shot_id, character_id)`

A real join table rather than a `uuid[]` column, because this relation drives both
reference-image selection and staleness propagation, so it needs referential integrity —
a deleted character must not leave a dangling id inside a shot. (By contrast
`shot_images.ref_character_image_ids` below *is* an array, because that one is a
historical record of what was actually used, not a live relation.)

This join table is what makes a shot go stale when a character changes.

**`characters`**
`id` · `project_id` fk · `name` · `role` · `description` text ·
`appearance` text (the canonical, hashable visual description) ·
`voice_id` · `content_hash` · `input_hash` · `state`

### 5.3 Generated artifacts

The five generated-artifact tables (`character_images`, `shot_images`, `shot_clips`,
`audio_clips`, `renders`) each carry the standard set from section 4.1:
`input_hash`, `state`, `provider`, `model`, `params`, `credits_spent`, `asset_id`.

`assets` at the end of this section is **not** a generated-artifact table — it is the
file registry the `asset_id` foreign keys point at, and carries none of those columns.

**`character_images`**
`id` · `character_id` fk · `kind` enum(`sheet`, `portrait`, `full_body`, `expression`) ·
`is_canonical` bool · *+ standard set*

**`shot_images`** — the still, and the first frame of the clip
`id` · `shot_id` fk · `seed` · `ref_character_image_ids` uuid[] · *+ standard set*

**`shot_clips`** — the real AI video
`id` · `shot_id` fk · `source_image_id` fk → shot_images · `duration_sec` · *+ standard set*

**`audio_clips`**
`id` · `owner_type` enum(`shot`, `project`) · `owner_id` uuid ·
`kind` enum(`narration`, `dialogue`, `music`, `sfx`) · `text` · `voice_id` ·
`duration_sec` · *+ standard set*

**`renders`**
`id` · `project_id` fk · `kind` enum(`preview`, `final`) · `scene_spec` jsonb ·
`duration_sec` · `resolution` · *+ standard set*

**`assets`**
`id` uuid pk · `user_id` fk · `storage_key` · `mime` · `bytes` · `sha256` ·
`width` · `height` · `duration_sec` · `created_at`

Deduplication by `sha256` is a later optimisation, not v1.

### 5.4 Jobs

**`jobs`**
`id` uuid pk · `project_id` fk · `kind` (see below) · `target_table` · `target_id` ·
`input_hash` · `idempotency_key` **unique** = `hash(kind, target_id, input_hash)` ·
`state` enum(`queued`, `running`, `succeeded`, `failed`, `cancelled`) ·
`attempts` int · `error` text · `credits_held` int · `created_at` ·
`started_at` · `finished_at`

The unique `idempotency_key` is the mechanism that makes double-clicking Generate free
rather than expensive.

**Job kinds:**
`generate_script` · `generate_characters` · `generate_character_image` ·
`map_shot_characters` · `generate_shot_image` · `generate_speech` · `generate_music` ·
`render_preview` · `generate_shot_clip` · `render_final`

> **Correction (M4, implemented).** `map_shot_characters` was added here (M4-D1). Working
> out which characters are in which shot needs an LLM pass, and that pass needs its own
> `input_hash`, its own price and its own button, or it is an un-versioned side effect of
> something else. It also writes `shots.speaker_character_id`, which nothing else can.

**Retry policy:** 3 attempts with exponential backoff on transport and 5xx errors.
Provider content refusals are terminal — no retry, full credit refund, reason shown.

---

## 6. AI providers

Chosen for cost and for licences that are safe to sell against.

| Stage | v1 choice | Licence | Cost | Upgrade path |
|---|---|---|---|---|
| Script, characters, moderation | OpenRouter free tier (Qwen3, Llama 3.3 70B) | free | $0 | Claude Haiku 4.5 ($1/$5 per MTok) → Sonnet 5 ($2/$10) |
| Character sheets | FLUX.1 schnell | **Apache 2.0** | ~$0.003/img | FLUX.2 pro, Seedream 4 |
| Shot stills (character-consistent) | **Qwen-Image-Edit** (accepts reference images) | **Apache 2.0** | ~$0.02/img | FLUX.1 Kontext Pro (~$0.04), Seedream 4 Edit (up to 10 refs) |
| Speech | **Kokoro-82M**, self-hosted (runs on CPU) | **Apache 2.0** | ~$0 | Chatterbox (MIT, voice cloning from ~5 s) → ElevenLabs |
| Music / SFX | **ACE-Step 1.5** | **MIT**, explicit commercial grant | ~$0.008/track | Stable Audio 3 |
| **Image-to-video** | **Wan 2.2** via a hosted API | **Apache 2.0** | ~$0.12–0.28/clip | **Not built (M6-D9)** — `VideoProvider` and an ffmpeg-backed stub landed with M6; no hosted adapter exists. LTX-2.5 (faster), Seedance 2.0 (cheaper, closed) |

### 6.1 Licence traps (recorded so they are not rediscovered painfully)

- **FLUX.1 dev / FLUX.1 Kontext dev** weights are **non-commercial**. Usable through a
  host that holds a commercial agreement with Black Forest Labs; **not** self-hostable
  for a paid product.
- **MusicGen** weights are **CC-BY-NC**. Do not ship. ACE-Step 1.5 is the
  commercial-safe equivalent.
- **LTX-2.5**'s community licence is free commercially only **under $10M annual revenue** —
  fine now, revisit on growth.
- **Wan 2.2** is Apache 2.0 with no revenue cap, which is why it is the v1 default: the
  hosted API can be replaced by self-hosted weights with no licence change and no code
  change.

### 6.2 Free-tier caveats

- OpenRouter free models are rate-limited to roughly 20 req/min and 200 req/day, and the
  free roster changes without notice. Adequate for development, not for users. Budget a
  small monthly LLM spend from first real traffic.
- Because free tiers vanish, the provider adapter boundary (section 3.3) is a
  requirement, not a nicety.

### 6.3 Local development default: Google Gemini (added 2026-09-13)

The table above remains the **production** target — nothing here changes the cost
model in section 7. This section records an interim, explicitly swappable choice for
building and testing locally, made possible by the adapter boundary (section 3.3) that
already existed for exactly this kind of change.

The developer has a Google AI Pro subscription (consumer plan; separate from API
billing) and a Gemini API key with **$10/month in Google Cloud credit** attached.

| Stage | Local dev default | Free via API key? | Notes |
|---|---|---|---|
| Script, characters, moderation (`LLMProvider`) | **Gemini Flash-Lite** (`gemini-flash-lite-latest`) | Yes, rate-limited | New default for `LLM_PROVIDER`; OpenRouter's adapter is kept and still selectable, unchanged |
| Speech (`SpeechProvider`) | Gemini native TTS (`gemini-2.5-flash-preview-tts`) | Yes, rate-limited | **Adapter built (M4)**, never successfully called — `SPEECH_PROVIDER` defaults to `stub` (M4-D9) |
| Character sheets / shot stills (`ImageProvider`) | `gemini-2.5-flash-image` | **No** — paid, ~$0.04/image | **Adapter built (M3)**, never successfully called — no billing on the key's project. `IMAGE_PROVIDER` defaults to `stub` |
| Music (`MusicProvider`) | Lyria (clip or full-length) | **No** — paid, ~$0.04–0.08/track | **Not built (M5-D2)** — the protocol and a stub landed with M5; no Lyria adapter exists, because this key has no billing and two never-called paid adapters is already two |
| Image-to-video (`VideoProvider`) | Veo 3.1 Lite, 720p | **No** — paid, $0.05/sec | **Not built (M6-D9)** — the protocol and a stub landed with M6; no Veo adapter exists, for the same reason as Lyria. By far the dominant cost: ≈150s per 30-shot film ≈ $7.50, so the $10 credit funds roughly one full test film a month |

**Why Gemini and not something else, for now:** the LLM swap is genuinely free and
likely more reliable than OpenRouter's free roster for this project's specific need —
Gemini has first-class structured-output support (`responseSchema`), which matters
because `SCRIPT_JSON_SCHEMA` (`jhalmo/script/generation.py`) pairs `strict: true`
with `minItems`/`maxItems`/enum constraints that OpenRouter's free models have already
been flagged as possibly rejecting (see the M2 status doc's *Unverified* section). The
image/video/music choices are recorded here as the intended default for when those
adapters are actually built (M3–M6); none of that code exists yet.

**This is not a production decision.** Gemini's paid tiers cost roughly the same
per-film as the spec's original self-hosted stack (Veo 3.1 Lite's ~$7.50/film video
cost is close to Wan 2.2's ~$6, section 7), so there is no cost argument for staying on
Gemini once a milestone needs real volume — the point of building each adapter behind
the `LLMProvider`/`ImageProvider`/`VideoProvider`/`SpeechProvider`/`MusicProvider`
protocols is that this remains a config change, not a rewrite, whichever way it goes.

**Still unverified, same shape as the OpenRouter caveat:** whether Gemini's
`generationConfig.responseSchema` accepts `SCRIPT_JSON_SCHEMA`'s exact nested shape
(`additionalProperties: false` inside a `strict` OpenAI-style wrapper, `minItems` /
`maxItems` on the shots array) has not been confirmed against a live call. The adapter
strips the OpenAI wrapper and forwards only the inner `schema` object; if Gemini
rejects a keyword it will surface as a `ProviderResponseError` the first time a real
key is used, not in the test suite (which runs the request/response contract against a
mocked transport, not the real API).

---

## 7. Cost model

Per finished film, roughly 2.5 minutes / 30 shots:

| Item | Cost |
|---|---|
| Script + characters (LLM) | $0.05 |
| Character sheets (5 × FLUX schnell) | $0.02 |
| Shot stills (30 × Qwen-Image-Edit) | $0.60 |
| Narration + dialogue (Kokoro, self-hosted) | ~$0.00 |
| Music (ACE-Step) | $0.01 |
| **Video clips (30 × Wan 2.2 @ ~$0.20)** | **$6.00** |
| Render compute | $0.20 |
| **Total** | **≈ $6.90** |

Everything except the video clips totals ~$0.90, and it is all reusable across Preview
iterations. The $6 is spent once, when the user commits to the Final render.

**Implied pricing:** ~$25–30 per finished film, or the credit equivalent
(2,500–3,000 credits).

> **Correction (M6, implemented).** The retail prices that follow from this table now exist
> in `credits/pricing.py`: 80 credits a clip and 60 for the Final render (M6-D3), which put
> a 30-shot, 5-character film at ≈2,974 credits — inside the band above. **These numbers
> have never been checked against a real provider bill**, because no image, speech, music or
> video model has been called; this table was verified on 2026-09-09 and §13 already says to
> re-check it before wiring a provider up. Do that before charging anyone.

---

## 8. Constraints imposed by image-to-video

These flow backwards from stage 5 into stages 2–4, which is why the video decision had to
be settled before the data model.

| Constraint | Cause | Consequence |
|---|---|---|
| Shots must be ≤ 5 s | hard clip-length limit on every current I2V model | `shots.duration_sec` has a DB constraint; the script generator's JSON schema enforces it |
| Every shot needs a **motion prompt** distinct from its image prompt | I2V models take image + motion description | one extra field per shot, authored by the LLM in stage 2 |
| Video models return **silent** clips | no audio in Wan 2.2 output | narration/dialogue/music are laid over in Remotion; the audio design is unchanged |
| **Lip-sync is unsolved cheaply** | I2V models do not sync mouths to our TTS | v1 biases the script toward narration, reaction shots, and off-screen dialogue; `dialogue_kind` exists to express this. A lip-sync step is a post-v1 addition |

Lip-sync is the honest weak spot of this design. It is contained: it affects prompt
strategy and one enum, not the architecture.

---

## 9. Milestones

Each milestone is independently demonstrable. AI spend stays near zero until M3.

### M1 — Foundation
Signup/login, create and list Projects, prose story editor with debounced autosave, soft
delete.
**Done when:** a user signs up, creates a Project, types a story, closes the tab, and finds
the text intact on return.
**AI spend:** $0

### M2 — Script
Story → scenes → shots, with image prompt, motion prompt, duration, camera, and
narration/dialogue per shot. Full editing of every field. **Staleness engine live**
(`input_hash` + `recompute_staleness`), with an "out of date" badge in the UI.
**Done when:** a story generates an editable shot list; editing the story marks the
script stale without destroying it.
**AI spend:** free tier

### M3 — Cast
Character extraction with canonical descriptions; character sheet image generation.
**Credit system live** end to end: pricing table, quote, hold, settle, refund, ledger.
**Done when:** a quote is shown before generating, the balance moves correctly, and a
failed generation refunds in full.
**AI spend:** ~$0.02/Project

> **Correction (M3, implemented).** Two scope lines moved when M3 was built:
>
> - **`assets` and object storage landed here, not in M4** (M3-D1). M3 generates character
>   sheets, and they have to be stored somewhere; there is no coherent M3 without it.
>   Storage sits behind a `Storage` protocol with a local-disk implementation. The S3/R2
>   implementation is deferred until something *outside* the api needs to read a file,
>   which is M5's render service.
> - **`shot_characters` did not land here** (M3-D2). Nothing in M3 reads it, and populating
>   it needs an LLM pass mapping characters onto the shot list — work M4's shot-image
>   generation must do anyway. M4 creates and populates it together.
>
> M3 also brought forward the **moderation gate** (§4.5), which M2 deferred to "the
> milestone where the credit gate exists": a blocked prompt must fail before a hold is
> taken, so it belongs wherever the hold is.

### M4 — Shots
Shot still generation using character sheets as references. Speech generation per shot.
Per-shot regenerate. Staleness propagates from characters through to shot stills.
Creates and populates **`shot_characters`**, which M3 deliberately did not (M3-D2).
The `assets` table it was to introduce already exists, from M3 (M3-D1).
**Done when:** every shot has a still whose characters visibly match their sheets, plus
an audio clip; editing a character marks exactly the right stills stale.
**AI spend:** ~$0.60/Project

> **Correction (M4, implemented).** Three things moved when M4 was built:
>
> - **`map_shot_characters` is a job kind** (M4-D1); see §5.4.
> - **Every generated artifact keys on a narrow *projection* of its parent, not the
>   parent's whole `content_hash`** (M4-D2, M4-D3). A still is drawn from `image_prompt`
>   and `camera`; a clip is read from `speech_text`, `dialogue_kind` and the speaker's
>   `voice_id`; the casting pass sees `image_prompt`, `camera` and `speech_text`. Hashing
>   more than that charges the user to regenerate byte-identical work — and where the
>   surplus field is one the job itself writes, as `speaker_character_id` was, it charges
>   them *every time, forever*. This is §4.1's rule honoured rather than bent: downstream
>   still keys on upstream's current content, just the part of it that is upstream **of
>   this artifact**.
> - **A still is refused when a character in the shot has no sheet** (M4-D6), before any
>   hold. Drawing it anyway produces the character drift §11 lists as a high-severity risk,
>   and leaves the staleness arithmetic permanently wrong.
>
> M4 also made **`characters.voice_id` user-editable** (M4-D3). It has existed since M3 and
> is already inside the character's `content_hash` and outside its visual hash, so changing a
> voice invalidates that character's dialogue and leaves their sheet alone, with no new
> machinery.

### M5 — Preview
Scene spec assembly, the Remotion render service, animated-stills Preview render with
full audio and music.
**Done when:** a user watches a complete, watchable draft of their film for free.
**AI spend:** ~$0

> **Correction (M5, implemented).** Four things moved when M5 was built:
>
> - **Object storage is still local disk, and the render service reads assets over
>   HMAC-signed URLs** (M5-D1). M3-D1 deferred S3/R2 "until something outside the api needs
>   to read a file, which is M5's render service". That moment arrived, and R2 was still not
>   the answer to it: what the render service needs is a URL it can GET without a cookie, and
>   that is twenty lines of HMAC over the route that already exists — not an account, a set
>   of credentials and an egress bill. The `Storage` protocol is untouched, so R2 remains an
>   independent later swap rather than a prerequisite for watching a film.
> - **The Preview render takes no hold and has no quote** (M5-D7). §4.2 and this section both
>   say Preview is free, and it is free for a reason: it is the approval gate that makes a $6
>   Final render humane. What stops a script pressing the button endlessly is the idempotency
>   key — an unchanged film starts no work at all — rather than a price.
> - **Music is a stub, not a model** (M5-D2). §6.3's Lyria row is corrected in place.
> - **A Preview is refused while any shot has no finished still** (M5-D4), before a job row
>   exists. Same shape as M4-D6: a film with holes in it is not the deliverable, and the only
>   repair is to notice, fix and render again.
>
> Two things §5.4 and §5.3 declared ahead were reached for the first time and needed **no
> migration at all**: `generate_music` and `render_preview` were already in `job_kind`'s
> CHECK from M2, and `audio_clips`' `music` kind and `project` owner type were already in theirs
> from M4-D4. That is the contrast with M4's `map_shot_characters`, which was not on §5.4's
> list and cost a hand-written drop-and-recreate.

### M6 — Film
Wan 2.2 clip generation per shot (still → clip), Final render assembling clips + audio,
download.
**Done when:** a user pays credits, waits, and downloads a real AI-generated MP4.
**AI spend:** ~$6/Project

> **Correction (M6, implemented).** Three things:
>
> - **No Wan 2.2, and no video adapter at all** (M6-D9). `VideoProvider`, the job, the
>   pricing, the hash chain, the Final composition and the download are all built and
>   verified; the clips come from a stub that encodes a real MP4. Wan 2.2 and Veo 3.1 Lite
>   are both billed per second, this project's key has no billing, and M5-D2 had already
>   settled the rule: an adapter that cannot be called once is an adapter written against a
>   guess. So the pipeline is complete and the model is a config line that has never been
>   set — which makes the "real AI-generated" in *Done when* the one part of this milestone
>   that is **not** met. AI spend was therefore $0, not ~$6.
> - **A clip keys on the still's `content_hash`, not on the shot** (M6-D1). §4.1's graph
>   already says `shot_image → shot_clip`; what M6 adds is that the projection beside it is
>   `{motion_prompt, duration_sec}` — the two fields §3.3's `animate()` takes besides the
>   picture. `motion_prompt` finally has a hash to belong to: M5-D5 kept it out of the
>   Preview render's, because a Preview never reads it.
> - **A Final is refused unless every shot has a clip** (M6-D7), before the hold — the same
>   shape as M5-D4 and M4-D6. A clip from a *stale* still is allowed (M6-D2): §11's
>   mitigation is that stills are approved before any clip is made, and a user animating a
>   still they can see is that approval.

**M5 is the first genuinely impressive demo, and it costs almost nothing to reach.**

> **Status (2026-09-18).** M1–M6 are all implemented. Everything in §10 remains out of
> scope, and the three generative models the spec picked for images, speech and video have
> never been called from this account — every milestone from M3 on ships its adapter
> boundary and its stub, and the boundary is the thing that makes "never called" a config
> problem rather than a rewrite. See each milestone's decision record for what is verified
> and what is not.

### M7 — Performed scenes (added 2026-12-05)
The cast performs the script: every clip is generated from the shot's text plus the
reference sheets of the characters in it, and on-screen dialogue is spoken in the
character's own voice, lip-synced. Optional story expansion from a short premise. Shots
up to 8 s. The Final carries each clip's own sound. Full design in section 14; tasks in
`docs/superpowers/plans/2026-12-05-m7-performed-scenes.md`.
**Done when:** a two-character, six-shot Project, started from a three-sentence premise,
renders a Final in which both characters are recognisably the same person in every shot
they appear in, and every on-screen line is spoken by its character, in that character's
voice, with moving lips — on the local stack for $0, then once on the production stack.
**AI spend:** $0 locally; ~$5 for one six-shot production run.

---

## 10. Out of scope for v1

Designed around, deliberately not built:

| Deferred | Why it is safe to defer |
|---|---|
| **Stripe checkout** | The hard part is the ledger and metering (M3). Grant credits manually until M6 works; checkout is a ~2-day addition. |
| ~~**Lip-sync**~~ | **No longer deferred — M7 brings it in scope (section 14).** Done by the video model itself, from the speaker's voice line, not as a separate post-pass. |
| **Burned-in captions** | Remotion handles this well once the audio timeline exists; a modest later add. |
| **Per-character LoRA training** | A whole training subsystem. Reference conditioning ships first; a `training_kind` on `characters` can be added without schema surgery. |
| **Collaboration / sharing** | No multi-user Projects in v1. |
| **Films longer than 3 minutes** | Would force chunked, resumable rendering. |
| **Mobile app** | Responsive web only. |

---

## 11. Open risks

| Risk | Severity | Mitigation |
|---|---|---|
| **Lip-sync absent** | high (perceived quality) | ~~Script strategy biases to narration and reaction shots.~~ M7: audio-driven video models speak the line (section 14.3). |
| **Character drift between clips** | high | Stills are approved before any clip is generated, and each clip is conditioned on its approved still — so drift is bounded to within a single 5 s clip. M7 adds the character sheets themselves as references on every clip, so identity is held through the clip, not only at its first frame. |
| **Voice drift between clips** (M7) | high | Models that invent speech from the prompt pick a new voice every call. M7 always generates the line first, in the character's fixed `voice_id`, and passes that audio in (section 14.3). |
| **Per-film cost triples** (M7) | high | Performed 8 s clips cost ~$0.80 each on Seedance 2.0 vs ~$0.20 for a 5 s I2V clip. Per-second pricing (section 14.6); Preview stays free; local stack for every iteration. |
| **Video model price volatility** | medium | Adapter boundary plus an Apache-2.0 default whose weights can be self-hosted if hosted prices rise. |
| **Free LLM tiers disappearing** | medium | Adapter boundary; paid fallback configured from day one. |
| **Three runtimes is real ops cost** | medium | The render service is stateless with a two-endpoint contract; the scene spec is versioned. |
| **Unit economics at ~$7/film cost** | medium | Preview absorbs iteration for free; Final is a single deliberate spend with a quote shown first. |
| **Abuse / NSFW generation** | medium | Prompt moderation before any hold is taken (section 4.5); `moderation_state` for review. |
| **Long render times hurting UX** | low | Job rows carry progress; the UI polls. Users already accept waiting for video. |

---

## 12. Decisions log

Recorded so they are not relitigated.

| Decision | Choice |
|---|---|
| Product shape | Real SaaS with users |
| Container noun | **Project** |
| Video engine | Real image-to-video (Wan 2.2), with a free stills-based Preview as the draft gate |
| Stack | Next.js + Python/FastAPI + Node/Remotion render service |
| Character consistency | Reference-image conditioning (no fine-tuning) |
| Billing | Prepaid credits, metered per AI call, append-only ledger |
| Project size | 1–3 min, 10–30 shots |
| v1 audio | Narration + dialogue + music + SFX (no captions) |
| Architecture bet | Content-addressed artifacts with explicit staleness |
| Local dev provider (2026-09-13) | Google Gemini (Flash-Lite for LLM now; Nano Banana/Imagen, Veo 3.1 Lite, Lyria for image/video/music when those adapters are built) — interim, swappable, not a production choice (section 6.3) |

All decisions dated 2026-09-09 except where a row states otherwise.

---

## 13. Sources

Pricing and licence facts were verified on 2026-09-09 and should be re-checked before
each provider is wired up.

- [Cheapest AI video generation APIs 2026](https://www.atlascloud.ai/blog/guides/cheapest-ai-video-generation-api-2026)
- [Wan 2.2 pricing: open weights vs API vs hosted](https://flowith.io/blog/wan-ai-pricing-2026-free-open-weight-vs-api-vs-hosted/)
- [LTX-2.5 open weights announcement](https://venturebeat.com/technology/ltx-2-5-can-generate-a-10-second-ai-video-from-an-image-in-just-6-8-seconds-on-nvidia-superchips-and-its-open-weights)
- [LTX model licence](https://ltx.io/model/license)
- [Cheapest image generation models](https://www.siliconflow.com/articles/the-cheapest-image-gen-models)
- [Image model pricing comparison](https://pricepertoken.com/image/cheapest)
- [Best open-source TTS 2026](https://findskill.ai/blog/best-open-source-tts-2026/)
- [Kokoro vs XTTS vs Chatterbox](https://localaimaster.com/blog/kokoro-vs-xtts-vs-chatterbox)
- [ACE-Step 1.5](https://github.com/ace-step/ACE-Step-1.5)
- [Best open-source AI music models](https://boppy.me/blog/best-open-source-ai-music-models)
- [OpenRouter free models list](https://costgoat.com/pricing/openrouter-free-models)
- Claude model IDs and pricing: from the bundled `claude-api` skill reference (cached 2026-06-24)

---

## 14. Amendment — the cast performs the script (2026-12-05, M7)

**Why.** Text-to-video tools produce one good clip, but over a long story the scenes come
out wrong and the characters change from shot to shot. M1–M6 fixed the *story* half of
that (a script the user approves, a cast with locked sheets) but delivered the film as
animated stills under a voice-over, because spec section 8 assumed no video model could
take character references or sync lips. That assumption is now false. M7 keeps every
stage and changes what a clip is made from.

Where this section disagrees with sections 1, 4.2, 8, 10 or 11, this section wins.

### 14.1 The pipeline after M7

| # | Stage | What changes |
|---|---|---|
| 1 | **Story** | New, optional: **"Write the full story"** expands a short premise into full prose (`expand_story` job). The premise is kept in `stories.premise` so the user's own words are never overwritten. |
| 2 | **Script** | The script prompt now **prefers on-screen dialogue** and staged action over narration. Each shot still has one speaker at most (shot / reverse-shot); `motion_prompt` becomes the shot's *action* — what the characters do. Shots may run to **8 s**. |
| 3 | **Cast** | Unchanged: one canonical sheet and one `voice_id` per character. Both are now inputs to every clip that character is in. |
| 4 | **Shots** | Speech per shot as before — it is now the **driving audio** of an on-screen line, not a voice-over. The still is **optional**: when present it is the clip's first frame; when absent the clip is made from text + references alone. |
| 5 | **Film** | Each clip is a performed scene: **text + every in-shot character's sheet + (for on-screen dialogue) the speaker's voice line → video with lip-synced speech**. The Final plays each clip's own sound; narration and music lie on top. Preview (stills + audio, free) stays as a storyboard. |

### 14.2 What a clip is made from

```
prompt      = scene heading/location + shot action (motion_prompt) + the quoted line and who says it
refs        = canonical sheet of every character in shot_characters, in the M4 sheet order
first_frame = the approved still, if one exists (optional)
audio       = the shot's dialogue AudioClip, only when dialogue_kind = on_screen
```

All four are parents of the clip's `input_hash` (section 4.1): redrawing a sheet,
re-recording a line, or rewording the action makes the clip stale. A shot with an
on-screen line refuses to animate until its line is recorded, and a shot with a
character who has no sheet refuses, the same as a still does (M4-D6).

### 14.3 Voice consistency

A model that invents speech from the prompt picks a new voice on every call, so the same
character sounds different in every shot. M7 therefore **always** records the line first
in the character's fixed `voice_id` (Kokoro locally, Gemini TTS in production) and hands
that audio to the video model. Every video adapter declares one of three audio modes:

| `audio_mode` | Meaning | Final render |
|---|---|---|
| `driven` | Takes our audio and lip-syncs to it; the clip's soundtrack *is* our line | play clip audio, do not lay the line again |
| `native` | Generates its own speech from the quoted line; voice is the model's | play clip audio; voice drift is accepted and shown to the user |
| `none` | Silent output | mute clip, lay our line over it (M6 behaviour) |

### 14.4 Models

**Production (hosted, per-second billing)** — all accept text + several character
reference images; verified as available on 2026-12-05, prices from third-party hosts and
to be re-checked when the adapter is built:

| Model | References | Audio | Price | Role |
|---|---|---|---|---|
| **Seedance 2.0** (ByteDance) | up to 9 images, 3 videos; start/end frame | reference audio in; native audio out | ~$0.08–0.10/s | **Default.** The only one that takes sheets, first frame *and* our voice line in one call |
| **Kling O3** | "Elements" (front + side views per character) + scene images | native | ~$0.14/s with audio | First fallback |
| **Wan 2.6 / 2.7 R2V** (Alibaba) | up to 5 images/videos, mapped to "character1…" in order | native | per second | Second fallback; Apache-2.0 lineage |
| **Veo 3.1** (Google) | 1–3 reference images | `native` only — voice not controllable | ~$0.15–0.40/s | Existing adapter extended; not the Lite model (check that Lite takes references before relying on it) |
| Happy Horse 1.0 | up to 9 images | — | — | Noted, not planned |

Reached through **one gateway adapter** (Vercel AI Gateway, which lists Seedance 2.0,
Kling, Wan and Veo under one reference-to-video API) so switching model is a
`VIDEO_MODEL` change, not a new adapter. Veo keeps its direct adapter.

**Local development (free, RTX 3060 12 GB, via ComfyUI + ComfyUI-WanVideoWrapper)**:

| Model | Inputs | Used for | Expectation |
|---|---|---|---|
| **HuMo 1.7B** (ByteDance) | text + character image + **audio** | shots with on-screen dialogue (`driven`) | 480p, several minutes per clip, ~4 s max |
| **Phantom-Wan 1.3B** (ByteDance) | text + up to 4 subject images | shots without dialogue | 480p, ~5 s max |
| Wan 2.1 VACE 1.3B | text + reference images | fallback for Phantom | 480p |
| InfiniteTalk / MultiTalk | image + several audio tracks | two characters talking in one shot | too heavy for 12 GB; noted only |

The 14B variants (Phantom ~70 GB VRAM recommended) do not fit the dev GPU. Licences:
check each checkpoint's licence before any of these is used in production; they are
chosen for development only.

### 14.5 Shot length

The cap moves from 5.0 s to **8.0 s** (`ck_shots_duration_sec`, `MAX_SHOT_SECONDS`, the
script schema). Veo takes 4/6/8 s, Seedance up to 15 s, Kling 5/10 s. Local models top
out at ~4–5 s; their clips are shorter than the shot and the render holds the last frame.
That is a development-only ceiling.

### 14.6 Cost

A performed clip is priced **per second**, not flat: **30 credits/s** (≈3× Seedance's
~$0.10/s). A 30-shot film of ~6 s shots ≈ 5,400 credits ≈ $54 retail, against ≈ $18 of
provider cost. Section 7's $6.90 film no longer holds; Stripe (section 10) is now a
prerequisite for anyone finishing a film. `expand_story` is priced like
`generate_characters` (5 credits).

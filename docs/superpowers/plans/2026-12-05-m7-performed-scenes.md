# M7 — Performed Scenes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every clip becomes the cast performing its shot. The clip is generated from the shot's text, the reference sheets of every character in it, and the speaker's own recorded voice line, so faces and voices stay the same across the film. Optionally, AI first expands a short premise into the full story.

**Architecture:** No new stage and no new service. Three things change. `VideoProvider.animate` gains `refs` and `audio` and declares an `audio_mode`. The clip request gathers those inputs and hashes all of them. The Final plays each clip's own sound when its provider produced the speech. Two new video adapters sit behind the existing registry: a ComfyUI adapter for local development (HuMo 1.7B for dialogue shots, Phantom-Wan 1.3B for other shots) and a gateway adapter for production (Seedance 2.0 by default; Kling O3 and Wan 2.7 R2V by changing `VIDEO_MODEL`). The existing Veo adapter learns `referenceImages`. A new `expand_story` job writes the full story from a premise.

**Tech Stack:** FastAPI, SQLAlchemy 2, Alembic, arq, httpx, pytest (backend) · Next.js 16 / React 19, vitest (web) · Remotion (render) · ComfyUI + ComfyUI-WanVideoWrapper, Kokoro, Docker Model Runner (local models).

**Spec:** `docs/superpowers/specs/2026-09-09-framemeld-design.md`, **section 14**, which overrides sections 1, 4.2, 8, 10 and 11 wherever they disagree. Read section 14 before starting any task.

## Global Constraints

- Every provider still defaults to `stub`. Turning a real model on stays a deliberate `.env` edit, and the test suite stays free.
- Registries never fall back. An unknown `VIDEO_PROVIDER` raises `ValueError`, as `providers/video/registry.py` does today.
- Shot cap: `0 < duration_sec <= 8.0` (spec 14.5), enforced by the DB check `ck_shots_duration_sec`, by `MAX_SHOT_SECONDS`, and by the script JSON schema.
- Clip price: `30` credits per second, rounded up to a whole credit (spec 14.6). `expand_story` costs `5`.
- A clip's `input_hash` covers prompt, refs, first frame and audio (spec 14.2). If any input is missing from the hash, the user is charged for a stale clip.
- The inputs a clip is made from are written to the clip row when the hold is taken, and the worker reads them from the row, never from the shot. This is the existing M4/M6 rule.
- Audio modes are exactly `"driven" | "native" | "none"` (spec 14.3).
- A shot with an on-screen line refuses to animate until the line is recorded. A shot with an in-shot character who has no sheet refuses too, with the same 409 message shape as `MissingSheets`.
- Moderation runs on any user-derived text a model reads before the hold, exactly as `request_clip` does today for script-only clips.
- Live API tests are opt-in behind `FRAMEMELD_LIVE_*` env vars, and are skipped by default.
- Commit messages are conventional (`feat:`, `fix:`, `docs:`).

## Review Focus

1. **The speaker is not in `shot_characters`.** The narrator speaks, or the casting pass missed the speaker. Expected: the speaker's sheet is still sent as a reference, because a driven model needs the face it animates. Task 5 pins this.
2. **The line is re-recorded with a different voice after the clip exists.** Expected: the clip goes stale. A `driven` clip's soundtrack is the old voice, so a Final built from it would be wrong. Task 5 pins this.
3. **The provider is `native` (Veo), but the Final would also lay our TTS line.** Expected: there is exactly one voice on the soundtrack, never both. Task 7 pins this.
4. **The user edits the premise after expanding it.** Expected: the expanded story is never overwritten without an explicit second click, and the premise column keeps what was expanded. Task 3 pins this.
5. **The local model returns a 4 s clip for an 8 s shot.** Expected: the render holds the last frame for the rest of the shot. The render does not fail and the timeline does not shrink. Task 7 pins this.

---

### Task 1: Lift the shot cap to 8 seconds

**Files:**
- Create: `services/backend/migrations/versions/<rev>_shot_cap_8s.py`
- Modify: `services/backend/src/framemeld/models/script.py` (`MAX_SHOT_SECONDS`)
- Modify: `services/backend/src/framemeld/script/generation.py` (the `_SYSTEM` line "at most 5 seconds")
- Modify: `apps/web` duration inputs that hard-code `5` (grep `max={5}` / `5.0`)
- Test: `services/backend/tests/test_models_script.py`, `tests/test_script_generation.py`

**Interfaces:**
- Produces: `MAX_SHOT_SECONDS = Decimal("8.0")`. Every later task reads this constant and never a literal.

- [ ] **Step 1: Write failing tests.** `test_a_shot_may_last_eight_seconds` inserts a shot with `duration_sec=Decimal("8.0")` and commits. `test_a_shot_may_not_last_more_than_eight` expects `IntegrityError` at `8.01`. `test_schema_caps_duration_at_max_shot_seconds` asserts the script schema's shot `duration_sec.maximum == 8.0`.
- [ ] **Step 2: Run.** `pytest tests/test_models_script.py tests/test_script_generation.py -k "eight or max_shot"`. Expected: FAIL.
- [ ] **Step 3: Implement.** Create the Alembic revision with `op.drop_constraint("ck_shots_duration_sec", "shots")` and `op.create_check_constraint("ck_shots_duration_sec", "shots", "duration_sec > 0 AND duration_sec <= 8.0")`. The downgrade restores `5.0` and first clamps rows with `UPDATE shots SET duration_sec = 5.0 WHERE duration_sec > 5.0`. Change the constant. Make the prompt line read the constant: `f"at most {MAX_SHOT_SECONDS:g} seconds"`.
- [ ] **Step 4: Run** the tests above, then `alembic upgrade head && alembic check`. Expected: PASS, and no drift.
- [ ] **Step 5: Commit** `feat: let a shot run to eight seconds`.

### Task 2: A script that is performed, not narrated

**Files:**
- Modify: `services/backend/src/framemeld/script/generation.py` (`_SYSTEM`)
- Modify: `services/backend/src/framemeld/script/hashes.py` (`PROMPT_VERSION = 3`)
- Test: `services/backend/tests/test_script_generation.py`

**Interfaces:**
- Produces: the same `SCRIPT_JSON_SCHEMA` shape, with no field renames. `motion_prompt` now means "what the characters do", and `speech_text` + `speaker` on an `on_screen` shot is the line that the character speaks on camera.

- [ ] **Step 1: Write failing tests.**
  - `test_prompt_prefers_on_screen_dialogue`: asserts `"on_screen"` appears in `_SYSTEM` as the preferred kind, and the old sentence "Characters' mouths cannot be synchronised" is gone.
  - `test_prompt_says_one_speaker_per_shot`.
  - `test_prompt_version_is_3`.
- [ ] **Step 2: Run** `pytest tests/test_script_generation.py -k "prompt"`. Expected: FAIL.
- [ ] **Step 3: Rewrite the rules in `_SYSTEM`.**
  - Characters speak their own lines on camera (`dialogue_kind: "on_screen"`, `speaker` set).
  - Narration is for transitions only.
  - At most one speaker per shot. Cut to the other character for a reply (shot / reverse-shot).
  - `motion_prompt` describes the action and performance, not the camera alone.
  - `image_prompt` stays self-contained.
  - A line must fit its shot: at most about 2.5 words per second of `duration_sec`.
  - Bump `PROMPT_VERSION` to 3 (existing scripts correctly go stale).
- [ ] **Step 4: Run** the tests, then `pytest tests/test_script_*`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: write scripts the cast performs`.

### Task 3: Expand a premise into the full story

**Files:**
- Create: `services/backend/migrations/versions/<rev>_story_premise_expand_job.py`
- Create: `services/backend/src/framemeld/melds/expansion.py` (prompt, `build_expand_messages`, `EXPAND_PROMPT_VERSION = 1`)
- Modify: `models/meld.py` (`Story.premise: Mapped[str]`, `Text`, default `""`), `models/job.py` (`JobKind.EXPAND_STORY = "expand_story"`), `credits/pricing.py` (`JobKind.EXPAND_STORY: 5`), `melds/service.py`, `melds/router.py`, `worker.py` (`run_expand_story` / `expand_story`, registered in `WorkerSettings.functions`)
- Modify: `apps/web/components/studio/StoryStage.tsx`, `apps/web/lib/api.ts`
- Test: `services/backend/tests/test_story_expand.py`, `apps/web/test/storyStage.test.tsx`

**Interfaces:**
- Produces: `POST /melds/{meld_id}/story/expand` with body `{"premise": str, "replace": bool}`. Returns `202 {"job_id": ...}`. Returns `409` when the story already has text and `replace` is false.
- Produces: `async def request_story_expansion(db, user_id, meld_id, premise: str, replace: bool) -> JobDispatch | None` in `melds/service.py`.
- Consumes: `ensure_job`, `hold`, `check_and_record`, `get_llm_provider` (existing).

- [ ] **Step 1: Write failing tests** in `test_story_expand.py`:
  - `test_expanding_writes_story_and_keeps_premise`: with the stub LLM, after the job runs, `story.text` is non-empty and `story.premise == premise`.
  - `test_expanding_over_existing_text_needs_replace`: returns 409 and leaves the text unchanged.
  - `test_expanding_holds_and_settles_5_credits`.
  - `test_expanding_a_blocked_premise_is_422_and_charges_nothing`.
  - `test_same_premise_twice_is_one_job`: the idempotency key is `expand_story` + story id + hash(premise, `EXPAND_PROMPT_VERSION`, llm provider/model).
- [ ] **Step 2: Run** `pytest tests/test_story_expand.py`. Expected: FAIL.
- [ ] **Step 3: Implement.**
  - The migration adds `stories.premise` (`server_default ''`) and widens the `job_kind` CHECK with `expand_story`, the same way the M4 migration added `map_shot_characters`.
  - The LLM call uses plain text output (`json_schema=None`).
  - The system prompt says: "Expand this premise into a complete short story of 600–1,500 words for a 1–3 minute film. Keep every name and event the premise gives. Name each character. Write scenes with dialogue."
  - The worker writes `story.text`, recomputes `story.content_hash` with the existing helper, and calls `recompute_staleness`. The script then correctly goes stale.
  - The stub LLM returns a deterministic expansion: the premise repeated under a heading is enough.
- [ ] **Step 4: Add the web control.** On the Story stage, add a "Write the full story" disclosure: a premise textarea plus a button. When the story has text, show a confirm dialog ("Replace your story?") before sending `replace: true`. While the job runs, show the existing running-job indicator. The web test `story stage asks before replacing text` asserts that `confirm` is called and that `replace: true` is sent only after it.
- [ ] **Step 5: Run** `pytest tests/test_story_expand.py` and `npx vitest run test/storyStage.test.tsx`. Expected: PASS.
- [ ] **Step 6: Commit** `feat: write the full story from a premise`.

### Task 4: `VideoProvider` takes references and a voice line

**Files:**
- Modify: `services/backend/src/framemeld/providers/video/base.py`, `stub.py`, `gemini.py` (signature only in this task)
- Test: `services/backend/tests/test_providers_video_stub.py`, `tests/test_providers_video_veo.py`

**Interfaces:**
- Produces:

```python
AudioMode = Literal["driven", "native", "none"]

class VideoProvider(Protocol):
    name: str
    model: str
    audio_mode: AudioMode
    max_refs: int                      # how many reference images the model accepts

    async def animate(
        self,
        *,
        prompt: str,                   # scene + action + quoted line and speaker
        refs: list[bytes],             # character sheets, in sheet order, len <= max_refs
        first_frame: bytes | None,     # the approved still, if any
        audio: bytes | None,           # WAV of the on-screen line, only for driven/native callers
        duration_sec: float,
        params: dict[str, Any],
    ) -> ProviderResult: ...
```

- `StubVideoProvider`: `audio_mode = "driven"`, `max_refs = 9`. With `audio` it muxes that WAV into the MP4 as an AAC track. Without `audio` the output stays silent. The flat colour now derives from `first_frame or refs[0] or prompt`.
- `VeoVideoProvider`: `audio_mode = "native"`, `max_refs = 3`. This task changes only the signature: `first_frame` replaces `image`, `prompt` replaces `motion_prompt`, and `refs` is ignored until Task 9.

- [ ] **Step 1: Write failing tests.**
  - `test_stub_muxes_driving_audio`: ffprobe shows one audio stream whose duration is within 0.1 s of the input WAV.
  - `test_stub_without_audio_is_silent`.
  - `test_stub_refuses_more_refs_than_max`: raises `ProviderRefusedError`.
  - `test_veo_declares_native_audio`.
- [ ] **Step 2: Run** `pytest tests/test_providers_video_stub.py tests/test_providers_video_veo.py`. Expected: FAIL.
- [ ] **Step 3: Implement** the protocol and the stub. The stub muxes with the same ffmpeg binary it already uses: `-i video -i audio.wav -c:v copy -c:a aac -shortest`.
- [ ] **Step 4: Run** the tests above. The worker call site breaks here, and Task 5 fixes it. To keep the suite green, update `run_generate_shot_clip` in the same commit to pass `first_frame=image, prompt=..., refs=[], audio=None`.
- [ ] **Step 5: Commit** `feat: give the video provider references and a voice line`.

### Task 5: Animate a shot from its cast and its line

**Files:**
- Modify: `services/backend/src/framemeld/shots/hashes.py`, `shots/service.py` (`request_clip`), `worker.py` (`run_generate_shot_clip`), `shots/generation.py` (`clip_prompt`)
- Test: `services/backend/tests/test_shots_jobs.py`, `tests/test_shots_hashes.py`, `tests/test_film_final.py`

**Interfaces:**
- Consumes: `_canonical_sheets(db, meld_id)` and the M4 sheet ordering (`shots/service.py`). Consumes the shot's `AudioClip` (owner = shot, kind = dialogue) and `get_video_provider().audio_mode` / `.max_refs` from Task 4.
- Produces:
  - `CLIP_PROMPT_VERSION = 2`.
  - `def clip_prompt(shot: Shot, speaker_name: str | None) -> str`. It joins `clip_scene_prompt(shot)` and `shot.motion_prompt`, and for on-screen dialogue adds `f'{speaker_name} says: "{shot.speech_text}"'`.
  - `def shot_clip_input_hash(prompt_hash: str, ref_content_hashes: list[str], first_frame_hash: str | None, audio_content_hash: str | None) -> str`. It replaces the two-argument form. `prompt_hash = canonical_hash({"kind": "clip_prompt", "prompt": prompt, "duration_sec": str(shot.duration_sec)})`. Provider, model and `CLIP_PARAMS` stay in the payload.
  - Clip row params written at hold time: `{"prompt": str, "ref_character_image_ids": [str], "audio_clip_id": str | None, "audio_mode": AudioMode, **CLIP_PARAMS}`. `source_image_id` is unchanged.
  - New 409 conditions in `request_clip`: `MissingSheets` (reuse the existing exception) and `MissingLine(shot_id)`, which says "Record this line first: the clip is lip-synced to it." `MissingLine` applies only when `dialogue_kind == on_screen` and `audio_mode != "none"`.

- [ ] **Step 1: Write failing tests:**
  - `test_clip_sends_every_in_shot_sheet_in_sheet_order`: two characters are in the shot. The stub records its `refs` call, and `refs` equals the two sheets' bytes in M4 order.
  - `test_speaker_sheet_is_sent_even_if_not_cast_in_shot` (Review Focus 1).
  - `test_on_screen_line_is_sent_as_audio`: the stub receives the AudioClip's bytes.
  - `test_on_screen_shot_without_recorded_line_is_409_and_holds_nothing`.
  - `test_in_shot_character_without_sheet_is_409`.
  - `test_redrawing_a_sheet_stales_the_clip`.
  - `test_rerecording_the_line_stales_the_clip` (Review Focus 2).
  - `test_refs_beyond_max_refs_are_truncated_in_sheet_order_and_hashed_as_sent`: the speaker is always kept.
  - `test_prompt_quotes_the_line_and_names_the_speaker`.
- [ ] **Step 2: Run** `pytest tests/test_shots_jobs.py tests/test_shots_hashes.py -k clip`. Expected: FAIL.
- [ ] **Step 3: Implement `request_clip`.**
  - Gather the inputs:
    - **refs**: the sheets of `shot_characters`, plus the speaker's sheet if the speaker is missing from them, in M4 order. Cap them at `max_refs`, keeping the speaker.
    - **first frame**: the still's content hash, or `None`.
    - **audio**: the shot's fresh dialogue AudioClip, only when the shot is on-screen dialogue.
  - Moderate `clip_prompt` when there is no still (existing rule).
  - Hash all of the inputs.
  - Write the params to the row at hold time.
- [ ] **Step 4: Implement the worker.** `run_generate_shot_clip` reads `prompt`, the ref image ids, `audio_clip_id` and `source_image_id` from the row. It loads their bytes through `get_storage()`. A missing asset is a `ProviderResponseError` with a user-facing message, matching the current still handling. It then calls `animate`, and stores `clip.params["has_speech"] = audio_mode in ("driven", "native") and shot was on_screen`.
- [ ] **Step 5: Run** `pytest tests/test_shots_* tests/test_film_final.py tests/test_staleness*`. Expected: PASS.
- [ ] **Step 6: Commit** `feat: animate each shot from its cast and its recorded line`.

### Task 6: Price a clip by the second

**Files:**
- Modify: `services/backend/src/framemeld/credits/pricing.py`, `shots/service.py` (call site), `shots/router.py` / schemas (quote shown before generation)
- Modify: `apps/web/components/ShotMediaCard.tsx` (the price label)
- Test: `services/backend/tests/test_credits.py`, `tests/test_shots_api.py`

**Interfaces:**
- Produces: `CLIP_CREDITS_PER_SECOND = 30` and `def quote_for_clip(duration_sec: Decimal) -> int`, which returns `ceil(duration_sec * 30)`. `JobKind.GENERATE_SHOT_CLIP` is removed from `QUOTES`, so calling `quote_for(GENERATE_SHOT_CLIP)` raises `KeyError`. That is deliberate: it forces every call site onto the per-second quote.
- Produces: the shot API response field `clip_quote: int`.

- [ ] **Step 1: Write failing tests.**
  - `test_clip_quote_is_30_per_second_rounded_up`: `4.0 → 120`, `6.1 → 183`, `8.0 → 240`.
  - `test_clip_hold_matches_quote_for_shot_duration`.
  - `test_quote_for_generate_shot_clip_raises`.
- [ ] **Step 2: Run** `pytest tests/test_credits.py tests/test_shots_api.py -k quote`. Expected: FAIL.
- [ ] **Step 3: Implement** the above. The web label reads `clip_quote` and drops its hard-coded 80.
- [ ] **Step 4: Run** the backend and web suites for touched files. Expected: PASS.
- [ ] **Step 5: Commit** `feat: price a performed clip by the second`.

### Task 7: The Final plays the cast's own voices

**Files:**
- Modify: `services/backend/src/framemeld/render/spec.py` (`SpecShot.clip_has_speech: bool = False`, `to_request`, `to_hash_payload`), `render/service.py` (`build_scene_spec`)
- Modify: `services/render/src/types.ts`, `services/render/src/remotion/Film.tsx`
- Test: `services/backend/tests/test_render_spec.py`, `tests/test_film_final.py`, render service `tsc`

**Interfaces:**
- Consumes: `clip.params["has_speech"]` from Task 5.
- Produces: scene spec `version: 2`. Each shot gains `clip_has_speech: boolean` and `clip_duration_sec: number | null`. The render service accepts both versions and treats a missing field as `false`.

- [ ] **Step 1: Write failing tests.**
  - `test_final_omits_dialogue_audio_when_clip_has_speech`: for a `driven` stub clip, the shot's `audio` list has no dialogue entry and `clip_has_speech` is true (Review Focus 3).
  - `test_final_keeps_narration_over_a_speaking_clip`.
  - `test_final_with_silent_clip_lays_the_line` (the M6 behaviour, kept for `none`).
  - `test_preview_never_sets_clip_has_speech`.
  - `test_short_clip_in_long_shot_keeps_shot_duration` (Review Focus 5): a 4 s clip in an 8 s shot gives a spec duration of 8.
- [ ] **Step 2: Run** `pytest tests/test_render_spec.py tests/test_film_final.py`. Expected: FAIL.
- [ ] **Step 3: Implement.** In `Film.tsx`, render `<OffthreadVideo src={shot.clip_url} muted={!shot.clip_has_speech} />`. Hold the last frame when the clip ends early: wrap the clip in a `<Sequence durationInFrames={clipFrames}>` and show a `<Freeze frame={clipFrames - 1}>` for the remainder. The clip's frame count comes from a new `clip_duration_sec` spec field, taken from `assets.duration_sec`. Bump the scene spec version constant on both sides.
- [ ] **Step 4: Run** the backend tests, `cd services/render && npx tsc --noEmit`, and one stub Final end to end through `dev.sh`. Expected: PASS. The Final has the stub's muxed tone exactly once per on-screen shot.
- [ ] **Step 5: Commit** `feat: let the Final play the cast's own voices`.

### Task 8: Local performed clips — HuMo and Phantom through ComfyUI

**Files:**
- Create: `services/backend/src/framemeld/providers/video/comfyui.py` (`ComfyUIVideoProvider`)
- Create: `services/backend/src/framemeld/providers/video/workflows/humo_1_7b.json`, `phantom_wan_1_3b.json` (ComfyUI API-format exports)
- Modify: `providers/video/registry.py` (`"comfyui"` branch), `config.py` (`comfyui_humo_model`, `comfyui_phantom_model`, `comfyui_video_timeout_seconds: int = 1800`), `.env.example`, `dev.sh`, `docs/superpowers/local-dev-providers.md`
- Test: `services/backend/tests/test_providers_video_comfyui.py`

**Interfaces:**
- Consumes: the Task 4 protocol, and the upload / queue / poll / fetch helpers pattern from `providers/images/comfyui.py`. Reuse that module's transport and error handling; don't copy it.
- Produces: `ComfyUIVideoProvider` with `name = "comfyui"` and `audio_mode = "driven"`.
  - `max_refs = 4`.
  - `model` = the HuMo model when `audio` is given, else the Phantom model.
  - `cost_usd = 0`.
  - Frames: `min(round(duration_sec * 16) + 1, 81)` for Phantom at 16 fps, and `min(round(duration_sec * 25) + 1, 97)` for HuMo at 25 fps. Shorter output is fine (Task 7).

- [ ] **Step 1: Probe and record** before writing code, the way `local-dev-providers.md` did for Kokoro and ComfyUI.
  - Install ComfyUI-WanVideoWrapper and download HuMo-1.7B and Phantom-Wan-1.3B (fp16/fp8).
  - Build each workflow in the ComfyUI UI with 1 reference + text (Phantom) and 1 reference + text + WAV (HuMo), then export the API JSON.
  - Record wall time, VRAM peak and output fps/frames on the RTX 3060 in `local-dev-providers.md`.
  - **Stop and report if either one does not fit in 12 GB with offloading.** Fallback: Wan 2.1 VACE 1.3B for Phantom; for HuMo, a still + LatentSync lip-sync pass (spec 14.4).
- [ ] **Step 2: Write failing tests** against a mocked `httpx.MockTransport`, the same pattern as `test_providers_image_comfyui.py`:
  - `test_audio_selects_humo_workflow_and_uploads_wav`.
  - `test_no_audio_selects_phantom_and_uploads_each_ref`.
  - `test_frames_capped_per_model`.
  - `test_comfy_error_is_provider_response_error`.
  - `test_live_humo` (skip unless `FRAMEMELD_LIVE_VIDEO_LOCAL=1`).
- [ ] **Step 3: Implement.** Load the workflow JSON and set the node inputs by node title, not by numeric id: the titles are `PROMPT`, `REF_1`…`REF_4`, `AUDIO`, `FRAMES`, `SEED`. Then upload the inputs, queue the prompt, poll it, and fetch the MP4.
- [ ] **Step 4: Run** `pytest tests/test_providers_video_comfyui.py`, then `FRAMEMELD_LIVE_VIDEO_LOCAL=1 pytest ... -k live`. Expected: PASS. The live test writes an MP4 with an audio stream.
- [ ] **Step 5: Wire up `dev.sh`.** `dev.sh up` starts ComfyUI with the video nodes when `VIDEO_PROVIDER=comfyui`.
- [ ] **Step 6: Commit** `feat: perform shots locally with HuMo and Phantom`.

### Task 9: Production performed clips — Seedance 2.0 through a gateway, and Veo references

**Files:**
- Create: `services/backend/src/framemeld/providers/video/gateway.py` (`GatewayVideoProvider`)
- Modify: `providers/video/gemini.py` (`referenceImages`), `providers/video/registry.py` (`"gateway"` branch), `providers/rates.py` (per-second USD by model), `config.py` (`video_gateway_base_url`, `video_gateway_api_key`), `.env.example`, `docs/superpowers/providers-decisions.md`
- Test: `services/backend/tests/test_providers_video_gateway.py`, `tests/test_providers_video_veo.py`

**Interfaces:**
- Produces: `GatewayVideoProvider` with `name = "gateway"` and `model = settings.video_model`, for example `bytedance/seedance-2.0`, `klingai/kling-o3`, `alibaba/wan-2.7-r2v`. It has a per-model capability table:

```python
GATEWAY_MODELS: dict[str, tuple[AudioMode, int, tuple[int, ...] | None]] = {
    # model: (audio_mode, max_refs, allowed_seconds or None for any up to 15)
    "bytedance/seedance-2.0": ("driven", 9, None),
    "klingai/kling-o3": ("native", 4, (5, 10)),
    "alibaba/wan-2.7-r2v": ("native", 5, None),
}
```
  The values above are **unverified**, and Step 1 replaces them with probed ones. An unknown model raises `ValueError` at construction.
- `VeoVideoProvider`: sends `instance["referenceImages"] = [{"image": {...}, "referenceType": "asset"}]` for up to 3 refs. If the probe shows that refs and a first frame can't be combined, it drops `first_frame` when refs are present and records that choice in `raw`.

- [ ] **Step 1: Probe and record** in `providers-decisions.md`, one paid call each and about $2 in total:
  - Seedance 2.0 through the gateway with 2 refs + a 6 s prompt + one WAV line. Does the output speak *our* audio (driven) or re-voice it?
  - Veo 3.1 with `referenceImages`: is it accepted on `veo-3.1-generate-preview`, and on Lite? Can it be combined with `image`?
  - Kling O3 with 2 elements.
  - Write down the exact request and response shapes, allowed durations and real prices, and fix `GATEWAY_MODELS` and `rates.py` from what was observed.
- [ ] **Step 2: Write failing tests** with a mocked transport:
  - `test_gateway_sends_refs_in_order_with_media_types`.
  - `test_gateway_sends_audio_only_for_driven_models`.
  - `test_gateway_rounds_duration_to_allowed_tier`: rounds **up**, matching how Veo's 4/6/8 is handled today.
  - `test_gateway_reports_cost_from_rates`.
  - `test_unknown_gateway_model_raises`.
  - `test_veo_sends_reference_images`.
  - The live tests `-k live` run behind `FRAMEMELD_LIVE_VIDEO=1`.
- [ ] **Step 3: Implement** both adapters. Follow the submit / poll / download / error mapping of the existing Veo adapter.
- [ ] **Step 4: Run** the mocked tests, then each live test once. Expected: PASS.
- [ ] **Step 5: Commit** `feat: perform shots in production with Seedance 2.0, Kling and Veo references`.

### Task 10: Show the cast in the clip

**Files:**
- Modify: `apps/web/components/ShotMediaCard.tsx`, `apps/web/components/studio/ShotsStage.tsx`, `apps/web/components/studio/FilmStage.tsx`, `apps/web/lib/api.ts`
- Modify: `services/backend/src/framemeld/shots/schemas.py` (clip view: `ref_character_ids`, `has_speech`, `audio_mode`)
- Test: `apps/web/test/shotMediaCard.test.tsx`

**Interfaces:**
- Consumes: `clip_quote` (Task 6) and the clip params (Task 5).

- [ ] **Step 1: Write failing web tests.**
  - `shows the sheets the clip will be made from`: avatars of the in-shot characters next to "Generate clip".
  - `disables generate with "Record the line first" when an on-screen line has no audio`.
  - `plays clip with sound when has_speech`: the `<video>` element is not `muted`.
  - `warns that the voice is the model's own when audio_mode is native`.
- [ ] **Step 2: Run** `npx vitest run test/shotMediaCard.test.tsx`. Expected: FAIL.
- [ ] **Step 3: Implement** the UI. Keep the existing card layout; add, don't restyle.
- [ ] **Step 4: Run** the full web suite and `tsc --noEmit`. Expected: PASS.
- [ ] **Step 5: Commit** `feat: show which characters and which line a clip is made from`.

### Task 11: Prove it and write it down

**Files:**
- Modify: `README.md` (Status, Layout rows for the new adapters), `docs/superpowers/STATUS.md`
- Create: `docs/superpowers/m7-decisions.md`

- [ ] **Step 1: Do the local proof run** (spec M7 "Done when"):
  - Start from a three-sentence premise with two characters and expand it.
  - Script, cast and sheets, then record the lines.
  - Animate 6 clips with `VIDEO_PROVIDER=comfyui`, then render the Final.
  - Record: are both characters recognisable in every shot? Is every on-screen line spoken by the right character, in the right voice, with moving lips? Record the timings too.
- [ ] **Step 2: Do the production proof run.** The same Meld with `VIDEO_PROVIDER=gateway` and `VIDEO_MODEL=bytedance/seedance-2.0`. Budget about $5.
- [ ] **Step 3: Write `m7-decisions.md`.** Cover what was probed, what it cost, and every place where reality disagreed with spec section 14. Correct section 14 in place with `> **Correction (M7, implemented).**` notes.
- [ ] **Step 4: Run all gates:** `pytest`, `ruff check src tests`, `ruff format --check src tests`, `alembic check`, web `vitest` + `tsc` + `eslint`, render `tsc`.
- [ ] **Step 5: Commit** `docs: close out M7`.

---

## Explicitly not in M7

- **Two characters speaking in one shot.** One speaker per shot (Task 2). InfiniteTalk / MultiTalk can do it, but they don't fit the dev GPU.
- **A separate lip-sync post-pass** (LatentSync, sync.so). Only if the Task 8 probe forces it.
- **Removing the Preview.** It stays as the free storyboard.
- **Stripe.** It is now needed to finish a film (spec 14.6), but it is its own plan.

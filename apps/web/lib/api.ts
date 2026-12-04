const BASE = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

export type User = { id: string; email: string };

export type ProjectSummary = {
  id: string;
  title: string;
  stage: string;
  status: string;
  aspect_ratio: string;
  created_at: string;
  updated_at: string;
};

export type Story = {
  text: string;
  /** The premise "Write the full story" last expanded into `text`, or "". */
  premise: string;
  content_hash: string;
  updated_at: string;
};

export type ProjectDetail = ProjectSummary & { story: Story | null };

/** No response is ever worth waiting on forever: without this a hung
 *  backend leaves the editor saying "Saving…" with the close warning armed
 *  and no way for the user to tell that nothing is happening. */
const DEFAULT_TIMEOUT_MS = 15_000;

type RequestInitWithTimeout = RequestInit & { timeoutMs?: number };

async function request<T>(path: string, init: RequestInitWithTimeout = {}): Promise<T> {
  const { timeoutMs = DEFAULT_TIMEOUT_MS, signal, ...rest } = init;
  const timeout = AbortSignal.timeout(timeoutMs);

  let response: Response;
  try {
    response = await fetch(`${BASE}${path}`, {
      ...rest,
      // Required so the HttpOnly session cookie travels cross-origin
      // (web on :3000, api on :8000). Omitting this is the single most
      // common cause of unexplained 401s here.
      credentials: "include",
      // AbortSignal.any so a caller's own cancellation still works. Passing
      // only the timeout would silently ignore it.
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
      headers: { "Content-Type": "application/json", ...(init.headers ?? {}) },
    });
  } catch (err) {
    // A deliberate cancellation is the caller's business — rethrow it
    // untouched so it is not mistaken for a failure and reported to a user.
    if (signal?.aborted) throw err;
    // Status 0 is this module's convention for "no answer at all". Callers
    // branch on 401 and 404; everything else, including this, falls through
    // to their "check your connection" path, which is the right message.
    throw new ApiError(
      0,
      timeout.aborted
        ? "The server took too long to respond."
        : "Couldn't reach the server.",
    );
  }

  if (!response.ok) {
    let detail = response.statusText;
    try {
      const body = await response.json();
      if (typeof body.detail === "string") detail = body.detail;
    } catch {
      // Body was not JSON; keep the status text.
    }
    throw new ApiError(response.status, detail);
  }

  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

/** Exposed only so the timeout -- the one behaviour this module adds that
 *  no public call can exercise on its own -- is testable. A visible,
 *  named seam is better than leaving it unguarded. */
export const __testing = { request };

export const signup = (email: string, password: string) =>
  request<User>("/auth/signup", { method: "POST", body: JSON.stringify({ email, password }) });

export const login = (email: string, password: string) =>
  request<User>("/auth/login", { method: "POST", body: JSON.stringify({ email, password }) });

export const logout = () => request<void>("/auth/logout", { method: "POST" });

export const me = () => request<User>("/auth/me");

export const listProjects = () => request<ProjectSummary[]>("/projects");

export const createProject = (title?: string) =>
  request<ProjectSummary>("/projects", {
    method: "POST",
    body: JSON.stringify(title ? { title } : {}),
  });

export const getProject = (id: string) => request<ProjectDetail>(`/projects/${id}`);

export const renameProject = (id: string, title: string) =>
  request<ProjectSummary>(`/projects/${id}`, { method: "PATCH", body: JSON.stringify({ title }) });

export const deleteProject = (id: string) => request<void>(`/projects/${id}`, { method: "DELETE" });

export const saveStory = (id: string, text: string, ifContentHash?: string) =>
  request<Story>(`/projects/${id}/story`, {
    method: "PUT",
    // Omitted rather than sent as null on the first save after a load,
    // when there is nothing to compare against yet.
    body: JSON.stringify(
      ifContentHash ? { text, if_content_hash: ifContentHash } : { text },
    ),
  });

/** 409 when the story already has text and `replace` is false. */
export const expandStory = (id: string, premise: string, replace: boolean) =>
  request<Job>(`/projects/${id}/story/expand`, {
    method: "POST",
    body: JSON.stringify({ premise, replace }),
  });

export const CAMERA_ANGLES = ["wide", "medium", "close", "insert", "establishing"] as const;
export const DIALOGUE_KINDS = ["none", "narration", "off_screen", "on_screen"] as const;

export type CameraAngle = (typeof CAMERA_ANGLES)[number];
export type DialogueKind = (typeof DIALOGUE_KINDS)[number];

export type Shot = {
  id: string;
  order_index: number;
  image_prompt: string;
  motion_prompt: string;
  /** A decimal string, not a number: the API serialises it from Decimal and
   *  the value goes straight back on the next edit. Parsing to a float and
   *  back would change 4.05 and make the shot look edited when it was not. */
  duration_sec: string;
  camera: CameraAngle;
  dialogue_kind: DialogueKind;
  speech_text: string;
  state: string;
  content_hash: string;
  updated_at: string;
};

/** A scene's own fields — what a PATCH returns.
 *
 *  Without `shots`, deliberately: the API's scene-edit response omits them
 *  (it does not load the relationship for a field edit), so a type that
 *  promised them would be a lie the compiler cannot catch.
 */
export type Scene = {
  id: string;
  order_index: number;
  heading: string;
  summary: string;
  location: string;
  time_of_day: string;
  state: string;
  content_hash: string;
  updated_at: string;
};

/** A scene with its shots — what the script listing returns. */
export type SceneWithShots = Scene & { shots: Shot[] };

export type ScriptView = {
  scenes: SceneWithShots[];
  stale_scenes: number;
  stale_shots: number;
};

export type Job = {
  id: string;
  kind: string;
  state: "queued" | "running" | "succeeded" | "failed" | "cancelled";
  attempts: number;
  error: string | null;
  /** 0-100 while a render runs; null for job kinds that cannot report it. */
  progress_pct: number | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
};

export const getScript = (projectId: string) => request<ScriptView>(`/projects/${projectId}/script`);

export const generateScript = (projectId: string) =>
  request<Job>(`/projects/${projectId}/script/generate`, { method: "POST" });

export const getJob = (projectId: string, jobId: string) =>
  request<Job>(`/projects/${projectId}/jobs/${jobId}`);

/** Stop a queued generation and get the hold back. Refused with a 409 once
 *  a worker has claimed it — by then the provider call is in flight and the
 *  money is committed. */
export const cancelJob = (projectId: string, jobId: string) =>
  request<Job>(`/projects/${projectId}/jobs/${jobId}/cancel`, { method: "POST" });

// Narrowed to exactly what the API's ScenePatch/ShotPatch declare. A wider
// Partial<Scene>/Partial<Shot> would let a caller pass e.g. `state` or
// `content_hash` — fields neither patch schema declares. The backend now
// rejects an unknown field outright (extra="forbid"), but catching the
// mistake here, at compile time, is friendlier than a 422 at request time.
export type ScenePatch = Partial<
  Pick<Scene, "heading" | "summary" | "location" | "time_of_day">
>;

export type ShotPatch = Partial<
  Pick<
    Shot,
    "image_prompt" | "motion_prompt" | "duration_sec" | "camera" | "dialogue_kind" | "speech_text"
  >
>;

export const updateScene = (projectId: string, sceneId: string, patch: ScenePatch) =>
  request<Scene>(`/projects/${projectId}/scenes/${sceneId}`, {
    method: "PATCH",
    body: JSON.stringify(patch),
  });

export const updateShot = (projectId: string, shotId: string, patch: ShotPatch) =>
  request<Shot>(`/projects/${projectId}/shots/${shotId}`, {
    method: "PATCH",
    body: JSON.stringify(patch),
  });

// --- Cast, credits and assets (M3) ---------------------------------------

export const CHARACTER_ROLES = ["lead", "supporting", "background"] as const;
export type CharacterRole = (typeof CHARACTER_ROLES)[number];

export type CharacterImage = {
  id: string;
  kind: string;
  is_canonical: boolean;
  state: string;
  /** Null until a generation succeeds. */
  asset_id: string | null;
  credits_spent: number;
  updated_at: string;
};

export type Character = {
  id: string;
  order_index: number;
  name: string;
  role: CharacterRole;
  description: string;
  appearance: string;
  /** Which voice reads this character's lines. Inside the character's
   *  content hash and outside their visual hash, so changing it invalidates
   *  their dialogue and leaves their sheet alone. */
  voice_id: string | null;
  state: string;
  content_hash: string;
  updated_at: string;
  sheet: CharacterImage | null;
};

export type CastView = {
  characters: Character[];
  stale_characters: number;
  stale_sheets: number;
};

export type Pricing = { version: number; quotes: Record<string, number> };

/** The asset route is derivable from an id, so there is no URL field on
 *  the API's response -- a stored URL would be a second thing to keep
 *  true. Rendered straight into an <img src>, which relies on the session
 *  cookie being sent with a subresource request: fine while web and api
 *  are same-site, and the reason M5's signed URLs exist. */
export const assetUrl = (assetId: string) => `${BASE}/assets/${assetId}`;

/** Saves rather than opens. The HTML `download` attribute is ignored for
 *  cross-origin URLs and web and api are different origins, so the header
 *  has to come from the server. */
export const assetDownloadUrl = (assetId: string) =>
  `${BASE}/assets/${assetId}?download=true`;

export const getCast = (projectId: string) => request<CastView>(`/projects/${projectId}/cast`);

export const generateCast = (projectId: string) =>
  request<Job>(`/projects/${projectId}/cast/generate`, { method: "POST" });

export const generateSheet = (projectId: string, characterId: string) =>
  request<Job>(`/projects/${projectId}/characters/${characterId}/sheet`, { method: "POST" });

// Narrowed to exactly what the API's CharacterPatch declares, so passing
// `state` or `content_hash` is a compile error rather than a 422.
export type CharacterPatch = Partial<
  Pick<Character, "name" | "role" | "description" | "appearance" | "voice_id">
>;

export const updateCharacter = (projectId: string, characterId: string, patch: CharacterPatch) =>
  request<Character>(`/projects/${projectId}/characters/${characterId}`, {
    method: "PATCH",
    body: JSON.stringify(patch),
  });

export const getBalance = () => request<{ balance: number }>("/credits");
export const getPricing = () => request<Pricing>("/credits/pricing");

// --- Shots: stills and speech (M4) ---------------------------------------

export type ShotImage = {
  id: string;
  state: string;
  /** Null until a generation succeeds. */
  asset_id: string | null;
  /** Which sheets this picture was drawn from, in the order they were
   *  attached. Exposed because "why does this face look wrong" is otherwise
   *  unanswerable from the outside. */
  ref_character_image_ids: string[];
  credits_spent: number;
  updated_at: string;
};

export type AudioClip = {
  id: string;
  kind: "narration" | "dialogue" | "music" | "sfx";
  state: string;
  asset_id: string | null;
  text: string;
  voice_id: string;
  /** A decimal string, like a shot's duration, for the same reason. */
  duration_sec: string | null;
  credits_spent: number;
  updated_at: string;
};

/** A shot plus everything generated from it. Extends Shot rather than
 *  restating it: the Script and Shots pages show the same rows. */
export type ShotClip = {
  id: string;
  state: string;
  /** Null until a generation succeeds. */
  asset_id: string | null;
  /** Which still this was animated from. */
  source_image_id: string | null;
  duration_sec: string | null;
  credits_spent: number;
  updated_at: string;
  /** The clip's own soundtrack speaks the shot's line (M7). */
  has_speech: boolean;
  /** How the provider voiced it: "driven" by our recording, "native" (its
   *  own voice) or "none". Null for clips made before M7. */
  audio_mode: string | null;
};

export type ShotMedia = Shot & {
  character_ids: string[];
  character_names: string[];
  still: ShotImage | null;
  audio: AudioClip | null;
  clip: ShotClip | null;
  /** Credits to animate this shot now: priced by the second. */
  clip_quote: number;
};

export type ShotsView = {
  shots: ShotMedia[];
  stale_stills: number;
  stale_audio: number;
  /** Whether anyone has been placed in a shot yet. "Nobody is in any shot"
   *  and "nobody has been placed yet" look identical from the rows alone. */
  cast_into_shots: boolean;
};

export const getShots = (projectId: string) => request<ShotsView>(`/projects/${projectId}/shots`);

export const castShots = (projectId: string) =>
  request<Job>(`/projects/${projectId}/shots/cast`, { method: "POST" });

export const generateStill = (projectId: string, shotId: string) =>
  request<Job>(`/projects/${projectId}/shots/${shotId}/still`, { method: "POST" });

export const generateSpeech = (projectId: string, shotId: string) =>
  request<Job>(`/projects/${projectId}/shots/${shotId}/speech`, { method: "POST" });

/** Served rather than hard-coded here, so the list cannot drift from the one
 *  the speech adapter will actually accept — a voice the provider rejects is
 *  a failed job and a refunded credit, for a value this UI offered. */
export const getVoices = (projectId: string) => request<string[]>(`/projects/${projectId}/voices`);

// --- Film: music and the Preview render (M5) -----------------------------

export type Render = {
  id: string;
  kind: "preview" | "final";
  state: string;
  /** Null until a render succeeds. */
  asset_id: string | null;
  /** A decimal string, like every other duration here, for the same
   *  reason: it round-trips unchanged. */
  duration_sec: string | null;
  resolution: string;
  updated_at: string;
};

export type Music = {
  id: string;
  state: string;
  asset_id: string | null;
  /** The derived brief the score was composed from. Shown, because "why
   *  does my film sound like that" is otherwise unanswerable. */
  text: string;
  duration_sec: string | null;
  credits_spent: number;
  updated_at: string;
};

export type FilmView = {
  shot_count: number;
  /** How many shots have a still with bytes. A preview is refused below
   *  parity with shot_count — a film with holes in it tells the user
   *  nothing about the film. */
  stills_ready: number;
  /** The same for clips, which gate the Final render instead. A stale clip
   *  still counts as ready — whether to pay to redo it is the user's call. */
  clips_ready: number;
  clips_stale: number;
  /** Credits to animate every shot without a fresh clip, by the second. */
  animate_quote: number;
  duration_sec: number;
  music: Music | null;
  preview: Render | null;
  final: Render | null;
};

export const getFilm = (projectId: string) => request<FilmView>(`/projects/${projectId}/film`);

export const generateMusic = (projectId: string) =>
  request<Job>(`/projects/${projectId}/film/music`, { method: "POST" });

export const renderPreview = (projectId: string) =>
  request<Job>(`/projects/${projectId}/film/preview`, {
    method: "POST",
    // A render takes far longer than a generation to *start*, because the
    // API assembles the whole scene spec before it answers. The default
    // 15 s is a timeout this one request can genuinely hit on a long film.
    timeoutMs: 60_000,
  });

export const generateClip = (projectId: string, shotId: string) =>
  request<Job>(`/projects/${projectId}/shots/${shotId}/clip`, { method: "POST" });

export const renderFinal = (projectId: string) =>
  request<Job>(`/projects/${projectId}/film/final`, {
    method: "POST",
    // Same reason as renderPreview: the API assembles the whole scene spec
    // before it answers.
    timeoutMs: 60_000,
  });

// --- Structure: add, delete, reorder -------------------------------------
//
// Spec §2 says the user is in control at every stage. Editing the text of
// what the model produced is not control if a shot you do not want can only
// be removed by regenerating the whole script.

/** One step. The API rejects anything else rather than clamping it. */
export type MoveDelta = -1 | 1;

export const addScene = (projectId: string) =>
  request<Scene>(`/projects/${projectId}/scenes`, { method: "POST" });

export const deleteScene = (projectId: string, sceneId: string) =>
  request<void>(`/projects/${projectId}/scenes/${sceneId}`, { method: "DELETE" });

export const moveScene = (projectId: string, sceneId: string, delta: MoveDelta) =>
  request<void>(`/projects/${projectId}/scenes/${sceneId}/move`, {
    method: "POST",
    body: JSON.stringify({ delta }),
  });

export const addShot = (projectId: string, sceneId: string) =>
  request<Shot>(`/projects/${projectId}/scenes/${sceneId}/shots`, { method: "POST" });

export const deleteShot = (projectId: string, shotId: string) =>
  request<void>(`/projects/${projectId}/shots/${shotId}`, { method: "DELETE" });

export const moveShot = (projectId: string, shotId: string, delta: MoveDelta) =>
  request<void>(`/projects/${projectId}/shots/${shotId}/move`, {
    method: "POST",
    body: JSON.stringify({ delta }),
  });

export const addCharacter = (projectId: string) =>
  request<Character>(`/projects/${projectId}/characters`, { method: "POST" });

export const deleteCharacter = (projectId: string, characterId: string) =>
  request<void>(`/projects/${projectId}/characters/${characterId}`, { method: "DELETE" });

import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const replace = vi.fn();
const pathname = vi.hoisted(() => ({ current: "/project/project-1/film" }));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace }),
  usePathname: () => pathname.current,
}));

const api = vi.hoisted(() => ({
  getProject: vi.fn(),
  getScript: vi.fn(),
  getCast: vi.fn(),
  getShots: vi.fn(),
  getFilm: vi.fn(),
  getBalance: vi.fn(),
  getPricing: vi.fn(),
  getVoices: vi.fn(),
  renderPreview: vi.fn(),
  getJob: vi.fn(),
  // The story editor autosaves. Unmocked it makes a real request that
  // never settles under jsdom, and every test in this file hangs in mount().
  saveStory: vi.fn(),
}));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, ...api };
});

const { StudioShell } = await import("@/components/studio/StudioShell");
const { default: FilmPage } = await import("@/app/project/[id]/film/page");

/** Render the Film page inside the shell and wait for its first load.
 *
 *  Pages only exist inside the shell, which owns the loading and the studio
 *  state, so this is the unit under test rather than a page on its own. */
async function mount() {
  await act(async () => {
    render(
      <StudioShell id="project-1">
        <FilmPage />
      </StudioShell>,
    );
  });
}

describe("StudioShell", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    pathname.current = "/project/project-1/film";
    api.getProject.mockResolvedValue({
      id: "project-1",
      title: "The Lighthouse",
      stage: "story",
      status: "draft",
      story: { text: "Elena climbed the stairs.", content_hash: "h1" },
    });
    api.getScript.mockResolvedValue({ scenes: [], stale_shots: 0 });
    api.getCast.mockResolvedValue({ characters: [], stale_characters: 0, stale_sheets: 0 });
    api.getShots.mockResolvedValue({
      shots: [],
      cast_into_shots: false,
      stale_stills: 0,
      stale_audio: 0,
    });
    api.getFilm.mockResolvedValue({
      shot_count: 4,
      stills_ready: 4,
      clips_ready: 0,
      clips_stale: 0,
      animate_quote: 0,
      duration_sec: 16,
      music: null,
      preview: null,
      final: null,
    });
    api.getBalance.mockResolvedValue({ balance: 500 });
    api.getPricing.mockResolvedValue({ version: 1, quotes: {} });
    api.getVoices.mockResolvedValue([]);
    api.saveStory.mockResolvedValue({ text: "", content_hash: "h1" });
  });

  it("gives each stage its own page and URL", async () => {
    await mount();
    const nav = await screen.findByRole("navigation", { name: "Stages" });
    for (const stage of ["Story", "Script", "Cast", "Shots", "Film"]) {
      expect(within(nav).getByRole("link", { name: new RegExp(stage) })).toHaveAttribute(
        "href",
        `/project/project-1/${stage.toLowerCase()}`,
      );
    }
    // Only the page for the current URL is on screen.
    expect(screen.getByRole("heading", { name: "Film", level: 2 })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Script", level: 2 })).not.toBeInTheDocument();
  });

  it("marks the stage the URL is on as current", async () => {
    await mount();
    const nav = await screen.findByRole("navigation", { name: "Stages" });
    expect(within(nav).getByRole("link", { name: /Film/ })).toHaveAttribute(
      "aria-current",
      "step",
    );
    expect(within(nav).getByRole("link", { name: /Cast/ })).not.toHaveAttribute("aria-current");
  });

  it("offers Back and Next to the neighbouring stages", async () => {
    pathname.current = "/project/project-1/cast";
    await mount();
    expect(await screen.findByRole("link", { name: /Next: Shots/ })).toHaveAttribute(
      "href",
      "/project/project-1/shots",
    );
    expect(screen.getByRole("link", { name: /Back to Script/ })).toHaveAttribute(
      "href",
      "/project/project-1/script",
    );
  });

  it("has no Next on the last stage and no Back on the first", async () => {
    await mount();
    await screen.findByRole("navigation", { name: "Stages" });
    expect(screen.queryByRole("link", { name: /Next:/ })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Back to Shots/ })).toBeInTheDocument();
  });

  it("shows the film's length and the balance in the transport bar", async () => {
    await mount();
    // 16 seconds as timecode, because a film's length is read in minutes
    // and seconds rather than as a decimal.
    expect(await screen.findByText("0:16")).toBeInTheDocument();
    expect(screen.getByText("500")).toBeInTheDocument();
  });

  it("sends a signed-out user to login rather than showing an error", async () => {
    const { ApiError } = await import("@/lib/api");
    api.getProject.mockRejectedValue(new ApiError(401, "Not authenticated"));
    await mount();
    await waitFor(() => expect(replace).toHaveBeenCalledWith("/login"));
  });

  it("sends a user to the dashboard when the Project is not theirs", async () => {
    const { ApiError } = await import("@/lib/api");
    api.getProject.mockRejectedValue(new ApiError(404, "Not found"));
    await mount();
    await waitFor(() => expect(replace).toHaveBeenCalledWith("/projects"));
  });

  it("does not poll when a render comes back already done", async () => {
    // A cache hit: spec 4.1's free second press. Polling a job that has
    // already succeeded would be a request for nothing.
    api.renderPreview.mockResolvedValue({
      id: "job-1",
      kind: "render_preview",
      state: "succeeded",
    });
    await mount();

    fireEvent.click(await screen.findByRole("button", { name: /Render the preview/ }));
    await waitFor(() => expect(api.getFilm).toHaveBeenCalledTimes(2));
    expect(api.getJob).not.toHaveBeenCalled();
  });

  it("shows the reason an action was refused", async () => {
    const { ApiError } = await import("@/lib/api");
    api.renderPreview.mockRejectedValue(
      new ApiError(422, "3 of 11 shots have no finished still"),
    );
    await mount();

    fireEvent.click(await screen.findByRole("button", { name: /Render the preview/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent("3 of 11 shots");
  });
});

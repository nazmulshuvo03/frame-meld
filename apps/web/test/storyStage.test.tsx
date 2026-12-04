import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { StoryStage, type StoryWriter } from "@/components/studio/StoryStage";
import type { ProjectDetail } from "@/lib/api";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  saveStory: vi.fn(async (_id: string, text: string) => ({
    text,
    premise: "",
    content_hash: "h2",
    updated_at: "",
  })),
}));

function project(text: string): ProjectDetail {
  return {
    id: "project-1",
    title: "T",
    stage: "story",
    status: "draft",
    aspect_ratio: "16:9",
    created_at: "",
    updated_at: "",
    story: { text, premise: "", content_hash: "h1", updated_at: "" },
  } as ProjectDetail;
}

function writer(overrides: Partial<StoryWriter> = {}): StoryWriter {
  return { credits: 5, balance: 100, busy: false, writing: false, write: vi.fn(), ...overrides };
}

const PREMISE = "Ada finds a stranger on her rocks.";

function typePremise() {
  fireEvent.change(screen.getByPlaceholderText(/lighthouse keeper/), {
    target: { value: PREMISE },
  });
}

describe("StoryStage", () => {
  beforeEach(() => {
    vi.spyOn(window, "confirm").mockReturnValue(true);
  });
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("writes an empty story without asking", () => {
    const w = writer();
    render(<StoryStage projectId="project-1" project={project("")} writer={w} />);
    typePremise();
    fireEvent.click(screen.getByRole("button", { name: /Write the full story · 5 credits/ }));
    expect(window.confirm).not.toHaveBeenCalled();
    expect(w.write).toHaveBeenCalledWith(PREMISE, false);
  });

  it("asks before replacing text", () => {
    const w = writer();
    vi.mocked(window.confirm).mockReturnValueOnce(false).mockReturnValueOnce(true);
    render(<StoryStage projectId="project-1" project={project("My own story.")} writer={w} />);
    typePremise();
    const button = screen.getByRole("button", { name: /Write the full story/ });

    fireEvent.click(button);
    expect(window.confirm).toHaveBeenCalledTimes(1);
    expect(w.write).not.toHaveBeenCalled();

    fireEvent.click(button);
    expect(w.write).toHaveBeenCalledWith(PREMISE, true);
  });

  it("will not write from a blank premise", () => {
    render(<StoryStage projectId="project-1" project={project("")} writer={writer()} />);
    expect(screen.getByRole("button", { name: /Write the full story/ })).toBeDisabled();
  });

  it("locks the editor while the story is being written", () => {
    render(
      <StoryStage
        projectId="project-1"
        project={project("")}
        writer={writer({ busy: true, writing: true })}
      />,
    );
    expect(screen.getByRole("textbox", { name: "Story" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Writing…" })).toBeDisabled();
  });

  it("shows the written story once the job lands", () => {
    const w = writer();
    const { rerender } = render(
      <StoryStage projectId="project-1" project={project("")} writer={w} />,
    );
    typePremise();
    fireEvent.click(screen.getByRole("button", { name: /Write the full story/ }));

    const written = project("The full story.");
    written.story!.content_hash = "h-written";
    rerender(<StoryStage projectId="project-1" project={written} writer={w} />);
    expect(screen.getByRole("textbox", { name: "Story" })).toHaveValue("The full story.");
  });
});

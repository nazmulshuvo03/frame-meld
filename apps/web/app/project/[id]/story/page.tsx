"use client";

import { StoryStage } from "@/components/studio/StoryStage";
import { useReadyStudio } from "@/components/studio/StudioShell";

export default function StoryPage() {
  const { studio, project } = useReadyStudio();
  return (
    <StoryStage
      projectId={studio.id}
      project={project}
      // The shell outlives this page, so what the editor saved has to land in
      // its copy of the Project too -- or coming back to Story from another
      // stage would show the text as it was before this visit.
      onSaved={(story) => studio.setProject((current) => (current ? { ...current, story } : current))}
      writer={{
        credits: studio.quotes.expand_story,
        balance: studio.balance,
        busy: studio.busy,
        writing: studio.busy && studio.job?.kind === "expand_story",
        write: studio.writeStory,
      }}
    />
  );
}

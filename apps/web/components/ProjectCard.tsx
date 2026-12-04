"use client";

import { useState } from "react";
import Link from "next/link";
import type { ProjectSummary } from "@/lib/api";

/** The five stages in the order a Project passes through them.
 *
 *  The same five the transport bar lists, and in the same order, because
 *  they are the same five states of the same artifact — a card that ordered
 *  them differently would teach the wrong shape of the product before the
 *  user ever opens one.
 */
const STAGES = [
  { id: "story", label: "Story" },
  { id: "script", label: "Script" },
  { id: "cast", label: "Cast" },
  { id: "shots", label: "Shots" },
  { id: "film", label: "Film" },
] as const;

export function ProjectCard({
  project,
  onRename,
  onDelete,
}: {
  project: ProjectSummary;
  onRename: (id: string, title: string) => void;
  onDelete: (id: string) => void;
}) {
  const [editing, setEditing] = useState(false);
  const [draftTitle, setDraftTitle] = useState(project.title);

  function commitRename() {
    const trimmed = draftTitle.trim();
    if (trimmed && trimmed !== project.title) {
      onRename(project.id, trimmed);
    } else {
      setDraftTitle(project.title);
    }
    setEditing(false);
  }

  // How far this Project has got. `stage` is a single word on the wire, so this
  // is the only thing a card can honestly say: reached, not "finished" and
  // not a count of what is inside.
  const reached = STAGES.findIndex((stage) => stage.id === project.stage);
  const current = STAGES[reached] ?? null;

  return (
    <li className="blueprint flex flex-col transition-colors hover:border-accent">
      <div className="flex-1 p-4">
        {editing ? (
          <input
            autoFocus
            aria-label="Project title"
            value={draftTitle}
            onChange={(e) => setDraftTitle(e.target.value)}
            onBlur={commitRename}
            onKeyDown={(e) => {
              if (e.key === "Enter") commitRename();
              if (e.key === "Escape") {
                setDraftTitle(project.title);
                setEditing(false);
              }
            }}
            className="input font-heading text-xl font-semibold"
          />
        ) : (
          // The whole card face is the target, not just the words: a list of
          // films is clicked at, and a 16px-tall hit area in a 200px-wide
          // card is a mouse-accuracy test.
          <Link
            href={`/project/${project.id}`}
            className={
              "block truncate font-heading text-xl font-semibold after:absolute after:inset-0 after:content-['']" +
              " focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-edge-focus"
            }
          >
            {project.title}
          </Link>
        )}

        {/* The five stages as the transport bar draws them, so the card and
            the studio agree about what a filled dot means. Filled up to the
            stage this Project has reached, hollow after it. */}
        <div className="mt-3 flex items-center gap-1" aria-hidden>
          {STAGES.map((stage, index) => (
            <span
              key={stage.id}
              className={`h-[3px] flex-1 ${index <= reached ? "bg-signal" : "bg-subtle"}`}
            />
          ))}
        </div>

        <p className="mt-2.5 flex items-center gap-2 text-xs text-muted">
          <span>{current ? current.label : project.stage}</span>
          <span className="text-faint" aria-hidden>
            ·
          </span>
          <span className="tabular-nums text-faint">{project.aspect_ratio}</span>
          <span className="ml-auto tabular-nums text-faint">
            {new Date(project.updated_at).toLocaleDateString()}
          </span>
        </p>
      </div>

      {/* Rename and Delete sit below the card's own edge rather than beside
          the title: they act on the Project, they are not part of reading it.
          Kept in the document at all times — revealing them on hover alone
          would put them out of reach of a keyboard and of every touch
          screen. Delete stays quiet until it is pointed at; permanent red
          gives a destructive action the loudest colour on a page where
          nothing is wrong. */}
      <div className="relative z-10 flex gap-4 border-t border-subtle px-4 py-2.5 text-xs">
        <button
          onClick={() => {
            // Reset the draft before opening. Without this, a rename that
            // failed to persist reappears here as though it had saved.
            setDraftTitle(project.title);
            setEditing(true);
          }}
          className="text-muted hover:text-foreground"
        >
          Rename
        </button>
        <button
          onClick={() => onDelete(project.id)}
          className="text-muted hover:text-danger focus-visible:text-danger"
        >
          Delete
        </button>
      </div>
    </li>
  );
}

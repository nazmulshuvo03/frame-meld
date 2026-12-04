"use client";

import { use } from "react";
import { StudioShell } from "@/components/studio/StudioShell";

export default function ProjectLayout({ params, children }: LayoutProps<"/project/[id]">) {
  const { id } = use(params);
  return <StudioShell id={id}>{children}</StudioShell>;
}

import { redirect } from "next/navigation";

/** A Project opens on its first page. Each stage has its own URL, so a refresh
 *  stays where you were; this is only where a bare `/project/:id` is sent. */
export default async function ProjectIndex({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  redirect(`/project/${id}/story`);
}

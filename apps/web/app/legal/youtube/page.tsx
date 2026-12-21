import { notFound } from "next/navigation";
import YouTubePolicy from "./policy";

export const dynamic = "force-dynamic";

export default function YouTubePrivacy() {
  // Preserve the previous policy for the separate synthetic provider preview only.
  if (process.env.SB_YOUTUBE_TRENDS_PREVIEW !== "1") notFound();
  return <YouTubePolicy />;
}

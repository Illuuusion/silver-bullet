// Only Instagram's presentation SDK; no oEmbed metadata or media extraction.
type EmbedWindow = Window & { instgrm?: { Embeds?: { process: () => void } } };
let sdk: Promise<void> | undefined;

export function processInstagramEmbeds(): Promise<void> {
  sdk ??= new Promise<void>((resolve, reject) => {
    if ((window as EmbedWindow).instgrm?.Embeds) { resolve(); return; }
    const script = document.createElement("script");
    script.src = "https://www.instagram.com/embed.js";
    script.async = true;
    script.referrerPolicy = "no-referrer";
    script.onload = () => resolve();
    script.onerror = () => reject(new Error("instagram_embed_unavailable"));
    document.head.appendChild(script);
  });
  return sdk.then(() => {
    const embeds = (window as EmbedWindow).instgrm?.Embeds;
    if (!embeds) throw new Error("instagram_embed_unavailable");
    embeds.process();
  });
}

export function instagramPostPermalink(value: string | null): string | null {
  // A defensive UI boundary in addition to the adapter's permalink normalization.
  if (!value || !/^https:\/\/(?:www\.)?instagram\.com\/(?:p|reel)\/[A-Za-z0-9_-]{1,180}\/?$/.test(value)) return null;
  return value;
}

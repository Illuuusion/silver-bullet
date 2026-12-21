import { afterEach, expect, it, vi } from "vitest";

afterEach(() => {
  document.querySelectorAll("script[src='https://www.instagram.com/embed.js']").forEach(node => node.remove());
  Reflect.deleteProperty(window, "instgrm");
  vi.resetModules();
});

it("shares one official SDK request across repeated previews and processes later posts", async () => {
  const { processInstagramEmbeds } = await import("../lib/instagram-embed");
  const first = processInstagramEmbeds(), second = processInstagramEmbeds();
  const scripts = document.querySelectorAll<HTMLScriptElement>("script[src='https://www.instagram.com/embed.js']");
  expect(scripts).toHaveLength(1);
  expect(scripts[0].referrerPolicy).toBe("no-referrer");
  const process = vi.fn();
  Object.assign(window, { instgrm: { Embeds: { process } } });
  scripts[0].dispatchEvent(new Event("load"));
  await Promise.all([first, second]);
  await processInstagramEmbeds();
  expect(process).toHaveBeenCalledTimes(3);
  expect(document.querySelectorAll("script[src*='instagram']")).toHaveLength(1);
});

it("does not retry a failed SDK automatically or load an alternative service", async () => {
  const { processInstagramEmbeds } = await import("../lib/instagram-embed");
  const pending = processInstagramEmbeds();
  const rejected = expect(pending).rejects.toThrow("instagram_embed_unavailable");
  document.querySelector("script[src*='instagram']")!.dispatchEvent(new Event("error"));
  await rejected;
  await expect(processInstagramEmbeds()).rejects.toThrow("instagram_embed_unavailable");
  expect(document.querySelectorAll("script[src*='instagram']")).toHaveLength(1);
});

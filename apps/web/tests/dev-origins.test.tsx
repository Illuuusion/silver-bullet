import { afterEach, describe, expect, it, vi } from "vitest";
import { isCsrfOriginAllowed } from "next/dist/server/app-render/csrf-protection";

const host = "xbox-priest-afterwards-refurbished.trycloudflare.com";
async function config(value?: string, mode = "development") {
  vi.resetModules();
  vi.stubEnv("NODE_ENV", mode);
  vi.stubEnv("NEXT_DEV_ALLOWED_ORIGIN", value);
  return (await import("../next.config")).default;
}
afterEach(() => { vi.unstubAllEnvs(); vi.resetModules(); });

describe("development tunnel origins", () => {
  it("adds no public origin by default", async () => {
    const origins = (await config()).allowedDevOrigins;
    expect(origins).toEqual([]);
    expect(isCsrfOriginAllowed(host, origins)).toBe(false);
  });

  it.each([host, `https://${host}`, `https://${host}/`, `https://${host.toUpperCase()}`])(
    "normalizes one explicit hostname/origin: %s", async value => {
      const origins = (await config(value)).allowedDevOrigins;
      expect(origins).toEqual([host]);
      expect(isCsrfOriginAllowed(host, origins)).toBe(true);
      expect(isCsrfOriginAllowed("different.trycloudflare.com", origins)).toBe(false);
      expect(isCsrfOriginAllowed(`sub.${host}`, origins)).toBe(false);
    },
  );

  it.each([
    "*", "*.trycloudflare.com", "https://*.trycloudflare.com", "https://",
    "https://host/path", "https://user:password@host", "https://host?query=1",
    "https://host#fragment", "https://host:3000", "https://host,https://other",
    " https://host", "https://host\n", "ftp://host", "host..com", "-host.com",
    "host-.com", "host.com.", `${"a".repeat(64)}.com`, "a.".repeat(128) + "com",
  ])("fails closed for invalid input: %s", async value => {
    await expect(config(value)).rejects.toThrow("NEXT_DEV_ALLOWED_ORIGIN must be one exact");
  });

  it.each([`https://${host}`, "*.trycloudflare.com"])(
    "production omits the override regardless of value: %s", async value => {
      expect(await config(value, "production")).not.toHaveProperty("allowedDevOrigins");
    },
  );
});

import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { NextRequest } from "next/server";
import Home from "../app/page";
import { POST } from "../app/api/preview/route";

afterEach(() => { cleanup(); vi.unstubAllEnvs(); vi.unstubAllGlobals(); localStorage.clear(); sessionStorage.clear(); });

it.each([
  { mode: null },
  { mode: "real-user-pilot-v1", canary_auth: true, read_only: true },
  { mode: "temporary-synthetic-pilot-v1" },
])("offers only Instagram publicly under backend mode $mode", async mode => {
  vi.stubEnv("NEXT_PUBLIC_EMAIL_AUTH_RECOVERY_ENABLED", "true");
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.endsWith("pilot-availability")) return Response.json(mode);
    if (url.endsWith("session")) return Response.json({}, { status: 401 });
    return Response.json({ enabled: true });
  }));
  render(<Home />);
  await screen.findByRole("button", { name: /Instagram/ });
  expect(screen.queryByRole("textbox")).toBeNull();
  expect(document.querySelector('input[type="password"],input[type="email"]')).toBeNull();
  expect(screen.queryByRole("link", { name: /operator|пилот|код|email/i })).toBeNull();
});

it("keeps synthetic issuance inaccessible in an ordinary production deployment", async () => {
  vi.stubEnv("NODE_ENV", "production");
  vi.stubEnv("SB_ISOLATED_LEGAL_PREVIEW", "");
  const fetch = vi.fn(); vi.stubGlobal("fetch", fetch);
  const response = await POST(new NextRequest("http://127.0.0.1:13139/api/preview", {
    method: "POST", headers: { Host: "127.0.0.1:13139", Origin: "http://127.0.0.1:13139" },
  }));
  expect(response.status).toBe(404);
  expect(fetch).not.toHaveBeenCalled();
});

it.each(["https://foreign.invalid", "null", ""])("rejects preview issuance from Origin %s", async origin => {
  vi.stubEnv("SB_ISOLATED_LEGAL_PREVIEW", "1");
  vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:18139");
  const fetch = vi.fn(); vi.stubGlobal("fetch", fetch);
  const result = await POST(new NextRequest("http://127.0.0.1:13139/api/preview", {
    method: "POST", headers: { Host: "127.0.0.1:13139", Origin: origin },
  }));
  expect(result.status).toBe(404); expect(fetch).not.toHaveBeenCalled();
});

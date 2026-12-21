import { webcrypto } from "node:crypto";
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { NextRequest } from "next/server";
import { InstagramContractProbeControl } from "../app/instagram-contract-probe";
import { InstagramConfirmation } from "../app/connect/instagram/callback/confirmation";
import { loginStateFingerprint } from "../lib/instagram-auth";
import { GET, POST } from "../app/api/auth/[...path]/route";

const response = (body: unknown) => new Response(JSON.stringify(body));
afterEach(() => {
  cleanup(); vi.unstubAllEnvs(); vi.unstubAllGlobals(); sessionStorage.clear();
  window.history.replaceState(null, "", "/");
});

it("shows only a development contract probe control when explicitly available", async () => {
  vi.stubEnv("NODE_ENV", "development");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ enabled: true })));
  render(<InstagramContractProbeControl />);
  expect(await screen.findByRole("button", { name: "Run Instagram contract probe" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Continue with Instagram" })).toBeNull();
});

it.each(["production", "test"])("production control and proxy have no usable probe in %s", async mode => {
  vi.stubEnv("NODE_ENV", mode);
  const fetch = vi.fn().mockResolvedValue(response({ enabled: true }));
  vi.stubGlobal("fetch", fetch); render(<InstagramContractProbeControl />);
  expect(screen.queryByRole("button")).toBeNull();
  for (const endpoint of ["availability", "start", "complete"]) {
    const params = { params: Promise.resolve({ path: ["instagram-contract-probe", endpoint] }) };
    expect((await GET(new NextRequest(`https://app.test/api/auth/instagram-contract-probe/${endpoint}`), params)).status).toBe(404);
    expect((await POST(new NextRequest(`https://app.test/api/auth/instagram-contract-probe/${endpoint}`, { method: "POST" }), params)).status).toBe(404);
  }
  expect(fetch).not.toHaveBeenCalled();
});

it("callback uses a separate marker and requires explicit contract completion", async () => {
  vi.stubEnv("NODE_ENV", "development"); vi.stubGlobal("crypto", webcrypto);
  sessionStorage.setItem("instagram-contract-probe", await loginStateFingerprint("x".repeat(43)));
  window.history.replaceState(null, "", "/connect/instagram/callback?state=" + "x".repeat(43) + "&code=test-proof");
  const fetch = vi.fn().mockResolvedValue(response({ status: "CONTRACT_PROBE_RECORDED" }));
  vi.stubGlobal("fetch", fetch); render(<InstagramConfirmation />);
  expect(window.location.search).toBe("");
  const button = await screen.findByRole("button", { name: "Complete development Instagram contract probe" });
  await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
  expect(fetch).not.toHaveBeenCalled();
  await userEvent.click(button);
  expect(fetch.mock.calls[0][0]).toBe("/api/auth/instagram-contract-probe/complete");
  expect(await screen.findByRole("status")).toHaveProperty("textContent", expect.stringContaining("contract verification remains unchanged"));
  expect(sessionStorage.getItem("instagram-contract-probe")).toBeNull();
});

it("development proxy preserves explicit completion body and exact Origin", async () => {
  vi.stubEnv("NODE_ENV", "development");
  const fetch = vi.fn().mockResolvedValue(response({})); vi.stubGlobal("fetch", fetch);
  const body = JSON.stringify({ state: "x".repeat(43), code: "test-proof" });
  const result = await POST(new NextRequest("https://app.test/api/auth/instagram-contract-probe/complete", {
    method: "POST", headers: { Origin: "https://app.test", Cookie: "binding=test" }, body,
  }), { params: Promise.resolve({ path: ["instagram-contract-probe", "complete"] }) });
  expect(result.status).toBe(200);
  expect(fetch.mock.calls[0][1]).toMatchObject({ body, headers: { Origin: "https://app.test", Cookie: "binding=test" }, redirect: "error" });
});

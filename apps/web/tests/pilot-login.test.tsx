import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { PilotLogin } from "../app/pilot-login";
import { pilotRoute } from "../lib/pilot-policy";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });
it.each(["en", "ru"] as const)("redeems manual invitation and displays login code once in %s", async language => {
  const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ login_code: "c".repeat(43) })));
  vi.stubGlobal("fetch", fetch);
  const onAuthenticated = vi.fn(), user = userEvent.setup();
  render(<PilotLogin language={language} onAuthenticated={onAuthenticated} />);
  await user.click(screen.getByRole("button", { name: language === "ru" ? "У меня есть приглашение" : "I have an invitation" }));
  await user.type(screen.getByLabelText(language === "ru" ? "Имя тестера" : "Tester name"), "synthetic");
  await user.type(screen.getByLabelText(language === "ru" ? "Приглашение" : "Invitation code"), "i".repeat(43));
  await user.click(screen.getByRole("button", { name: language === "ru" ? "Принять приглашение" : "Redeem invitation" }));
  expect(await screen.findByTestId("pilot-login-code")).toHaveProperty("textContent", "c".repeat(43));
  expect(fetch.mock.calls[0][0]).toBe("/api/auth/pilot/redeem");
  expect(onAuthenticated).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: language === "ru" ? "Код сохранён — продолжить" : "Code saved — continue" }));
  expect(onAuthenticated).toHaveBeenCalledOnce();
  expect(screen.queryByTestId("pilot-login-code")).toBeNull();
});
it("default denies excluded routes and methods", () => {
  for (const method of ["GET", "POST", "PUT", "DELETE", "OPTIONS"]) for (const path of ["/api/auth/dev-login", "/api/auth/email/start", "/api/auth/instagram/start", "/api/auth/pilot-policy", "/api/decisions/accounts", "/api/instagram/status", "/dev/operator", "/docs", "/_next/image"]) expect(pilotRoute(method, path)).toBe(false);
  expect(pilotRoute("POST", "/api/auth/pilot/login")).toBe(true);
  expect(pilotRoute("GET", "/")).toBe(true);
});

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { DecisionCard } from "../app/decision-card";
import Home from "../app/dev/operator/operator-home";
import { CreatorDecision } from "../lib/decisions";
import { dictionary, format, Language, languageStorageKey, preferredLanguage } from "../lib/i18n";
import { evidenceCopy, horizonLabel, metricLabel } from "../lib/presentation";
const id = "09856c70-1234-4567-8901-123456789012";
const fixture: CreatorDecision = {
  schema_version: 1, presentation_policy: "creator-decision-view-v1", decision_id: id, social_account_id: id, available_at: "2026-09-30T10:00:00Z",
  canonical_status: "weak_evidence_experiment", status_label: "INTERNAL", headline: "INTERNAL", evidence_summary: "INTERNAL", action: "INTERNAL", abstention_reason: null,
  evidence: [{ kind: "performance_evidence", description: "INTERNAL", artifact_id: id, metric: "views", horizon: "24h", direction: "above", validation: "validated" }],
  uncertainties: ["INTERNAL"], uncertainty_kinds: ["limited_evidence"], limitations: ["INTERNAL"], limitation_kinds: ["sparse_cohort"],
  experiment: { variable: "hook_presence", variable_label: "INTERNAL", control_condition: "absent", control_label: "INTERNAL", treatment_condition: "present", treatment_label: "INTERNAL", success_metric: "views", horizon: "24h", success_measure_label: "INTERNAL", trial_count: 2, review_rule: "after_all_trials_reach_horizon", review_rule_label: "INTERNAL" },
  disposition: null, can_accept: true, can_reject: true, execution_id: null, execution_protocol: null, trials: [], linked_trials: 0, outcome: null,
};
function accepted(linked = 0, status = "pending_publication"): CreatorDecision {
  return { ...fixture, disposition: "accepted", can_accept: false, can_reject: false, execution_id: id, execution_protocol: { status: "on_protocol", message: "INTERNAL", deviation_available_at: null },
    linked_trials: linked, trials: [1, 2].map(n => ({ trial_number: n, condition: n === 1 ? "control" : "treatment", presence: n === 1 ? "absent" : "present", content_item_id: n <= linked ? id : null, published_at: n <= linked ? "2026-09-30T11:00:00Z" : null, platform: n <= linked ? "instagram" : null, caption: n <= linked ? `My post ${n}` : null })),
    outcome: { lifecycle_status: status, message: "INTERNAL", descriptive_only: true, metric: "views", horizon: "24h", measured_trials: 0, control_median: null, treatment_median: null, difference: null, ratio: null, direction: "unavailable", direction_label: null, evaluation_id: null, evaluation_at: null, available_at: null, snapshot_ids: [], pinned_publication_times: [], measurement_policy: null },
  };
}
function card(decision = fixture, language: Language = "en", onAction = vi.fn(), onLinked = vi.fn()) {
  return render(<DecisionCard decision={decision} language={language} pending={false} scope={{ token: "memory-token", accountId: id }} onAction={onAction} onRefresh={vi.fn()} onLinked={onLinked} onPending={vi.fn()} />);
}
function primary(container: HTMLElement) { const copy = container.cloneNode(true) as HTMLElement; copy.querySelectorAll("details").forEach(node => node.remove()); return copy.textContent!; }
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });
beforeEach(() => { window.localStorage.clear(); });
describe.each(["en", "ru"] as const)("creator presentation %s", language => {
  const t = dictionary(language);
  it("renders limited evidence, variants and hierarchy without raw identifiers", () => {
    const { container } = card(fixture, language);
    expect(screen.getByText(t.weak)).toBeTruthy(); expect(screen.getByText(t.noCause)).toBeTruthy();
    expect(screen.getByText(t.variantA)).toBeTruthy(); expect(screen.getByText(t.variantB)).toBeTruthy();
    expect(screen.getByText(t.withoutHook)).toBeTruthy(); expect(screen.getByText(t.withHook)).toBeTruthy();
    expect(screen.getByText(t.ready)).toBeTruthy();
    expect(Array.from(container.querySelectorAll("h3")).map(node => node.textContent)).toEqual([t.why, t.experiment, t.confidence, t.next]);
    expect(primary(container)).not.toMatch(/INTERNAL|CONTROL|TREATMENT|09856c70/);
    expect(container.querySelector("details")?.open).toBe(false);
    expect(container.querySelector("details")?.textContent).toContain(id);
    expect(primary(container)).not.toMatch(/130|100|five|пяти/);
  });
  it.each([0, 1, 2])("renders %i linked posts and exact lifecycle", linked => {
    const status = linked === 2 ? "pending_maturity" : "pending_publication";
    const { container } = card(accepted(linked, status), language);
    expect(screen.getByText(t.linked.replace("{linked}", String(linked)).replace("{total}", "2"))).toBeTruthy();
    expect(screen.getAllByText(linked === 2 ? t.pendingMaturity : t.pendingPublication)).toHaveLength(2);
    if (linked) { expect(screen.getByText("My post 1")).toBeTruthy(); expect(screen.getAllByText("Instagram").length).toBe(linked); }
    expect(primary(container)).not.toContain(id);
  });
  it("selects a readable card and explicitly confirms a permanent canonical link", async () => {
    const user = userEvent.setup(); const onLinked = vi.fn();
    const fetch = vi.fn().mockResolvedValueOnce({ ok: true, json: async () => ({ items: [{ content_item_id: id, published_at: "2026-09-30T11:00:00Z", platform: "instagram", caption: "My published post" }], next_offset: null }) }).mockResolvedValueOnce({ ok: true, json: async () => accepted(1) });
    vi.stubGlobal("fetch", fetch);
    const { container } = card(accepted(), language, vi.fn(), onLinked);
    await user.click(screen.getAllByRole("button", { name: t.choose })[0]);
    expect(screen.queryByRole("button", { name: t.link })).toBeNull();
    await user.click(screen.getByRole("radio"));
    expect(screen.getByText(t.permanent)).toBeTruthy(); expect(screen.getByText("My published post")).toBeTruthy();
    expect(primary(container)).not.toContain(id); expect(fetch).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("button", { name: t.link }));
    expect(fetch.mock.calls[1][0]).toBe(`/api/decisions/${id}/trials/1/link-content`);
    expect(fetch.mock.calls[1][1]).toMatchObject({ method: "POST", body: JSON.stringify({ content_item_id: id }), credentials: "omit", cache: "no-store", headers: { Authorization: "Bearer memory-token" } });
    expect(onLinked).toHaveBeenCalledWith(accepted(1));
  });
  it("requires stop confirmation and allows keyboard cancellation", async () => {
    const user = userEvent.setup(); const action = vi.fn(); card(accepted(), language, action);
    await user.click(screen.getByRole("button", { name: t.stop })); expect(action).not.toHaveBeenCalled();
    const group = screen.getByRole("group", { name: t.stop }); expect(within(group).getByText(t.stopWarning)).toBeTruthy();
    expect(document.activeElement).toBe(within(group).getByRole("button", { name: t.cancel }));
    await user.keyboard("{Enter}"); expect(screen.queryByRole("group", { name: t.stop })).toBeNull();
    await user.click(screen.getByRole("button", { name: t.stop })); await user.click(within(screen.getByRole("group", { name: t.stop })).getByRole("button", { name: t.stop }));
    expect(action).toHaveBeenCalledWith("abandon");
  });
  it("keeps a recorded outcome visible after abandonment", () => {
    const decision = accepted(2, "evaluated"); decision.execution_protocol!.status = "abandoned";
    Object.assign(decision.outcome!, { control_median: "0", treatment_median: "2.30", difference: "2.30", ratio: null, direction: "treatment_higher" });
    const { container } = card(decision, language);
    expect(screen.getAllByText(t.abandoned).length).toBe(2); expect(screen.getByText(t.evaluated)).toBeTruthy();
    expect(screen.getByText(t.higherB)).toBeTruthy(); expect(screen.getByText(t.descriptive)).toBeTruthy();
    expect(primary(container)).toContain("2.30"); expect(screen.queryByText(t.ratio)).toBeNull(); expect(screen.queryByRole("button", { name: t.choose })).toBeNull();
  });
});
it("switches RU/EN, remembers only language, and updates document language", async () => {
  const user = userEvent.setup(); render(<Home />);
  const selector = screen.getByRole("combobox", { name: /Language|Язык/ });
  await user.selectOptions(selector, "ru"); expect(screen.getByRole("button", { name: "Продолжить в Silver Bullet" })).toBeTruthy(); expect(document.documentElement.lang).toBe("ru");
  expect(window.localStorage.getItem(languageStorageKey)).toBe("ru");
  fireEvent.change(screen.getByLabelText("Токен доступа"), { target: { value: "sensitive-token" } });
  expect(window.localStorage.length).toBe(1);
  await user.selectOptions(selector, "en"); expect(screen.getByRole("button", { name: "Continue to Silver Bullet" })).toBeTruthy(); expect(document.documentElement.lang).toBe("en");
});
it("honors browser locale, saved preference, and disabled storage", () => {
  expect(preferredLanguage(null, "ru-RU")).toBe("ru"); expect(preferredLanguage(null, "fr-FR")).toBe("en");
  expect(preferredLanguage({ getItem: () => "en" }, "ru")).toBe("en");
  expect(preferredLanguage({ getItem: () => { throw new Error(); } }, "ru")).toBe("ru");
  expect(preferredLanguage({ getItem: () => "invalid" }, "en")).toBe("en");
});
it("renders content evidence conservatively", () => {
  expect(evidenceCopy("en", { ...fixture.evidence[0], kind: "semantic_annotation", metric: null, horizon: null, direction: null })).toBe(dictionary("en").contentEvidence);
});
describe.each(["en", "ru"] as const)("other canonical states %s", language => {
  const t = dictionary(language);
  it.each([
    ["pending_execution", "pendingExecution"], ["evaluation_pending", "evaluationPending"],
    ["missing_observation", "missingObservation"], ["partially_evaluated", "partial"], ["not_evaluable", "notEvaluable"],
  ] as const)("keeps %s distinct", (state, key) => {
    card(accepted(2, state), language); expect(screen.getAllByText(t[key]).length).toBeGreaterThan(0);
  });
  it("retains all uncertainty and limitation kinds", () => {
    const kinds = ["missing_evidence", "semantic_unmeasured", "contradiction", "sparse_cohort", "omitted_context", "recency", "producer_compatibility", "limited_evidence"];
    const { container } = card({ ...fixture, uncertainty_kinds: kinds, limitation_kinds: kinds }, language);
    const confidence = Array.from(container.querySelectorAll("section")).find(node => node.querySelector("h3")?.textContent === t.confidence)!;
    expect(confidence.querySelectorAll("li").length).toBe(16);
    expect(primary(container)).not.toContain(t.unknownLimit);
  });
  it("uses the canonical variant conditions rather than assuming an allocation", () => {
    card({ ...fixture, experiment: { ...fixture.experiment!, control_condition: "present", treatment_condition: "absent" } }, language);
    expect(screen.getByText(t.variantA).parentElement?.textContent).toContain(t.withHook);
    expect(screen.getByText(t.variantB).parentElement?.textContent).toContain(t.withoutHook);
  });
  it("does not offer an experiment for generic ideas or abstentions", () => {
    const { rerender } = card({ ...fixture, canonical_status: "generic_ideation", headline: "Answer a common question", experiment: null, can_accept: false, can_reject: false }, language);
    expect(screen.getAllByText(t.genericWhy).length).toBeGreaterThan(0);
    expect(screen.queryByRole("button", { name: t.accept })).toBeNull();
    rerender(<DecisionCard decision={{ ...fixture, canonical_status: "abstain", abstention_reason: "insufficient_evidence", experiment: null, can_accept: false, can_reject: false }} language={language} pending={false} scope={{ token: "", accountId: id }} onAction={vi.fn()} onRefresh={vi.fn()} onLinked={vi.fn()} onPending={vi.fn()} />);
    expect(screen.getAllByText(t.abstain).length).toBeGreaterThan(0);
    expect(screen.queryByRole("button", { name: t.accept })).toBeNull();
  });
});

// Stage 14 association observations carry positive/negative/neutral/unavailable;
// citation-only experiment references have null metric, horizon and direction.
describe.each(["en", "ru"] as const)("association evidence %s", language => {
  const t = dictionary(language);
  function association(direction: string | null, metric: string | null = "views", horizon: string | null = "24h") {
    const evidence = { ...fixture.evidence[0], kind: "association_evidence", direction, metric, horizon };
    const { container } = card({ ...fixture, evidence: [evidence] }, language);
    const section = Array.from(container.querySelectorAll("section")).find(node => node.querySelector("h3")?.textContent === t.why)!;
    return { text: section.querySelector("li")!.textContent!, evidence };
  }
  function assertAttributes(text: string) {
    expect(text).toContain(format(t.associationMetric, { metric: metricLabel(language, "views") }));
    expect(text).toContain(format(t.associationHorizon, { horizon: horizonLabel(language, "24h") }));
    expect(text).toContain(t.associationNonCausal);
  }
  function assertNoAffirmativeObservation(text: string) {
    expect(text).not.toContain("A historical relationship between content and performance was observed");
    expect(text).not.toContain("В прошлых данных наблюдалась связь между содержанием и результатами");
    for (const affirmative of [t.associationPositive, t.associationNegative, t.associationNeutral]) expect(text).not.toContain(affirmative);
  }
  it("renders unavailable without any affirmative observation, retaining measure and horizon", () => {
    const { text } = association("unavailable");
    expect(text).toContain(t.associationUnavailable); assertAttributes(text); assertNoAffirmativeObservation(text);
  });
  it.each([
    ["positive", "associationPositive"], ["negative", "associationNegative"], ["neutral", "associationNeutral"],
  ] as const)("renders the canonical %s meaning with measure and horizon", (direction, key) => {
    const { text } = association(direction);
    expect(text).toContain(t[key]); assertAttributes(text);
    for (const other of ["associationPositive", "associationNegative", "associationNeutral"] as const) if (other !== key) expect(text).not.toContain(t[other]);
  });
  it("keeps citation-only evidence conservative without fabricated attributes or direction", () => {
    const { text } = association(null, null, null);
    expect(text).toContain(t.associationCitation); assertNoAffirmativeObservation(text);
    expect(text).not.toContain(metricLabel(language, "views")); expect(text).not.toContain(horizonLabel(language, "24h"));
    expect(text).not.toContain(t.unknownMeasure); expect(text).not.toContain(t.unknownHorizon);
  });
  it.each(["future_direction", "above", "constructor", ""])("fails conservatively for unknown direction %s", direction => {
    const { text } = association(direction);
    expect(text).toContain(t.associationUnknown); assertAttributes(text); assertNoAffirmativeObservation(text);
    expect(text).not.toContain("A previous post performed above");
  });
  it.each([["views", null], [null, "24h"]])("preserves independently available attributes (%s, %s)", (metric, horizon) => {
    const { text } = association("unavailable", metric, horizon);
    expect(text).toContain(t.associationUnavailable); assertNoAffirmativeObservation(text);
    if (metric) expect(text).toContain(format(t.associationMetric, { metric: metricLabel(language, metric) }));
    if (horizon) expect(text).toContain(format(t.associationHorizon, { horizon: horizonLabel(language, horizon) }));
    expect(text).not.toContain(t.unknownMeasure); expect(text).not.toContain(t.unknownHorizon);
  });
});
it.each(["en", "ru"] as const)("keeps every association result explicitly descriptive and non-causal (%s)", language => {
  for (const direction of ["positive", "negative", "neutral", "unavailable", null, "future_direction"]) {
    const text = evidenceCopy(language, { ...fixture.evidence[0], kind: "association_evidence", direction });
    expect(text).toContain(dictionary(language).associationNonCausal);
    expect(text).not.toMatch(/caused|improved because|led to|resulted in|стало причиной|привел[аио]?|привёл|улучшил[аио]?/i);
  }
});

describe.each(["en", "ru"] as const)("Silver Bullet shell %s", language => {
  const t = dictionary(language);
  it("preserves sign-in, account scope, accept, refresh, and sign-out", async () => {
    window.localStorage.setItem(languageStorageKey, language);
    const user = userEvent.setup();
    const fetch = vi.fn()
      .mockResolvedValueOnce({ ok: true, json: async () => [{ social_account_id: id, platform: "instagram", username: "creator" }] })
      .mockResolvedValueOnce({ ok: true, json: async () => ({ decision: fixture }) })
      .mockResolvedValueOnce({ ok: true, json: async () => accepted() })
      .mockResolvedValueOnce({ ok: true, json: async () => ({ decision: accepted(2, "evaluation_pending") }) });
    vi.stubGlobal("fetch", fetch);
    render(<Home />);
    await user.selectOptions(screen.getByRole("combobox", { name: /Language|Язык/ }), language);
    expect(screen.getByRole("link", { name: t.skipToContent }).getAttribute("href")).toBe("#workspace");
    expect(screen.getByRole("navigation", { name: t.navigation }).querySelectorAll("a")).toHaveLength(1);
    await user.type(screen.getByLabelText(t.token), "memory-token");
    await user.click(screen.getByRole("button", { name: t.continue }));
    expect(await screen.findByText(t.accountHelp)).toBeTruthy();
    expect(screen.queryByRole("button", { name: t.accept })).toBeNull();
    await user.selectOptions(screen.getByRole("combobox", { name: t.account }), id);
    expect(await screen.findByRole("button", { name: t.accept })).toBeTruthy();
    expect(screen.queryByRole("link", { name: t.reviewExperiment })).toBeNull();
    expect(fetch.mock.calls[1][1].headers).toMatchObject({ Authorization: "Bearer memory-token", "X-Social-Account-Id": id });
    await user.click(screen.getByRole("button", { name: t.accept }));
    expect(await screen.findByRole("link", { name: t.viewProgress })).toBeTruthy();
    expect(fetch.mock.calls[2][0]).toBe(`/api/decisions/${id}/accept`);
    expect(fetch.mock.calls[2][1].method).toBe("POST");
    await user.click(screen.getByRole("button", { name: t.refresh }));
    expect((await screen.findAllByText(t.evaluationPending)).length).toBe(2);
    await user.click(screen.getByRole("button", { name: t.signOut }));
    expect(screen.getByLabelText(t.token)).toBeTruthy();
    expect(screen.queryByRole("combobox", { name: t.account })).toBeNull();
    expect(screen.queryByRole("article")).toBeNull();
    expect(window.localStorage.length).toBe(1);
  });
  it("renders request errors and a retry into the no-decision state", async () => {
    window.localStorage.setItem(languageStorageKey, language);
    const user = userEvent.setup();
    const fetch = vi.fn()
      .mockResolvedValueOnce({ ok: true, json: async () => [{ social_account_id: id, platform: "instagram", username: null }] })
      .mockResolvedValueOnce({ ok: false, json: async () => ({ detail: "unavailable" }) })
      .mockResolvedValueOnce({ ok: true, json: async () => ({ decision: null }) });
    vi.stubGlobal("fetch", fetch);
    render(<Home />);
    await user.selectOptions(screen.getByRole("combobox", { name: /Language|Язык/ }), language);
    await user.type(screen.getByLabelText(t.token), "memory-token");
    await user.click(screen.getByRole("button", { name: t.continue }));
    await user.selectOptions(await screen.findByRole("combobox", { name: t.account }), id);
    expect(await screen.findByRole("alert")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: t.retry }));
    expect(await screen.findByRole("heading", { name: t.noRecommendation })).toBeTruthy();
    expect(screen.queryByRole("article")).toBeNull();
    expect(screen.getByRole("button", { name: t.refresh })).toBeTruthy();
  });
  it("cancels publication selection without writing a permanent link", async () => {
    const user = userEvent.setup();
    const fetch = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ items: [{ content_item_id: id, published_at: "2026-09-30T11:00:00Z", platform: "instagram", caption: "A published post" }], next_offset: null }) });
    vi.stubGlobal("fetch", fetch);
    card(accepted(), language);
    await user.click(screen.getAllByRole("button", { name: t.choose })[0]);
    await user.click(screen.getByRole("radio"));
    const confirmation = screen.getByRole("group", { name: t.link });
    expect(within(confirmation).getByText(t.permanent)).toBeTruthy();
    await user.click(within(confirmation).getByRole("button", { name: t.cancel }));
    expect(screen.queryByRole("group", { name: t.link })).toBeNull();
    expect((screen.getByRole("radio") as HTMLInputElement).checked).toBe(false);
    expect(fetch).toHaveBeenCalledTimes(1);
  });
});

it("shows loading during authentication and handles an accountless creator", async () => {
  const user = userEvent.setup();
  let resolveAccounts!: (response: unknown) => void;
  vi.stubGlobal("fetch", vi.fn().mockReturnValue(new Promise(resolve => { resolveAccounts = resolve; })));
  render(<Home />);
  await user.selectOptions(screen.getByRole("combobox", { name: /Language|Язык/ }), "en");
  const t = dictionary("en");
  await user.type(screen.getByLabelText(t.token), "memory-token");
  await user.click(screen.getByRole("button", { name: t.continue }));
  expect(screen.getByRole("status").textContent).toBe(t.loading);
  expect((screen.getByRole("button", { name: t.continue }) as HTMLButtonElement).disabled).toBe(true);
  resolveAccounts({ ok: true, json: async () => [] });
  expect(await screen.findByText(t.noAccounts)).toBeTruthy();
  expect(screen.queryByRole("article")).toBeNull();
});
it("keeps candidate errors retryable and renders an empty candidate page", async () => {
  const t = dictionary("en"); const user = userEvent.setup();
  const fetch = vi.fn().mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValueOnce({ ok: true, json: async () => ({ items: [], next_offset: null }) });
  vi.stubGlobal("fetch", fetch); card(accepted());
  await user.click(screen.getAllByRole("button", { name: t.choose })[0]);
  expect(await screen.findByRole("alert")).toBeTruthy();
  await user.click(screen.getAllByRole("button", { name: t.choose })[0]);
  expect(await screen.findByText(t.noCandidates)).toBeTruthy();
  expect(screen.queryByRole("radio")).toBeNull();
  expect(screen.queryByRole("button", { name: t.link })).toBeNull();
});

describe.each(["en", "ru"] as const)("daily-use refinement %s", language => {
  const t = dictionary(language);
  it("leads signed-out creators with sign-in, not a Current Decision", async () => {
    const user = userEvent.setup(); render(<Home />);
    await user.selectOptions(screen.getByRole("combobox", { name: /Language|Язык/ }), language);
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe(t.product);
    expect(screen.getByRole("heading", { name: t.signIn })).toBeTruthy();
    expect(screen.queryByRole("heading", { name: t.recommendation })).toBeNull();
    expect(screen.getByRole("button", { name: t.continue })).toBeTruthy();
    expect(screen.getByText(t.signInHelp).className).toBe("help-copy");
  });
  it.each(["pending_maturity", "evaluation_pending", "missing_observation", "partially_evaluated"])("explains the forming result without conflating %s", status => {
    const decision = accepted(2, status); const { container } = card(decision, language);
    expect(screen.getByRole("heading", { name: t.resultForming })).toBeTruthy();
    expect(screen.getByText(t.linkedPending)).toBeTruthy();
    expect(screen.getByText(format(t.linked, { linked: 2, total: 2 }))).toBeTruthy();
    expect(screen.getByText(`${t.measured}: 0`)).toBeTruthy();
    const note = container.querySelector(".progress-next")!.textContent;
    if (status === "pending_maturity") expect(note).toBe(format(t.observationPending, { horizon: horizonLabel(language, "24h") }));
    else if (status === "evaluation_pending") expect(note).toBe(t.processingPending);
    else expect(note).toBe(t.metricsPending);
    expect(screen.getAllByRole("button", { name: t.refresh })).toHaveLength(1);
    expect(container.querySelector(".execution-section .refresh")).toBeTruthy();
  });
  it("does not imply ongoing data collection after abandonment", () => {
    const decision = accepted(2, "pending_maturity"); decision.execution_protocol!.status = "abandoned";
    card(decision, language);
    expect(screen.queryByText(t.resultForming)).toBeNull();
    expect(screen.queryByText(t.linkedPending)).toBeNull();
    expect(screen.queryByRole("button", { name: t.stop })).toBeNull();
    expect(screen.getAllByText(t.abandoned)).toHaveLength(2);
  });
});

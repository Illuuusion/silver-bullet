import { expect, it } from "vitest";
import { historyGroup } from "../lib/studio";

it("groups calendar dates across year boundaries using local midnight", () => {
  const now = new Date(2026, 0, 2, 0, 1).getTime();
  expect(historyGroup(new Date(2026, 0, 2, 0, 0).toISOString(), now)).toBe("today");
  expect(historyGroup(new Date(2026, 0, 1, 23, 59).toISOString(), now)).toBe("yesterday");
  expect(historyGroup(new Date(2025, 11, 26, 0, 0).toISOString(), now)).toBe("week");
  expect(historyGroup(new Date(2025, 11, 25, 23, 59).toISOString(), now)).toBe("earlier");
});

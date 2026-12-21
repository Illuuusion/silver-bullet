import { JSDOM } from "jsdom";
// Node 26 exposes its own non-browser localStorage. Use jsdom's origin-scoped
// Storage implementation so these tests exercise the browser preference contract.
Object.defineProperty(window, "localStorage", {
  configurable: true,
  value: new JSDOM("", { url: "http://localhost" }).window.localStorage,
});

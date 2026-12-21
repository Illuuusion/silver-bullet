import { authApi, type Onboarding, type Session } from "./auth";
import { type Language, languageStorageKey } from "./i18n";

export const languageCookie = "silver-bullet-language";
export const explicitLanguageKey = "silver-bullet-explicit-language";
const valid = (value: unknown): value is Language => value === "ru" || value === "en";

// One store per application root. Session storage carries explicit intent across
// OAuth document navigations; the non-sensitive cookie supplies the server locale.
export function createLocaleStore(initial: Language) {
  let current = initial, initialized = false, explicit = false;
  let authenticated: { session: Session; profile: Onboarding } | null = null;
  let writes = Promise.resolve();
  let readOnly = false;
  const listeners = new Set<() => void>();
  function remember(value: Language) {
    try { localStorage.setItem(languageStorageKey, value); } catch { /* Memory remains authoritative. */ }
    try { document.cookie = `${languageCookie}=${value}; Path=/; Max-Age=31536000; SameSite=Lax${location.protocol === "https:" ? "; Secure" : ""}`; } catch { /* Browser can disable cookies. */ }
  }
  function initialize() {
    if (initialized || typeof window === "undefined") return;
    initialized = true;
    let selected: string | null = null;
    try { selected = sessionStorage.getItem(explicitLanguageKey); } catch { /* Use persisted browser preference. */ }
    explicit = valid(selected);
    if (!explicit) {
      // Server cookie wins over legacy local storage if both exist.
      selected = document.cookie.split("; ").find(item => item.startsWith(`${languageCookie}=`))?.split("=")[1] ?? null;
      if (!valid(selected)) { try { selected = localStorage.getItem(languageStorageKey); } catch { /* Use default. */ } }
    }
    if (valid(selected)) current = selected;
    remember(current);
  }
  function notify() { for (const listener of listeners) listener(); }
  function persist() {
    const target = authenticated, value = current;
    if (readOnly || !target?.profile.onboarding_completed_at) return;
    // Serialize selections so an older successful write cannot replace a newer one.
    writes = writes.then(async () => {
      if (authenticated !== target) return;
      try {
        await authApi("onboarding", "POST", { display_name: target.profile.display_name, preferred_language: value }, target.session.csrf_token);
        target.profile = { ...target.profile, preferred_language: value };
      } catch { /* Never revert the user's selected UI language. */ }
    });
  }
  return {
    snapshot: () => { initialize(); return current; },
    serverSnapshot: () => initial,
    subscribe: (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener); }; },
    change: (value: Language) => {
      initialize(); explicit = true; current = value;
      try { sessionStorage.setItem(explicitLanguageKey, value); } catch { /* Intent remains in memory. */ }
      remember(value); notify(); persist();
    },
    authenticate: (session: Session | null, profile?: Onboarding, viewOnly = false) => {
      readOnly = viewOnly;
      initialize();
      authenticated = session && profile ? { session, profile } : null;
      if (!authenticated) return;
      if (!explicit && profile && valid(profile.preferred_language)) {
        current = profile.preferred_language; remember(current); notify();
      } else if (explicit) persist();
    },
  };
}
export type LocaleStore = ReturnType<typeof createLocaleStore>;

import { Language } from "./i18n";
const en = {
  continue: "Continue with Instagram",
  help: "One account for your ideas, scripts and Instagram.",
  complete: "Complete sign in with Instagram",
  confirm: "Complete sign in with the account you authorized on Instagram.",
  errors: {
    oauth_cancelled: "Instagram sign-in was cancelled. You can try again.",
    oauth_denied: "Instagram access was denied. Try again and allow the required permissions.",
    invalid_state: "This sign-in has expired or already been used. Start again.",
    provider_unavailable: "Instagram is unavailable. Please try again.",
    permissions_missing: "Allow the required Instagram permissions and try again.",
    invalid_identity: "Instagram could not verify your account. Please try again.",
    ownership_conflict: "This Instagram account cannot be used to sign in.",
    signup_disabled: "Instagram signup is not enabled. Please try again later.",
    login_disabled: "Instagram sign-in is currently unavailable.",
    session_failed: "Sign-in could not be completed. Please try again.",
  },
};
const ru: typeof en = {
  continue: "Войти через Instagram",
  help: "Один аккаунт для ваших идей, сценариев и Instagram.",
  complete: "Завершить вход через Instagram",
  confirm: "Завершите вход с аккаунтом, выбранным в Instagram.",
  errors: {
    oauth_cancelled: "Вход через Instagram отменён. Можно попробовать снова.",
    oauth_denied: "Доступ к Instagram отклонён. Повторите вход и предоставьте необходимые разрешения.",
    invalid_state: "Срок действия входа истёк или он уже использован. Начните снова.",
    provider_unavailable: "Instagram недоступен. Повторите попытку.",
    permissions_missing: "Предоставьте необходимые разрешения Instagram и повторите вход.",
    invalid_identity: "Instagram не смог подтвердить аккаунт. Повторите попытку.",
    ownership_conflict: "Этот аккаунт Instagram нельзя использовать для входа.",
    signup_disabled: "Регистрация через Instagram отключена. Попробуйте позже.",
    login_disabled: "Вход через Instagram сейчас недоступен.",
    session_failed: "Не удалось завершить вход. Повторите попытку.",
  },
};
export type InstagramAuthError = keyof typeof en.errors;
export function instagramAuthDictionary(language: Language) { return language === "ru" ? ru : en; }
export function authErrorCode(value: unknown): InstagramAuthError {
  return typeof value === "string" && Object.hasOwn(en.errors, value) ? value as InstagramAuthError : "session_failed";
}

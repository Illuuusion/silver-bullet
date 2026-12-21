import { Language } from "./i18n";
const en = {
  email: "Email", continueEmail: "Continue with email", emailHelp: "Use your invited email address. No password needed.",
  inbox: "Check your inbox", inboxHelp: "If this email can sign in, we sent a link. It expires in 10 minutes. Open it in this browser.",
  again: "Request another link", confirm: "Complete sign-in", confirmHelp: "Continue only if you requested this link. Sign-in requires the same browser where you entered your email.",
  invalid: "This link is unavailable", invalidHelp: "It may have expired, been used, or been opened in another browser. Request a new link in this browser.",
  retry: "Try again", error: "We couldn’t complete the request. Please try again.", name: "Display name", onboarding: "Welcome to Silver Bullet", save: "Continue", ready: "Your account is ready", next: "Instagram connection comes next.",
};
const ru: typeof en = {
  email: "Электронная почта", continueEmail: "Продолжить с почтой", emailHelp: "Используйте приглашённый адрес. Пароль не нужен.",
  inbox: "Проверьте почту", inboxHelp: "Если вход с этой почтой доступен, мы отправили ссылку. Она действует 10 минут. Откройте её в этом браузере.",
  again: "Запросить новую ссылку", confirm: "Завершить вход", confirmHelp: "Продолжайте, только если вы запросили эту ссылку. Используйте тот же браузер, где вы ввели почту.",
  invalid: "Ссылка недоступна", invalidHelp: "Ссылка могла истечь, быть использована или открыта в другом браузере. Запросите новую ссылку в этом браузере.",
  retry: "Повторить", error: "Не удалось выполнить запрос. Попробуйте ещё раз.", name: "Отображаемое имя", onboarding: "Добро пожаловать в Silver Bullet", save: "Продолжить", ready: "Ваш аккаунт готов", next: "Подключение Instagram — следующий шаг.",
};
export function authDictionary(language: Language) { return language === "ru" ? ru : en; }

import { Language } from "./i18n";
const en = {
  connect: "Connect Instagram", connecting: "Connecting Instagram…", connected: "Instagram connected",
  next: "Content import is the next step. No content has been imported yet.",
  importContent: "Import recent content", importing: "Importing recent posts…",
  imported: "posts imported", found: "posts found", queued: "queued for analysis",
  analysisPending: "Content is queued for analysis. Results will appear later.",
  importedContent: "Imported content", noCaption: "Reel without a caption",
  empty: "No eligible Reels were found in this recent selection.",
  partial: "Some posts were imported. Try again to finish the recent import.",
  importError: "Content import could not finish. Check your connection and try again.",
  metricsMissing: "Content can be imported. Insights are unavailable until you grant insights access.",
  not_connected: "Connect your professional Instagram account to continue.",
  requires_credential_upgrade: "We’re preparing Instagram access automatically. Your content will be available to import when it’s ready.", upgrading: "Preparing Instagram access…", upgrade_retry: "Instagram access preparation was interrupted. We’ll retry automatically.",
  permission_incomplete: "Instagram is connected, but insights permission is missing. Reconnect and grant access to insights.",
  reconnect_required: "Instagram needs authorization again.", disconnected: "Instagram disconnected. Your historical data is preserved.",
  reconnect: "Reconnect Instagram", disconnect: "Disconnect Instagram", confirm: "Complete Instagram connection",
  confirmHelp: "Confirm the connection for the account you authorized on Instagram. Complete this promptly; authorization codes expire.",
  error: "Instagram connection could not be completed. Return home and try again.",
  back: "Return home", retry: "Try again", mock: "Mock Instagram consent", mockHelp: "Development test only. This does not connect a real Meta account.", consent: "Authorize test account",
};
const ru: typeof en = {
  connect: "Подключить Instagram", connecting: "Подключаем Instagram…", connected: "Instagram подключён",
  next: "Следующий шаг — импорт контента. Контент ещё не импортирован.",
  importContent: "Импортировать недавний контент", importing: "Импортируем недавние публикации…",
  imported: "публикаций импортировано", found: "публикаций найдено", queued: "отправлено на анализ",
  analysisPending: "Контент отправлен на анализ. Результаты появятся позже.",
  importedContent: "Импортированный контент", noCaption: "Reel без подписи",
  empty: "В недавних публикациях не найдено подходящих Reels.",
  partial: "Часть публикаций импортирована. Попробуйте снова, чтобы завершить импорт.",
  importError: "Не удалось завершить импорт. Проверьте подключение и попробуйте снова.",
  metricsMissing: "Контент можно импортировать. Статистика недоступна без разрешения на её просмотр.",
  not_connected: "Подключите профессиональный аккаунт Instagram, чтобы продолжить.",
  requires_credential_upgrade: "Автоматически готовим доступ к Instagram. После подготовки можно будет импортировать контент.", upgrading: "Готовим доступ к Instagram…", upgrade_retry: "Подготовка доступа к Instagram прервалась. Повторим автоматически.",
  permission_incomplete: "Instagram подключён, но нет разрешения на статистику. Подключите аккаунт заново и разрешите доступ к статистике.",
  reconnect_required: "Нужно повторно авторизовать Instagram.", disconnected: "Instagram отключён. Исторические данные сохранены.",
  reconnect: "Подключить Instagram заново", disconnect: "Отключить Instagram", confirm: "Завершить подключение Instagram",
  confirmHelp: "Подтвердите подключение аккаунта, выбранного в Instagram. Сделайте это сразу: код авторизации имеет срок действия.",
  error: "Не удалось завершить подключение Instagram. Вернитесь на главную и попробуйте снова.",
  back: "На главную", retry: "Попробовать снова", mock: "Тестовое разрешение Instagram", mockHelp: "Только для разработки. Реальный аккаунт Meta не подключается.", consent: "Разрешить доступ к тестовому аккаунту",
};
export const instagramDictionary = (language: Language) => language === "ru" ? ru : en;

export function importFailureMessage(kind: string, language: Language): string {
  const messages: Record<string, [string, string]> = {
    import_queue_full: ["Сейчас выполняются два импорта. Подождите их завершения и повторите; генерация доступна.", "Two imports are active. Wait for completion and retry; Generation remains available."],
    continuation_unavailable: ["Продолжение недоступно после изменения подключения. Загрузите недавние Reels заново.", "Continuation is unavailable after a connection change. Reload recent Reels."],
    insights_authorization_failure: ["Meta не предоставила статистику. Подключите Instagram заново с разрешением instagram_business_manage_insights; если Meta отклоняет его, владелец приложения должен проверить доступ к permission в Meta App Dashboard.", "Meta did not provide insights. Reconnect with instagram_business_manage_insights; if Meta rejects it, the app owner must check permission access in Meta App Dashboard."],
    insights_unavailable: ["Meta не вернула статистику для части Reels. Доступные значения сохранены, остальные отмечены как «Нет данных».", "Meta did not return insights for some Reels. Available values are saved; others are marked Unavailable."],
    insights_temporarily_unavailable: ["Статистика Meta временно недоступна. Публикации и доступные значения сохранены.", "Meta insights are temporarily unavailable. Posts and available values are saved."],
    rate_limited: ["Instagram ограничил частоту запросов. Сохранённые Reels доступны; повторите импорт позже.", "Instagram limited request frequency. Saved Reels are available; retry import later."],
    timeout: ["Instagram не ответил вовремя. Сохранённые публикации доступны; импорт можно повторить.", "Instagram did not respond in time. Saved publications are available; you can retry import."],
    network_failure: ["Связь с Instagram прервалась. Повторите импорт позже.", "The connection to Instagram was interrupted. Retry import later."],
    authorization_required: ["Для продолжения подключите Instagram заново.", "Reconnect Instagram to continue."],
    invalid_token: ["Авторизация истекла или отозвана. Подключите Instagram заново.", "Authorization expired or was revoked. Reconnect Instagram."],
    account_restricted: ["Instagram ограничил доступ к аккаунту. Проверьте его статус в Instagram.", "Instagram restricted this account. Review its status in Instagram."],
    pagination_stalled: ["Instagram повторил страницу. Часть публикаций сохранена; импорт можно повторить.", "Instagram repeated a page. Some publications were saved; you can retry import."],
    interrupted: ["Импорт прерван. Сохранённые Reels доступны; запустите импорт заново.", "Import was interrupted. Saved Reels are available; restart import."],
    malformed_response: ["Instagram вернул некорректный ответ. Сохранённые публикации доступны.", "Instagram returned an invalid response. Saved publications are available."],
  };
  return (messages[kind] ?? ["Instagram временно недоступен. Сохранённые Reels доступны; повторите импорт позже.", "Instagram is temporarily unavailable. Saved Reels are available; retry import later."])[language === "ru" ? 0 : 1];
}

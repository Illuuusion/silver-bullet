import { Language } from "@/lib/i18n";

export function PilotPrivacy({ language }: { language: Language }) {
  const ru = language === "ru";
  return <aside className="scope" aria-label={ru ? "Данные в пилоте" : "Pilot privacy"}>
    <h2>{ru ? "Данные в пилоте" : "Pilot privacy"}</h2>
    <p>{ru
      ? "Это временная тестовая среда только для приглашённых тестеров. Исходные публикации и решения синтетические. Подключения к Instagram и публикации контента нет. Сервис работает на компьютере владельца."
      : "This temporary test environment is restricted to invited testers. Source posts and decisions are synthetic. There is no Instagram connection or content publication. The service runs on the owner's computer."}</p>
    <p>{ru
      ? "Вы можете вводить собственный текст: контекст и черновики сохраняются в базе. Не вводите секреты, чужие персональные данные или чувствительную информацию. Аналитика посещений и рекламные трекеры не добавлены."
      : "You may enter your own text: context and drafts are stored in the database. Do not enter secrets, other people's personal data or sensitive information. No visitor analytics or advertising trackers have been added."}</p>
    <p>{ru
      ? "Для экспорта своих данных, отключения аккаунта или удаления черновиков обратитесь к владельцу тем же личным каналом, которым получили приглашение. Укажите только имя тестера, не код входа. Владелец проверит запрос; публичного экспорта или удаления нет."
      : "To export your data, disable your account or delete drafts, contact the owner through the same private channel used for your invitation. Give only your tester name, never your login code. The owner will verify the request; there is no public export or deletion endpoint."}</p>
    <p>{ru
      ? "План хранения: ручное удаление черновиков не позднее 30 дней после завершения пилота; проверенный запрос обрабатывается в течение 7 дней. Данные могут быть удалены в конце теста. Закрытие временного адреса само по себе не удаляет черновики. Минимальные записи доступа и неизменяемая история могут остаться до уничтожения отдельной базы; резервные копии, если создаются, хранятся зашифрованными до 14 дней. Восстановление требует повторного удаления. Это тест, без обещания постоянной доступности."
      : "Retention plan: drafts are manually removed within 30 days after the pilot ends; verified requests are handled within 7 days. Data may be removed at the end of testing. Closing the temporary URL does not itself delete drafts. Minimal access records and immutable history may remain until the dedicated database is destroyed; backups, if created, are encrypted and kept for up to 14 days. Restoration requires reapplying deletion. This is a test with no promise of continuous availability."}</p>
  </aside>;
}

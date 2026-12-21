"use client";

import Link from "next/link";
import { useLanguage } from "@/lib/use-language";
import { trendsCopy } from "@/lib/trends-i18n";

export default function YouTubePrivacy() {
  const [language] = useLanguage(), t = trendsCopy[language], ru = language === "ru";
  return <main className="legal-page"><nav><Link href="/" prefetch={false}>Silver Bullet</Link></nav>
    <h1>{ru ? "YouTube: условия и данные" : "YouTube: terms and data"}</h1>
    <p>{t.youtubeHelp}</p><p>{t.youtubePrivacy}</p>
    <p>{ru ? "Используя функции YouTube в Silver Bullet, вы соглашаетесь с Условиями использования YouTube. Перед показом данных требуется отдельная отметка согласия с этими условиями и ознакомления с этой политикой." : "By using YouTube features in Silver Bullet you agree to be bound by the YouTube Terms of Service. Displaying data requires a separate acknowledgment of those terms and this privacy policy."}</p>
    <p>{ru ? "YouTube OAuth не используется. Мы не запрашиваем пароль Google, доступ к вашему каналу или аккаунту YouTube. Публичный каталог общий; ваши заметки сохраняются в выбранном Workspace с обычной изоляцией аккаунтов. Поисковые фильтры не передаются Google. Для удаления собственных заметок используйте удаление в Generation; это не удаляет публикации на YouTube. Запросы об удалении публичных данных направляются оператору Silver Bullet через контакт, указанный в основной политике конфиденциальности." : "YouTube OAuth is not used. We do not request Google passwords or access to your channel or YouTube account. The public catalog is shared; your notes are saved within the selected Workspace with account isolation. Search filters are not sent to Google. Delete your own notes in Generation; this does not delete content on YouTube. Send requests to delete public data to the Silver Bullet operator through the contact in the main privacy policy."}</p>
    <p><a href="https://www.youtube.com/t/terms" target="_blank" rel="noopener noreferrer">{t.youtubeTerms}</a> · <a href="https://policies.google.com/privacy" target="_blank" rel="noopener noreferrer">{t.googlePrivacy}</a> · <Link href="/legal/privacy">{t.ourPrivacy}</Link></p>
  </main>;
}

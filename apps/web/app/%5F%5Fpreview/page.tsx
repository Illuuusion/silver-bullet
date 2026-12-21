
import Link from "next/link";
import { notFound } from "next/navigation";
import { PreviewStart } from "./start";
export const dynamic = "force-dynamic";
export default function PreviewControls() {
  if (process.env.SB_ISOLATED_LEGAL_PREVIEW !== "1") notFound();
  return <main className="legal-page"><p className="eyebrow">Локальный просмотр владельца</p><h1>Silver Bullet</h1><p>Этот служебный экран создаёт только вымышленную идентичность в отдельной временной БД. Instagram OAuth не выполняется. На страницах документов показаны настоящие неутверждённые проекты; подтверждения относятся только к синтетическим текстам проверки.</p><PreviewStart /><p><Link href="/">Открыть публичную стартовую страницу</Link></p><p>После подтверждения можно открыть приложение и повторно обновить страницу. Для нового синтетического пользователя вернитесь сюда.</p></main>;
}

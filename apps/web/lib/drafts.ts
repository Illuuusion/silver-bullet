import { CreatorScope } from "./decisions";

export type ReelReferenceCandidate = { caption?: string | null; content_item_id: string; reference_identity: string; published_at: string; permalink: string | null };
export type ReelReference = Omit<ReelReferenceCandidate, "permalink" | "caption"> & { kind: "creator_reel_reference"; topic: string; topic_confirmed: boolean };
export type CreatorContext = { topic: string; audience: string; goal: string; recording_format: "" | "talking" | "hands" | "screen"; message: string; example: string; cta: string; reel_reference?: ReelReference | null };
export type ProductionPlan = { sequence: string; visual_plan: string; filming_instructions: string; ending: string; cta: string; creator_reviewed: boolean };
export type Readiness = { state: "INCOMPLETE" | "READY_TO_FILM"; unresolved: string[] };
export const emptyContext: CreatorContext = { topic: "", audience: "", goal: "", recording_format: "", message: "", example: "", cta: "" };
export type PreparedBrief = Pick<Draft, "concept" | "objective" | "hook" | "intended_content_format"> & { creator_context: CreatorContext; production_plan: ProductionPlan; readiness: Readiness };
export type Draft = {
  creator_context?: CreatorContext | null;
  production_plan?: ProductionPlan | null;
  readiness?: Readiness;
  id: string; version: number; objective: string; concept: string; hook: string;
  intended_content_format: string; idea: string; explanation: string; uncertainty_kinds: string[];
  publication?: DraftPublication | null;
  observations?: { horizon: string; state: "pending" | "available" | "unavailable" }[];
  publication_confirmed_at?: string | null;
  reference_state?: "available" | "unavailable" | null;
};
export async function draftApi<T>(scope: CreatorScope, path: string, body?: object): Promise<T> {
  const response = await fetch(`/api/workspace/${path}`, {
    method: body ? "POST" : "GET", credentials: "same-origin", cache: "no-store",
    headers: { "X-Social-Account-Id": scope.accountId, ...(body ? { "X-CSRF-Token": scope.csrf ?? "", "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!response.ok) throw new Error(response.status === 409 ? "conflict" : "request");
  return response.json() as Promise<T>;
}
export const draftCopy = {
  en: { use: "Use idea", continue: "Continue draft", title: "Your draft", history: "Saved drafts", note: "This is a general idea, not a measured experiment. There is no measured success expectation.", concept: "Concept / working title", objective: "Core message / angle", hook: "Hook idea (optional)", intended_content_format: "Content format", save: "Save draft", saved: "Draft saved", back: "Back to workspace", error: "Could not prepare or save. Your edits are still here.", conflict: "This draft changed in another session. Your edits are still here. Copy them before reloading the saved draft.", reload: "Reload saved draft" },
  ru: { use: "Использовать идею", continue: "Продолжить черновик", title: "Ваш черновик", history: "Сохранённые черновики", note: "Это общая идея, а не измеряемый эксперимент. Измеряемого ожидания успеха нет.", concept: "Концепция / рабочее название", objective: "Основная мысль / ракурс", hook: "Идея хука (необязательно)", intended_content_format: "Формат контента", save: "Сохранить черновик", saved: "Черновик сохранён", back: "Назад в рабочее пространство", error: "Не удалось подготовить или сохранить план. Ваши правки остаются здесь.", conflict: "Черновик изменён в другой сессии. Ваши правки остаются здесь. Скопируйте их перед загрузкой сохранённого черновика.", reload: "Загрузить сохранённый черновик" },
};

export type DraftPublication = { caption?: string | null; content_item_id: string; published_at: string; permalink: string | null; publication_identity: string };
export const referenceCopy = {
  en: { title: "Reel reference (optional)", choose: "Use this Reel as a reference", hint: "This is inspiration, not a claim that this Reel was published from this draft. Selecting it creates no publication link. Its subject comes from your confirmation; AI has not inferred it.", topic: "What is this reference Reel about?", confirm: "I confirm that this description is the subject of my reference Reel and want to use it for this brief.", unresolved: "The reference topic is unresolved until you supply and confirm its subject.", remove: "Remove reference", empty: "No imported Reels are available in this account.", more: "More reference Reels", unavailable: "This reference is no longer available or its identity changed. Your description is retained. Select it again or remove it before preparing or saving.", saved: "Subject supplied and confirmed by you", publication: "Confirm: this Reel was published from this draft" },
  ru: { title: "Reel для вдохновения (необязательно)", choose: "Использовать Reel как ориентир", hint: "Это источник вдохновения, а не утверждение, что Reel опубликован по этому черновику. Выбор не создаёт связь с публикацией. Тему подтверждаете вы; ИИ её не определял.", topic: "О чём этот Reel для вдохновения?", confirm: "Я подтверждаю, что описание соответствует теме выбранного Reel, и хочу использовать её для этого плана.", unresolved: "Тема выбранного Reel остаётся нерешённой, пока вы не опишете и не подтвердите её.", remove: "Убрать ориентир", empty: "В этом аккаунте нет импортированных Reels.", more: "Ещё Reels для вдохновения", unavailable: "Reel больше недоступен или изменился. Ваше описание сохранено. Выберите Reel заново или уберите ориентир перед подготовкой или сохранением.", saved: "Тема указана и подтверждена вами", publication: "Подтвердить: этот Reel опубликован по этому черновику" },
};
export const publicationCopy = {
  en: { title: "Publication", choose: "Select an imported Instagram Reel", empty: "No unlinked imported Reels are available. Return to the workspace.", open: "Open Reel on Instagram", confirm: "I confirm that this Reel corresponds to this saved draft. This association does not establish that the draft caused its results.", link: "Confirm publication link", linked: "Linked publication", pending: "Observation pending", available: "Observation available", unavailable: "Observation unavailable", note: "View observations use the publication's 24-hour, 72-hour and 7-day windows. Missed windows cannot be reconstructed. These are descriptive observations, not experiment success.", refresh: "Refresh observations", error: "Could not load or link the publication. Reload the saved draft and try again.", conflict: "The draft or publication changed, or this Reel was already linked. Reload the saved draft before selecting again.", more: "More imported Reels", unsaved: "Save your edits before selecting a publication.", noLink: "Publication linked; Instagram link unavailable." },
  ru: { title: "Публикация", choose: "Выбрать импортированный Instagram Reel", empty: "Нет свободных импортированных Reels. Вернитесь в рабочее пространство.", open: "Открыть Reel в Instagram", confirm: "Я подтверждаю, что этот Reel соответствует сохранённому черновику. Эта связь не доказывает, что черновик стал причиной результата.", link: "Подтвердить связь с публикацией", linked: "Связанная публикация", pending: "Наблюдение ожидается", available: "Наблюдение доступно", unavailable: "Наблюдение недоступно", note: "Наблюдения просмотров используют окна 24 часа, 72 часа и 7 дней после публикации. Пропущенные окна нельзя восстановить. Это описательные наблюдения, а не успех эксперимента.", refresh: "Обновить наблюдения", error: "Не удалось загрузить или связать публикацию. Загрузите сохранённый черновик и повторите попытку.", conflict: "Черновик или публикация изменены, либо этот Reel уже связан. Загрузите сохранённый черновик перед повторным выбором.", more: "Ещё импортированные Reels", unsaved: "Сохраните правки перед выбором публикации.", noLink: "Публикация связана; ссылка Instagram недоступна." },
};

export const briefCopy = {
  en: {
    intro: "Let's make this idea specific.", details: "Add your message, example and optional CTA", source: "These constraints come from you. Suggested instructions are creative assistance, not an evidence-backed prediction. Silver Bullet does not publish your Reel.",
    topic: "What is the Reel about?", audience: "Who should watch it?", goal: "What do you want the viewer to gain or do?", recording_format: "How can you realistically film it?",
    message: "Your core message (optional now)", example: "The actual example or steps you can show (optional now)", cta: "Your requested viewer action (optional; only if it serves your goal)",
    hint: "Use a specific topic and audience. Leave unknown details blank; they will remain unresolved. Add your own message and example to make the plan executable.",
    unspecified: "Not decided", talking: "Talking to camera", hands: "Hands-only demonstration", screen: "Screen recording", prepare: "Prepare brief", preview: "Prepared brief preview", replace: "Use this preview and replace the brief text", cancel: "Keep my current text", warning: "Applying this preview replaces your current title, message, hook and production instructions. Nothing is saved until you choose Save draft.",
    sequence: "Shot / scene sequence", visual_plan: "Visual execution", filming_instructions: "Filming instructions", ending: "Ending", planCta: "CTA (optional)",
    review: "I checked that my topic and audience are specific, the opening, middle and ending are executable, my statements are accurate, the shots are feasible, and no required choices remain.",
    incomplete: "Incomplete", ready: "Ready to film", unsaved: "Unsaved changes — save before readiness is evaluated", choices: "What you must still decide or check", intended_content_format: "A feasible filming format", creator_review: "Review accuracy, specificity and filming feasibility", production_plan: "Prepare a production plan", concept: "A specific working title", objective: "A clear main message", hook: "An executable opening", saved: "Saved draft",
  },
  ru: {
    intro: "Давайте сделаем идею конкретной.", details: "Добавить основную мысль, пример и необязательный призыв", source: "Эти вводные указаны вами. Предложенный план — творческая помощь, а не прогноз на основе данных. Silver Bullet не публикует ваш Reel.",
    topic: "О чём будет Reel?", audience: "Кто должен его посмотреть?", goal: "Что зритель должен узнать или сделать?", recording_format: "Как вы реально можете это снять?",
    message: "Ваша основная мысль (пока необязательно)", example: "Конкретный пример или шаги, которые вы покажете (пока необязательно)", cta: "Ваш призыв к зрителю (необязательно; если соответствует цели)",
    hint: "Укажите конкретную тему и аудиторию. Неизвестные детали оставьте пустыми — они останутся нерешёнными. Добавьте свою мысль и пример, чтобы план можно было снять.",
    unspecified: "Пока не решено", talking: "Рассказ в кадре", hands: "Демонстрация руками", screen: "Запись экрана", prepare: "Подготовить план", preview: "Предпросмотр плана", replace: "Использовать этот план и заменить текст черновика", cancel: "Оставить мой текст", warning: "Этот план заменит текущее название, основную мысль, хук и инструкции по съёмке. Изменения сохранятся только после нажатия «Сохранить черновик».",
    sequence: "Последовательность кадров / сцен", visual_plan: "Визуальное решение", filming_instructions: "Инструкции по съёмке", ending: "Финал", planCta: "Призыв к действию (необязательно)",
    review: "Я проверил(а): тема и аудитория конкретны, начало, середину и финал можно снять, мои утверждения точны, кадры выполнимы и обязательных нерешённых вопросов нет.",
    incomplete: "Не завершён", ready: "Можно снимать", unsaved: "Есть несохранённые изменения — сохраните их для проверки готовности", choices: "Что ещё нужно решить или проверить", intended_content_format: "Выполнимый формат съёмки", creator_review: "Проверить точность, конкретность и возможность съёмки", production_plan: "Подготовить план съёмки", concept: "Конкретное рабочее название", objective: "Понятная основная мысль", hook: "Начало, которое можно снять", saved: "Сохранённый черновик",
  },
};

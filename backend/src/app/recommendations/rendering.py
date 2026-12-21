"""Backend-owned closed output language: ideas, never measured outcomes."""

from app.recommendations.contracts import GeneratedIdea, GenerationRequest, Reasoning


def render_idea(request: GenerationRequest, source_index: int = 0) -> GeneratedIdea:
    ru = request.goals.language == "ru"
    source = request.sources[source_index]
    return GeneratedIdea(
        title="Следующий шаг по выбранной теме" if ru else "Next step on your preferred topic",
        hook="Как сделать первый шаг? Покажу на примере."
        if ru
        else "How do you start? Let me show an example.",
        beats=(
            "Покажите исходную задачу из предыдущего Reel."
            if ru
            else "Show the starting problem from the previous Reel.",
            "Снимите один практический шаг по первой выбранной вами теме."
            if ru
            else "Film one practical step about your first preferred topic.",
            "Покажите результат и предложите зрителю попробовать."
            if ru
            else "Show the result and invite the viewer to try.",
        ),
        recording_format="Три коротких кадра: задача, действие, результат; телефон на штативе."
        if ru
        else "Three short shots: problem, action, result; phone on a tripod.",
        goal_fit=(
            "Это творческая идея, а не измеренный результат. "
            "План предлагает практический пример по выбранной вами теме для вашей аудитории. "
            "Проверьте соответствие вашему направлению, стилю и ограничениям."
            if ru
            else "This is a creative idea, not a measured outcome. "
            "The plan proposes a practical example on your preferred topic for your "
            "stated audience. Review its fit with your direction, style and constraints."
        ),
        reasoning=(
            Reasoning(
                binding=source.binding,
                caption_quote=source.caption,
                creative_connection="Предыдущая подпись — отправная точка для продолжения; "
                "соответствие проверьте сами."
                if ru
                else "The previous caption is a starting point for a follow-up; "
                "verify the relevance yourself.",
            ),
        ),
        limitations=request.limitations,
    )

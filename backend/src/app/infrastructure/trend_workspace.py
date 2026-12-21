"""Bridge a rights-reviewed idea to the existing owner/account-fenced note command."""

from app.creator_studio.contracts import SaveNote
from app.identity.contracts import AuthenticatedCreator
from app.infrastructure.persistence.creator_studio import CreatorStudio
from app.trends.contracts import Language


class StudioIdeaWorkspace:
    def __init__(self, studio: CreatorStudio, principal: AuthenticatedCreator) -> None:
        self.studio = studio
        self.principal = principal

    async def save(self, note: str, language: Language) -> dict[str, object]:
        return await self.studio.save_note(
            self.principal, SaveNote(note=note, language=language, version=0)
        )

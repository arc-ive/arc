"""The skill service as far as extraction needs it, in memory."""

import uuid
from types import SimpleNamespace

from arc.services.skill_sources import definitions_of, sources_of


class FakeSkillService:
    def __init__(self):
        self.skills = {}
        self.flags = []

    def _of(self, context):
        return [s for s in self.skills.values() if s.tenant_id == context.tenant_id]

    async def list_skills(self, context):
        return self._of(context)

    async def create_skill(self, context, *, name, purpose, definition, origin="person"):
        skill = SimpleNamespace(
            id=str(uuid.uuid4()),
            tenant_id=context.tenant_id,
            name=name,
            purpose=purpose,
            draft=SimpleNamespace(definition=definition, origin=origin),
            published=None,
        )
        self.skills[skill.id] = skill
        return skill

    async def save_draft(
        self, context, skill_id, definition, *, name=None, purpose=None, origin="person"
    ):
        skill = self.skills[skill_id]
        assert skill.tenant_id == context.tenant_id
        skill.draft = SimpleNamespace(definition=definition, origin=origin)
        return skill.draft

    async def flag_for_review(self, context, skill_id, *, reason, document_id):
        self.flags.append((skill_id, document_id, reason))

    async def skills_citing(self, context, document_id):
        return [
            skill
            for skill in self._of(context)
            if any(
                s.document_id == document_id for d in definitions_of(skill) for s in sources_of(d)
            )
        ]

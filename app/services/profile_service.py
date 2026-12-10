"""A person's own profile (owner, 2026-12-09): changing their name. Their password changes
through an emailed code (auth.password_reset); their email does not change.

Nothing keeps a copy of the name to forget: pages read it from the user's row. Audit logs keep
the name a person had when they acted (audit_logs), as they always have.
"""
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.entities import Users
from app.schemas.api import my_profile_out
from app.services.errors import NotFound


async def change_full_name(db: AsyncSession, *, user_id: UUID, full_name: str) -> my_profile_out:
    """full_name already checked (schemas.change_full_name_request)."""
    user = await db.get(Users, user_id, populate_existing=True, with_for_update=True)
    if user is None:
        raise NotFound("User not found")
    if user.full_name != full_name:
        user.full_name = full_name
    await db.commit()
    return my_profile_out(full_name=user.full_name, email=user.email)

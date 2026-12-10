"""A user's in-app notifications (the bell): the sync alerts of the clinics whose team they are
on now, notices about a clinic, e.g. that its DSO switched it off (clinic_notices), and notices
about a wallet they can see, e.g. that it was topped up (billing.funding_receipts)."""
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.entities import RegisteredClinics, SyncAlert, UserNotification
from app.schemas.api import notification_out, notification_page_out
from app.security.rbac import on_clinic_team, on_dso_team
from app.services.errors import NotFound


def _visible(user_id: UUID):
    """The user's notifications that they may see: those of the team they were sent to, while
    they are on it now. A sync alert, and a notice without dso_id, went to its clinic's team; a
    notice with dso_id went to that DSO's team.

    A notification is written for each team member when it happens. Someone who leaves the team
    keeps the row but stops seeing it (in the list, the unread count, and both ways of marking
    read), and sees it again, as they left it, if they rejoin. Every query here goes through this
    one condition, so none of them can show what another hides."""
    # correlate(None): their own tables, never the list's (which reads the same tables).
    team_clinics = select(RegisteredClinics.id).where(on_clinic_team(user_id)).correlate(None)
    team_alerts = select(SyncAlert.id).where(SyncAlert.clinic_id.in_(team_clinics)).correlate(None)
    notice = UserNotification.alert_id.is_(None)
    return and_(UserNotification.user_id == user_id, or_(
        UserNotification.alert_id.in_(team_alerts),
        and_(notice, UserNotification.dso_id.is_not(None), on_dso_team(user_id, UserNotification.dso_id)),
        and_(notice, UserNotification.dso_id.is_(None), UserNotification.clinic_id.in_(team_clinics))))


def _query(user_id: UUID):
    # An outer join: a notice about a DSO's own wallet has no clinic.
    return (select(UserNotification, SyncAlert, RegisteredClinics.clinic_name)
            .outerjoin(SyncAlert, SyncAlert.id == UserNotification.alert_id)
            .outerjoin(RegisteredClinics,
                       RegisteredClinics.id == func.coalesce(SyncAlert.clinic_id, UserNotification.clinic_id))
            .where(_visible(user_id)))


def _out(notification: UserNotification, alert: SyncAlert | None, clinic_name: str | None) -> notification_out:
    if alert is not None:
        return notification_out(id=notification.id, kind="sync_alert", clinic_id=alert.clinic_id,
                                clinic_name=clinic_name, problem=alert.code, message=alert.message,
                                created_at=notification.created_at, read_at=notification.read_at,
                                resolved_at=alert.resolved_at)
    return notification_out(id=notification.id, kind=notification.kind, clinic_id=notification.clinic_id,
                            clinic_name=clinic_name, dso_id=notification.dso_id, problem=notification.kind,
                            message=notification.message, created_at=notification.created_at,
                            read_at=notification.read_at)


async def list_notifications(db: AsyncSession, *, user_id: UUID, unread_only: bool, limit: int) -> notification_page_out:
    query = _query(user_id)
    if unread_only:
        query = query.where(UserNotification.read_at.is_(None))
    rows = (await db.execute(query.order_by(UserNotification.created_at.desc()).limit(limit))).all()
    unread = await db.scalar(select(func.count()).select_from(UserNotification).where(
        _visible(user_id), UserNotification.read_at.is_(None)))
    return notification_page_out(items=[_out(*row) for row in rows], unread=int(unread or 0))


async def mark_notification_read(db: AsyncSession, *, user_id: UUID, notification_id: UUID) -> notification_out:
    row = (await db.execute(_query(user_id).where(UserNotification.id == notification_id))).first()
    if row is None:
        raise NotFound("Notification not found")  # also for another user's notification
    notification = row[0]
    if notification.read_at is None:
        notification.read_at = datetime.now(timezone.utc)
        await db.commit()
    return _out(*row)


async def mark_all_read(db: AsyncSession, *, user_id: UUID) -> int:
    result = await db.execute(update(UserNotification)
                              .where(_visible(user_id), UserNotification.read_at.is_(None))
                              .values(read_at=datetime.now(timezone.utc)))
    await db.commit()
    return result.rowcount or 0


async def clear_notification(db: AsyncSession, *, user_id: UUID, notification_id: UUID) -> None:
    """Take one notice out of the person's bell (owner, 2026-12-09). Only theirs, and only one they
    may see now; a clinic's open problem stays on the clinic's page, and a new one comes back."""
    row = (await db.execute(_query(user_id).where(UserNotification.id == notification_id))).first()
    if row is None:
        raise NotFound("Notification not found")  # also for another user's notification
    await db.delete(row[0])
    await db.commit()


async def clear_all(db: AsyncSession, *, user_id: UUID) -> int:
    """Empty the person's bell: every notice they may see now. Ones from a team they have left stay
    hidden, as they are (_visible)."""
    result = await db.execute(delete(UserNotification).where(_visible(user_id))
                              .execution_options(synchronize_session=False))
    await db.commit()
    return result.rowcount or 0

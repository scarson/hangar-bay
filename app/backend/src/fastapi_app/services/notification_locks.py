# ABOUTME: One lock order for every statement that changes several notifications.
# ABOUTME: Without it, two such statements on the same rows can deadlock, and one of them fails.
from sqlalchemy import ColumnElement, Select, select

from ..models import Notification


def locked_notification_ids(
    *conditions: ColumnElement[bool], for_delete: bool = False
) -> Select[tuple[int]]:
    """Ids of the matching notifications, each locked before it is returned, lowest id first.

    Use it inside the statement that changes them: `Notification.id.in_(...)`. A plain UPDATE
    locks rows in whatever order the query plan reads them.
    """
    return (
        select(Notification.id)
        .where(*conditions)
        .order_by(Notification.id)
        # The lock an UPDATE of ordinary columns takes; a DELETE needs the stronger one.
        .with_for_update(key_share=not for_delete)
        # The enclosing statement is on the same table, which SQLAlchemy would otherwise
        # take for a reference to its row.
        .correlate(None)
    )

from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from kyfab.modules.platform.models import Notification
from kyfab.modules.platform.notifications import (
    NotificationPayload,
    append_notification,
)


def test_notification_payload_requires_a_title_and_keeps_extra_fields() -> None:
    payload = NotificationPayload.model_validate(
        {
            "title": "Quota warning",
            "summary": "You are close to the agent quota.",
            "project_id": "0193f60f-0600-73ba-8dba-25e5d557e71d",
            "resource_type": "quota_policy",
            "resource_id": "0193f60f-0600-7a57-a6d6-b93353d0694c",
            "safe_extra": {"count": 3},
        }
    )

    dumped = payload.model_dump(mode="json")
    assert dumped["title"] == "Quota warning"
    assert dumped["safe_extra"] == {"count": 3}

    with pytest.raises(ValidationError):
        NotificationPayload.model_validate({"summary": "missing title"})


def test_append_notification_uses_validated_payload_and_caller_session() -> None:
    session = Mock()
    notification = append_notification(
        session,
        enterprise_id="enterprise-id",
        user_id="user-id",
        notification_type="quota.warning",
        payload={
            "title": "Quota warning",
            "summary": "You are close to the agent quota.",
        },
    )

    assert isinstance(notification, Notification)
    assert notification.type == "quota.warning"
    assert notification.payload["title"] == "Quota warning"
    assert notification.read_at is None
    assert notification.created_at is not None
    session.add.assert_called_once_with(notification)


def test_append_notification_rejects_unknown_types() -> None:
    with pytest.raises(ValueError):
        append_notification(
            Mock(),
            enterprise_id="enterprise-id",
            user_id="user-id",
            notification_type="unpublished.notification",
            payload={"title": "Unknown"},
        )

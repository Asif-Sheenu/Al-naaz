from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q

from notifications.models import Notification


User = get_user_model()


def _create_notifications(
    *,
    recipients,
    notification_type,
    title,
    message,
    module,
    object_id=None,
):
    """
    Create one notification per active, unique recipient.
    """
    notifications = []
    seen_user_ids = set()

    for user in recipients:
        if not user.is_active or user.pk in seen_user_ids:
            continue

        seen_user_ids.add(user.pk)

        notifications.append(
            Notification(
                recipient=user,
                notification_type=notification_type,
                title=title,
                message=message,
                module=module,
                object_id=object_id,
            )
        )

    if notifications:
        Notification.objects.bulk_create(notifications)

    return notifications


def notify_admins_on_commit(*, notification_type, title, message, module, object_id, requester_id=None):
    """Resolve active recipients after commit, including an optional original requester."""
    def deliver():
        audience = Q(role="ADMIN") | Q(is_superuser=True)
        if requester_id is not None:
            audience |= Q(pk=requester_id)
        _create_notifications(
            recipients=User.objects.filter(audience, is_active=True),
            notification_type=notification_type, title=title, message=message,
            module=module, object_id=object_id,
        )

    transaction.on_commit(deliver, robust=True)


def notify_admins_and_managers(
    *,
    notification_type,
    title,
    message,
    module,
    object_id=None,
    branch=None,
):
    """
    Notify active admins and managers.

    Admins receive notifications across branches.
    For a branch or list of branch IDs, managers need an active
    assignment in that scope. An empty list matches no managers.
    """
    admins = User.objects.filter(
        role="ADMIN",
        is_active=True,
    )

    managers = User.objects.filter(
        role="MANAGER",
        is_active=True,
    )

    if branch is not None:
        managers = managers.filter(
            branches__in=branch if isinstance(branch, list) else [branch],
            branches__is_active=True,
        ).distinct()

    recipients = list(admins) + list(managers)

    return _create_notifications(
        recipients=recipients,
        notification_type=notification_type,
        title=title,
        message=message,
        module=module,
        object_id=object_id,
    )


def notify_clearance_approvers(
    *,
    approval_stage,
    title,
    message,
    object_id,
    branch,
):
    """
    Notify only the users responsible for the next
    clearance approval stage.

    MANAGER:
        Notify managers assigned to the item's branch.

    ADMIN:
        Notify active admins across branches.
    """
    approval_stage = approval_stage.upper()

    if approval_stage == "MANAGER":
        recipients = User.objects.filter(
            role="MANAGER",
            is_active=True,
            branches=branch,
            branches__is_active=True,
        )

    elif approval_stage == "ADMIN":
        recipients = User.objects.filter(
            role="ADMIN",
            is_active=True,
        )

    else:
        raise ValueError(
            f"Invalid clearance approval stage: {approval_stage}"
        )

    return _create_notifications(
        recipients=recipients,
        notification_type=Notification.NotificationType.APPROVAL,
        title=title,
        message=message,
        module="CLEARANCE",
        object_id=object_id,
    )


def notify_user(
    *,
    user,
    notification_type,
    title,
    message,
    module,
    object_id=None,
):
    """
    Notify one specific active user.
    """
    if user is None or not user.is_active:
        return None

    return Notification.objects.create(
        recipient=user,
        notification_type=notification_type,
        title=title,
        message=message,
        module=module,
        object_id=object_id,
    )
from django.db import transaction
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

from ..models import User


@transaction.atomic
def save_password_and_revoke_refresh_tokens(user):
    # Refresh rotation takes the same lock before revalidating the submitted token.
    User.objects.select_for_update().only("pk").get(pk=user.pk)
    user.save(update_fields=["password"])
    for token_id in OutstandingToken.objects.filter(user_id=user.pk).values_list("pk", flat=True):
        BlacklistedToken.objects.get_or_create(token_id=token_id)


@transaction.atomic
def create_managed_user(
    *,
    username,
    password,
    role,
    email="",
    phone=None,
):
    if role not in {
        User.Roles.MANAGER,
        User.Roles.STAFF,
    }:
        raise ValueError(
            "Only MANAGER or STAFF users can be created "
            "through user management."
        )

    if User.objects.filter(username=username).exists():
        raise ValueError(
            "A user with this username already exists."
        )

    user = User(
        username=username,
        email=email,
        phone=phone,
        role=role,
    )

    user.set_password(password)
    user.save()

    return user

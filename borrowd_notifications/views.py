from collections.abc import Iterable
from datetime import timedelta
from string import Formatter
from typing import Any, TypedDict

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.contenttypes.prefetch import GenericPrefetch
from django.core.paginator import Paginator
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from notifications.models import Notification

from borrowd.util import is_safe_back_url
from borrowd_badges.models import UserBadge
from borrowd_community_requests.models import CommunityRequest
from borrowd_groups.models import BorrowdGroup, Membership
from borrowd_items.models import Item
from borrowd_messaging.models import ChatThread
from borrowd_users.request import get_authenticated_user

from .models import (
    ChannelType,
    NotificationMetadata,
    NotificationPreference,
    NotificationType,
    default_preference_values,
)
from .preferences import (
    _all_types_for_scope,
    _build_preferences_context,
    _get_notification_category,
    _get_notification_icon,
    _optional_types_for_scope,
)


@login_required
def notification_preferences_view(request: HttpRequest) -> HttpResponse:
    """Renders the notification preferences page."""
    user = get_authenticated_user(request)
    context = _build_preferences_context(user)
    context["vapid_public_key"] = settings.VAPID_PUBLIC_KEY
    # Same condition PUSHNotificationStrategy checks before delivering: with
    # no VAPID keypair configured, push is never sent, so it isn't offered.
    context["push_available"] = bool(
        settings.VAPID_PRIVATE_KEY and settings.VAPID_PUBLIC_KEY
    )
    return render(request, "notifications/preferences.html", context)


@login_required
@require_POST
def bulk_toggle_preferences(request: HttpRequest) -> HttpResponse:
    """Toggles every applicable type in a category (by slug) for one
    channel at once — backs the switches on each row of the preferences page.
    """
    user = get_authenticated_user(request)
    scope = request.POST.get("scope", "")
    channel_value = request.POST.get("channel", "")
    enabled = request.POST.get("enabled") == "true"

    try:
        channel = ChannelType(channel_value)
    except ValueError:
        return HttpResponse(status=400)

    if channel == ChannelType.PUSH:
        types_to_update = _all_types_for_scope(scope)
    else:
        types_to_update = _optional_types_for_scope(scope, channel)
    if not types_to_update:
        return HttpResponse(status=400)

    field_name = str(channel.label)

    for ntype in types_to_update:
        NotificationPreference.objects.update_or_create(
            user=user,
            notification_type=ntype.value,
            defaults={field_name: enabled},
            create_defaults={**default_preference_values(ntype), field_name: enabled},
        )

    return HttpResponse(status=204)


# ── Inbox ──────────────────────────────────────────────────────────────────

_INBOX_PAGE_SIZE = 25
_RELATIVE_TIMESTAMP_MAX_AGE = timedelta(days=7)


class NotificationMessagePart(TypedDict):
    text: str
    is_emphasized: bool


def app_channel_qs(qs: QuerySet[Notification]) -> QuerySet[Notification]:
    """Filter to notifications currently visible in the in-app inbox.

    Also prefetches action_object (a GenericForeignKey, so a plain
    select_related/prefetch_related can't cover it): every notify.send()
    call sets it to one of the models listed below (see signals.py), and display helpers read it for every row on the
    page, so without this each row costs its own query.
    """
    return qs.filter(borrowd_metadata__visible_in_app=True).prefetch_related(
        # GenericPrefetch accepts one queryset for each supported content type:
        # https://docs.djangoproject.com/en/5.2/ref/contrib/contenttypes/#genericprefetch
        GenericPrefetch(
            "action_object",
            [
                Item.objects.prefetch_related("photos"),
                Membership.objects.select_related("group", "user__profile"),
                BorrowdGroup.objects.all(),
                CommunityRequest.objects.select_related("requester"),
                ChatThread.objects.all(),
                UserBadge.objects.all(),
            ],
        )
    )


def _notification_message_template_and_context(
    notification: Notification,
) -> tuple[str, dict[str, Any]]:
    """Looks up the message template registered for a notification's verb
    (NotificationType.message_template) and the interpolation context
    stored on the notification by the notify.send() call that created it.
    """
    try:
        template = NotificationType(notification.verb).message_template
    except ValueError:
        return str(notification.verb), {}

    context: dict[str, Any] = {}
    if isinstance(notification.data, dict):
        raw_context = notification.data.get("context", {})
        if isinstance(raw_context, dict):
            context = {str(key): value for key, value in raw_context.items()}
    return template, context


def _notification_message_parts(
    template: str, context: dict[str, Any], fallback_text: str
) -> list[NotificationMessagePart]:
    """Splits a message template into literal and interpolated parts so the
    notification card can render the interpolated values (e.g. an item
    name) in bold. Falls back to `fallback_text` as a single plain part if
    the template or context is malformed.
    """
    formatter = Formatter()
    parts: list[NotificationMessagePart] = []

    try:
        parsed_template = list(formatter.parse(template))
    except ValueError:
        return [{"text": fallback_text, "is_emphasized": False}]

    for literal_text, field_name, format_spec, _conversion in parsed_template:
        if literal_text:
            parts.append({"text": literal_text, "is_emphasized": False})

        if field_name is None:
            continue

        if field_name not in context:
            return [{"text": fallback_text, "is_emphasized": False}]

        try:
            text = formatter.format_field(context[field_name], format_spec or "")
        except (KeyError, ValueError, TypeError):
            return [{"text": fallback_text, "is_emphasized": False}]

        parts.append({"text": text, "is_emphasized": True})

    return parts or [{"text": fallback_text, "is_emphasized": False}]


def _notification_action_object(
    notification: Notification,
) -> (
    Item | Membership | BorrowdGroup | CommunityRequest | ChatThread | UserBadge | None
):
    action_object = notification.action_object
    if isinstance(
        action_object,
        (Item, Membership, BorrowdGroup, CommunityRequest, ChatThread, UserBadge),
    ):
        return action_object
    return None


def _notification_action_url(notification: Notification) -> str | None:
    """Resolves where clicking a notification should land, based on the
    action_object set by notify.send() calls across the app (see signals.py
    in this app, borrowd_groups, and borrowd_users/services.py): an Item
    goes to its detail page, a Membership or BorrowdGroup to the group's
    detail page, a CommunityRequest (COMMUNITY_REQUEST_POSTED) to the
    community requests list, and a UserBadge to the profile that shows it.
    """
    if notification.verb == NotificationType.ITEM_ADDED_NEEDS_GROUP.value:
        return reverse("borrowd_groups:group-create")
    if notification.verb == NotificationType.GROUP_CREATED_NEEDS_PHOTO.value:
        return reverse("profile")
    if notification.verb == NotificationType.GROUP_JOINED_NEEDS_ITEM.value:
        return reverse("item-create")

    action_object = _notification_action_object(notification)
    if isinstance(action_object, Item):
        # A soft-deleted item's detail page 404s (ItemDetailView uses the
        # default active-only manager). item_card.html already treats
        # `is_removed` items as non-clickable elsewhere in the app
        # (pointer-events-none); match that instead of linking to a dead page.
        if action_object.deleted_at is not None:
            return None
        return reverse("item-detail", kwargs={"pk": action_object.pk})
    if isinstance(action_object, Membership):
        group = action_object.group
        # Same soft-delete guard as above, one hop out via the membership.
        if group.deleted_at is not None:
            return None
        return reverse("borrowd_groups:group-detail", kwargs={"pk": group.pk})
    if isinstance(action_object, BorrowdGroup):
        if action_object.deleted_at is not None:
            return None
        if notification.verb == NotificationType.PHOTO_ADDED_NEEDS_INVITES.value:
            return reverse(
                "borrowd_groups:group-invite", kwargs={"pk": action_object.pk}
            )
        return reverse("borrowd_groups:group-detail", kwargs={"pk": action_object.pk})
    if isinstance(action_object, CommunityRequest):
        return reverse("community-request-list")
    if isinstance(action_object, ChatThread):
        # Archived conversations remain readable by their participants.
        return reverse("chat-thread-detail", kwargs={"pk": action_object.pk})
    if isinstance(action_object, UserBadge):
        return reverse("profile")
    return None


def _image_url(image: Any) -> str | None:
    if not image:
        return None
    try:
        return str(image.url)
    except (FileNotFoundError, ValueError):
        return None


def _item_avatar_url(item: Item) -> str | None:
    first_photo = item.photos.first()
    if first_photo is None:
        return None
    return _image_url(first_photo.thumbnail)


def _group_avatar_url(group: BorrowdGroup) -> str | None:
    return _image_url(group.banner or group.logo)


def _membership_avatar_url(
    notification: Notification, membership: Membership
) -> str | None:
    if notification.verb in {
        NotificationType.GROUP_MEMBER_JOINED.value,
        NotificationType.MEMBERSHIP_PENDING.value,
    }:
        return _image_url(membership.user.profile.image)
    return _group_avatar_url(membership.group)


def _notification_avatar_content(notification: Notification) -> str | None:
    """Resolves the image URL shown in a notification card."""
    action_object = _notification_action_object(notification)
    if isinstance(action_object, Item):
        return _item_avatar_url(action_object)
    if isinstance(action_object, Membership):
        return _membership_avatar_url(notification, action_object)
    if isinstance(action_object, BorrowdGroup):
        return _group_avatar_url(action_object)
    if isinstance(action_object, UserBadge):
        return static(f"badges/{action_object.badge}.png")
    return None


def _annotate_for_display(notifications: Iterable[Notification]) -> None:
    """Sets display-only fields (not persisted) read by the notification card partial."""
    relative_timestamp_cutoff = timezone.now() - _RELATIVE_TIMESTAMP_MAX_AGE
    for notification in notifications:
        message_template, message_context = _notification_message_template_and_context(
            notification
        )
        notification.message_template = message_template
        notification.message_context = message_context
        notification.message_parts = _notification_message_parts(
            message_template, message_context, str(notification.verb)
        )

        notification_type: NotificationType | None = None
        try:
            notification_type = NotificationType(notification.verb)
        except ValueError:
            pass

        notification_title, category = (None, None)
        if notification_type is not None:
            notification_title, category = _get_notification_category(notification_type)

        notification.title = (
            notification_title if notification_title else "Notification"
        )
        notification.category = category if category else "borrowd"

        notification.show_absolute_timestamp = (
            notification.timestamp <= relative_timestamp_cutoff
        )
        notification.action_url = _notification_action_url(notification)
        notification.avatar_content = _notification_avatar_content(notification)
        notification.category_icon = _get_notification_icon(notification_type, category)


@login_required
def notification_inbox_view(request: HttpRequest) -> HttpResponse:
    """Renders the paginated in-app notification inbox for the current user."""
    user = get_authenticated_user(request)

    # only show the notifications that where sent through the in-app channel
    # notifications is untyped (see mypy.ini): user.notifications is invisible to mypy.
    qs: QuerySet[Notification] = app_channel_qs(user.notifications.all())  # type: ignore[attr-defined]
    paginator = Paginator(qs, _INBOX_PAGE_SIZE)
    page_obj = paginator.get_page(request.GET.get("page", 1))

    _annotate_for_display(page_obj)

    # unread_notification_count comes from the unread_notification_count context
    # processor (borrowd_notifications/context_processors.py), which every
    # authenticated page already computes for the header bell — no need to
    # run the same count query again here.
    return render(
        request,
        "notifications/inbox.html",
        {"page_obj": page_obj},
    )


def _render_notification_indicator_oob(request: HttpRequest) -> str:
    """Renders the header bell's icon/badge as an out-of-band swap fragment
    (see `templates/notifications/_notification_indicator_oob.html`), for
    htmx action responses to append so the badge updates immediately
    instead of waiting for the next 30s poll. The count itself comes from
    the `unread_notification_count` context processor, so it's always
    freshly queried rather than manually decremented.
    """
    return render_to_string(
        "notifications/_notification_indicator_oob.html", request=request
    )


def _redirect_to_caller(request: HttpRequest) -> HttpResponse:
    """Sends the user back to wherever they submitted the form from (the
    inbox page or the header's notification popup), rather than always
    landing on the inbox.
    """
    fallback_url = reverse("notification-inbox")
    referer = request.META.get("HTTP_REFERER", "")
    if referer and is_safe_back_url(referer, request):
        return redirect(referer)
    return redirect(fallback_url)


@login_required
@require_POST
def mark_notification_read(request: HttpRequest, pk: int) -> HttpResponse:
    """Marks a notification as read. For htmx requests, returns the
    updated card partial plus an out-of-band header badge update, so both
    swap in place immediately; otherwise redirects back to wherever the
    form was submitted from.
    """
    notification = get_object_or_404(
        Notification,
        pk=pk,
        recipient=request.user,
        borrowd_metadata__visible_in_app=True,
    )
    notification.mark_as_read()
    if request.headers.get("HX-Request") == "true":
        _annotate_for_display([notification])
        card_html = render_to_string(
            "notifications/_notification_card.html",
            {"notification": notification},
            request=request,
        )
        return HttpResponse(card_html + _render_notification_indicator_oob(request))
    return _redirect_to_caller(request)


@login_required
@require_POST
def open_notification(request: HttpRequest, pk: int) -> HttpResponse:
    """Marks a notification read and sends the user to the page it's about
    (see _notification_action_url); falls back to the inbox if it has
    nothing to link to.

    POST rather than GET: marking read is a state change, and a bare GET
    link has no CSRF protection, so any cross-site request (an <img> tag,
    a prefetched link) could silently mark a guessed notification pk as
    read. A form matches the other per-notification actions in this card.
    """
    notification = get_object_or_404(
        Notification,
        pk=pk,
        recipient=request.user,
        borrowd_metadata__visible_in_app=True,
    )
    notification.mark_as_read()
    action_url = _notification_action_url(notification)
    return redirect(action_url or reverse("notification-inbox"))


@login_required
@require_POST
def mark_all_notifications_read(request: HttpRequest) -> HttpResponse:
    user = get_authenticated_user(request)
    # notifications is untyped (see mypy.ini): user.notifications is invisible to mypy.
    app_channel_qs(user.notifications.all()).update(unread=False)  # type: ignore[attr-defined]
    return _redirect_to_caller(request)


def delete_app_notification(notification: Notification) -> None:
    """Hides a notification from the in-app inbox by flipping its metadata's
    `visible_in_app` off, without touching its email/push delivery history.
    Also clears `unread` so it stops counting toward the header badge.
    """
    if NotificationMetadata.objects.filter(
        notification=notification,
        visible_in_app=True,
    ).update(visible_in_app=False):
        notification.unread = False
        notification.save(update_fields=["unread"])


@login_required
@require_POST
def remove_app_notification(request: HttpRequest, pk: int) -> HttpResponse:
    """Removes a single notification from the in-app inbox. For htmx
    requests, returns an out-of-band header badge update with no other
    content, so the card's outerHTML swap deletes it in place and the
    badge updates immediately; otherwise redirects back to the caller.
    """
    notification = get_object_or_404(
        Notification,
        pk=pk,
        recipient=request.user,
        borrowd_metadata__visible_in_app=True,
    )

    delete_app_notification(notification=notification)
    if request.headers.get("HX-Request") == "true":
        # No main content: the card's outerHTML target swaps to nothing
        # (removing it), while the OOB fragment updates the badge in the
        # same response.
        return HttpResponse(_render_notification_indicator_oob(request))
    return _redirect_to_caller(request)


@login_required
@require_POST
def remove_all_app_notifications(request: HttpRequest) -> HttpResponse:
    """Clears the current user's entire in-app inbox: marks every visible
    notification read and hides it from the in-app channel.
    """
    user = get_authenticated_user(request)
    # notifications is untyped (see mypy.ini): user.notifications is invisible to mypy.
    visible_notifications = app_channel_qs(user.notifications.all())  # type: ignore[attr-defined]
    visible_notifications.update(unread=False)
    NotificationMetadata.objects.filter(
        notification__recipient=user,
        visible_in_app=True,
    ).update(visible_in_app=False)
    return redirect("notification-inbox")


_POPUP_NOTIFICATION_LIMIT = 10


@login_required
@require_GET
def notification_popup_view(request: HttpRequest) -> HttpResponse:
    """Renders the header bell's dropdown popup with the user's most
    recent notifications (see _POPUP_NOTIFICATION_LIMIT).
    """
    user = get_authenticated_user(request)

    # notifications is untyped (see mypy.ini): user.notifications is invisible to mypy.
    qs: QuerySet[Notification] = app_channel_qs(
        user.notifications.all()  # type: ignore[attr-defined]
    )

    notifications = qs.order_by("-timestamp")[:_POPUP_NOTIFICATION_LIMIT]

    _annotate_for_display(notifications)

    # unread_notification_count comes from the unread_notification_count context
    # processor (borrowd_notifications/context_processors.py), which every
    # authenticated page already computes for the header bell — no need to
    # run the same count query again here.
    return render(
        request,
        "notifications/popup.html",
        {"notifications": notifications},
    )


@login_required
@require_GET
def notification_bell_count(request: HttpRequest) -> HttpResponse:
    """Renders the header bell's icon/badge fragment. Polled every 30s by
    `#notification-indicator` (notification_bell.html) to keep the unread
    count fresh without a full page reload.
    """
    return render(request, "notifications/_notification_count_indicator.html")

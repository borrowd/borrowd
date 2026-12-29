from typing import Any
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.messages.api import MessageFailure
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import UploadedFile
from django.core.paginator import Paginator
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.db.transaction import atomic
from django.forms import ModelForm
from django.forms.models import construct_instance
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.defaultfilters import filesizeformat
from django.urls import reverse, reverse_lazy
from django.utils.datastructures import MultiValueDict
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, DeleteView, DetailView, UpdateView
from django_filters.views import FilterView
from guardian.mixins import LoginRequiredMixin

from borrowd.util import (
    BROWSABLE_BACK_TARGETS,
    BorrowdTemplateFinderMixin,
    is_safe_redirect_url,
    resolve_back_url,
)
from borrowd.validators import ALLOWED_IMAGE_ACCEPT, MAX_PHOTO_SIZE_BYTES
from borrowd_badges.services import award_sharing_is_caring_if_needed
from borrowd_community_requests.exceptions import CannotActOnOwnRequestException
from borrowd_community_requests.models import CommunityRequest
from borrowd_groups.models import Membership, MembershipStatus
from borrowd_messaging.conversation_summaries import (
    build_conversation_summaries,
    threads_for_item,
)
from borrowd_messaging.exceptions import (
    ConversationGroupSelectionRequired,
    InvalidConversationGroup,
    PreRequestChatUnavailable,
)
from borrowd_messaging.mixins import MessagingEnabledMixin
from borrowd_messaging.models import ChatThread
from borrowd_messaging.services import MessagingService
from borrowd_notifications.services import NotificationService
from borrowd_permissions.mixins import (
    CachedObjectMixin,
    LoginOr403PermissionMixin,
    LoginOr404PermissionMixin,
)
from borrowd_permissions.models import ItemOLP
from borrowd_users.models import BorrowdUser, SearchTarget, SearchTerm
from borrowd_users.request import get_authenticated_user

from .card_helpers import (
    build_item_card_context,
    build_item_cards_for_items,
    with_card_relations,
)
from .exceptions import InvalidItemAction, ItemAlreadyRequested
from .filters import ItemFilter
from .forms import (
    ItemCreateWithPhotoForm,
    ItemForm,
    ItemPhotoForm,
)
from .models import (
    OPEN_TRANSACTION_STATUSES,
    Item,
    ItemAction,
    ItemPhoto,
    ItemStatus,
    ListingType,
)

_MOBILE_UA_KEYWORDS = ("mobile", "android", "iphone", "ipad", "ipod")

PAGE_SIZE_MOBILE_DEFAULT = 6
PAGE_SIZE_DESKTOP_DEFAULT = 12
PAGE_SIZE_MIN = 4
PAGE_SIZE_MAX = 48

_TRANSACTION_REQUEST_ACTIONS = frozenset(
    {
        ItemAction.REQUEST_ITEM,
        ItemAction.REQUEST_GIVEAWAY,
    }
)

_ITEM_CONVERSATION_PREVIEW_LIMIT = 10
_ITEM_CONVERSATION_HISTORY_PAGE_SIZE = 25


def _build_item_action_success_message(item_name: str, action: ItemAction) -> str:
    """
    Return a user-facing success message for a completed item action.
    """
    action_messages = {
        ItemAction.REQUEST_ITEM: _("%(item)s requested."),
        ItemAction.ACCEPT_REQUEST: _("%(item)s request accepted."),
        ItemAction.REJECT_REQUEST: _("%(item)s request declined."),
        ItemAction.MARK_COLLECTED: _("%(item)s marked as collected."),
        ItemAction.CONFIRM_COLLECTED: _("%(item)s collection confirmed."),
        ItemAction.MARK_RETURNED: _("%(item)s marked as returned."),
        ItemAction.CONFIRM_RETURNED: _("%(item)s return confirmed."),
        ItemAction.CANCEL_REQUEST: _("%(item)s request canceled."),
        ItemAction.NOTIFY_WHEN_AVAILABLE: _("%(item)s notification requested."),
        ItemAction.CANCEL_NOTIFICATION_REQUEST: _(
            "%(item)s notification request canceled."
        ),
        ItemAction.RESOLVE_TRANSACTION: _("%(item)s transaction closed out."),
        ItemAction.REQUEST_RETURN: _("%(item)s return requested."),
        ItemAction.FLAG_CANNOT_RETURN: _("%(item)s flagged as cannot be returned."),
        ItemAction.RAISE_DISPUTE: _("%(item)s dispute raised."),
        ItemAction.RESOLVE_DISPUTE_RETURNED: _(
            "%(item)s dispute resolved, item returned."
        ),
        ItemAction.RESOLVE_DISPUTE_NOT_RETURNED: _(
            "%(item)s dispute resolved, item removed."
        ),
        ItemAction.OFFER_GIVEAWAY: _("%(item)s offered as a giveaway."),
        ItemAction.ACCEPT_GIVEAWAY: _("%(item)s is now yours."),
        ItemAction.DECLINE_GIVEAWAY: _("%(item)s giveaway declined."),
        ItemAction.REQUEST_GIVEAWAY: _("%(item)s gift requested."),
        ItemAction.APPROVE_GIVEAWAY_REQUEST: _(
            "%(item)s giveaway approved - ownership transferred."
        ),
        ItemAction.DECLINE_GIVEAWAY_REQUEST: _("%(item)s gift request declined."),
    }
    return action_messages[action] % {"item": item_name}


def _add_message_safe(request: HttpRequest, level: int, message_text: str) -> None:
    """
    Add a Django message when message storage is available on the request.
    """
    try:
        messages.add_message(request, level, message_text)
    except MessageFailure:
        # Some unit tests call views directly with RequestFactory requests
        # that skip middleware and therefore have no message storage.
        return


@require_POST
def borrow_item(request: HttpRequest, pk: int) -> HttpResponse:
    """
    Progress the borrowing flow for an Item.

    This POST endpoint requires an `action` parameter, corresponding
    to the py:class:`ItemAction` enum. Core logic is delegated to
    :py:meth:`.models.Item.process_action` and
    :py:meth:`.models.Item.get_actions_for`.

    On success, redirects back to the referring page (or the item
    detail page as a fallback).

    Raises:
        InvalidItemAction: If the provided action is not valid for
        the Item in question, for this particular user, for this
        point in the workflow.

    See Also:
        :py:class:`~.models.ItemAction`: Enum of possible actions
        that can be performed on an Item.

    """
    req_action = request.POST.get("action")
    if req_action is None:
        return HttpResponse("No action specified.", status=400)

    user = get_authenticated_user(request)
    # Resolve against all items, including soft-deleted ones: an owner closing
    # their account soft-eletes their items, but the borrower may still need to
    # close out the stranded loan (RESOLVE_TRANSACTION). The guard below keeps
    # every other action off soft-deleted items.
    item = get_object_or_404(
        Item.all_objects,
        pk=pk,
    )

    # Not currently differentiating between viewing and borrowing
    # permissions; assumed that if a user can "see" an item (and
    # they're not the owner), then they can request to borrow it.
    if not user.has_perm(ItemOLP.VIEW, item):
        return HttpResponse("Not found", status=404)

    # reverse() resolves a URL name to its path, e.g. "item-detail"
    # with pk=42 becomes "/items/42/".
    # https://docs.djangoproject.com/en/5.2/ref/urlresolvers/#reverse
    fallback_url = reverse("item-detail", kwargs={"pk": pk})

    # HTTP_REFERER is the page the user was on when they submitted the form
    # e.g. "/items/?q=drill" or "/inventory/"
    # https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/Referer
    redirect_url = request.META.get("HTTP_REFERER", fallback_url)

    try:
        action = ItemAction(req_action.upper())
    except ValueError:
        _add_message_safe(
            request,
            messages.ERROR,
            _("Unknown action for '%(item)s'.") % {"item": item.name},
        )
        return redirect(redirect_url)

    # A soft-deleted item stays reachable only to close out a stranded loan.
    if item.deleted_at is not None and action != ItemAction.RESOLVE_TRANSACTION:
        return HttpResponse("Not found", status=404)

    try:
        if settings.MESSAGING_ENABLED and action in _TRANSACTION_REQUEST_ACTIONS:
            with atomic():
                # Match Item.process_action() in borrowd_items/models.py:
                # lock the account first, then the item.
                if not BorrowdUser.lock_account(user.pk).is_active:
                    raise PermissionDenied
                if item.get_requesting_user() is not None:
                    raise ItemAlreadyRequested
                selected_group = MessagingService.conversation_group_selection(
                    request.POST.get("conversation_group")
                )
                MessagingService.prepare_thread_for_request(
                    user,
                    item,
                    selected_group=selected_group,
                )
                item.process_action(user=user, action=action)
        else:
            item.process_action(user=user, action=action)
    except (
        ConversationGroupSelectionRequired,
        InvalidConversationGroup,
        PreRequestChatUnavailable,
    ) as exc:
        _add_message_safe(request, messages.ERROR, str(exc))
    except ItemAlreadyRequested:
        _add_message_safe(
            request,
            messages.WARNING,
            _("Sorry! Another user requested this item just before you."),
        )
    except (InvalidItemAction, PermissionDenied):
        _add_message_safe(
            request,
            messages.ERROR,
            _("Unable to perform that action on '%(item)s' right now.")
            % {"item": item.name},
        )
    else:
        _add_message_safe(
            request,
            messages.SUCCESS,
            _build_item_action_success_message(item.name, action),
        )

    return redirect(redirect_url)


class ItemCreateView(
    LoginRequiredMixin,
    BorrowdTemplateFinderMixin,
    CreateView[Item, ItemCreateWithPhotoForm],
):
    model = Item
    form_class = ItemCreateWithPhotoForm

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["user"] = get_authenticated_user(self.request)
        return kwargs

    def get_initial(self) -> dict[str, Any]:
        initial = super().get_initial()

        name = self.request.GET.get("name")
        if name:
            # Matches Item.name's widget maxlength (see ItemForm.Meta.widgets).
            initial["name"] = name[:40]

        category_id = self.request.GET.get("category")
        if category_id and category_id.isdigit():
            initial["categories"] = [int(category_id)]

        return initial

    def get_context_data(self, **kwargs: str) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        context["page_title"] = _("Add item")
        context["fulfills_request"] = self._get_fulfills_request_param()
        context["ListingType"] = ListingType
        context["back_url"] = resolve_back_url(
            self.request,
            fallback_url=reverse("profile-inventory"),
            allowed_url_names=BROWSABLE_BACK_TARGETS,
        )
        return context

    def _get_fulfills_request_param(self) -> str | None:
        # A hidden form field carries this across a validation-error
        # round-trip (POST), while a fresh page load reads it from the
        # "Add Item" link's query string (GET).
        return self.request.POST.get("fulfills_request") or self.request.GET.get(
            "fulfills_request"
        )

    def form_valid(self, form: ItemCreateWithPhotoForm) -> HttpResponse:
        user = get_authenticated_user(self.request)
        with atomic():
            # Hold the account lock until the item is saved, so account deletion waits.
            if not BorrowdUser.lock_account(user.pk).is_active:
                raise PermissionDenied
            form.instance.owner = user
            form.instance.created_by = user
            form.instance.updated_by = user
            response = super().form_valid(form)
            image = form.cleaned_data.get("image")
            if image:
                ItemPhoto.objects.create(
                    item=form.instance,
                    image=image,
                    created_by=user,
                    updated_by=user,
                )

            self._link_fulfilled_request(form.instance, user)
            NotificationService.send_join_group_nudge_if_needed(form.instance)

        award_sharing_is_caring_if_needed(user)

        return response

    def _link_fulfilled_request(self, item: Item, user: BorrowdUser) -> None:
        request_pk = self._get_fulfills_request_param()
        if not request_pk or not request_pk.isdigit():
            return

        community_request = (
            CommunityRequest.objects.visible_to(user).filter(pk=int(request_pk)).first()
        )
        if community_request is None:
            return

        try:
            response = community_request.add_response(item)
        except CannotActOnOwnRequestException:
            _add_message_safe(
                self.request, messages.ERROR, _("You can't fulfill your own request.")
            )
            return

        if response is not None:
            _add_message_safe(
                self.request,
                messages.SUCCESS,
                _("Your item has been linked to the community request."),
            )

    def get_success_url(self) -> str:
        if self.object is None:
            return reverse("item-list")
        return reverse("profile-inventory")


class ItemDeleteView(
    LoginOr404PermissionMixin,
    BorrowdTemplateFinderMixin,
    DeleteView[Item, ModelForm[Item]],
):
    model = Item
    permission_required = ItemOLP.DELETE
    success_url = reverse_lazy("profile-inventory")
    http_method_names = ["post"]

    def form_valid(self, form: ModelForm[Item]) -> HttpResponse:
        user = get_authenticated_user(self.request)

        with atomic():
            item = Item.lock_for_update(self.object.pk)
            if item.deleted_at is not None or not user.has_perm(ItemOLP.DELETE, item):
                raise Http404
            # A request may have arrived since the page was loaded.
            if (
                item.status != ItemStatus.AVAILABLE
                or item.get_current_transaction() is not None
            ):
                _add_message_safe(
                    self.request,
                    messages.ERROR,
                    _("Only available items can be deleted."),
                )
                return redirect("item-detail", pk=item.pk)
            item.soft_delete(user)

        _add_message_safe(self.request, messages.SUCCESS, _("Item deleted."))
        return redirect(self.get_success_url())


class ItemDetailView(
    LoginOr404PermissionMixin,
    CachedObjectMixin[Item],
    BorrowdTemplateFinderMixin,
    DetailView[Item],
):
    model = Item
    permission_required = ItemOLP.VIEW

    def get_queryset(self) -> QuerySet[Item]:
        queryset = super().get_queryset()
        if not settings.MESSAGING_ENABLED:
            return queryset

        user = get_authenticated_user(self.request)
        viewer_threads = ChatThread.objects.filter(
            item_id=OuterRef("pk"),
        ).filter(
            Q(lender_id=user.pk) | Q(borrower_id=user.pk),
        )
        return queryset.annotate(
            viewer_has_item_conversations=Exists(viewer_threads),
        )

    def get_context_data(self, **kwargs: str) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        user = get_authenticated_user(self.request)

        """
        build_item_card_context() returns the full template context for item
        cards, including ownership (is_yours), banner styling, action data, etc.
        The detail template relies on these keys, so any detail-specific
        context must be added *after* this call or included in the helper.
        Keep in mind, though that item cards (inventory, search results, etc.)
        also rely on this helper through `build_item_cards_for_items` and
        `build_item_cards_for_transactions`, so make sure to check those for
        compatability when updating the context helper.

        Leaving action_context/precomputed unset here lets build_item_card_context
        derive both from one shared state, instead of the detail page deriving
        action context itself and forcing the banner to re-derive it separately.
        """
        context = build_item_card_context(self.object, user, "item-details")

        # Back arrow target. depends on how the user got here.
        context["back_url"] = resolve_back_url(
            self.request,
            fallback_url=reverse("item-list"),
            allowed_url_names=BROWSABLE_BACK_TARGETS,
        )
        context.update(self._messaging_context(user))

        return context

    def _messaging_context(self, user: BorrowdUser) -> dict[str, object]:
        """Return the messaging content shown on this Item detail page."""
        item = self.object
        if not settings.MESSAGING_ENABLED:
            return {}

        messaging_context: dict[str, object] = {}
        viewer_has_item_conversations = bool(
            getattr(item, "viewer_has_item_conversations", False)
        )
        if item.owner_id == user.pk or viewer_has_item_conversations:
            conversation_summaries = build_conversation_summaries(
                threads_for_item(item, user)[:_ITEM_CONVERSATION_PREVIEW_LIMIT],
                user,
            )
            messaging_context.update(
                {
                    "show_item_conversations": True,
                    "item_conversation_summaries": conversation_summaries,
                }
            )

        if item.owner_id == user.pk:
            return messaging_context

        transaction_thread = (
            ChatThread.objects.filter(
                item=item,
                transaction__status__in=OPEN_TRANSACTION_STATUSES,
                borrower=user,
            )
            .only("pk")
            .first()
        )
        if transaction_thread is not None:
            messaging_context.update(
                {
                    "item_conversation_url": reverse(
                        "chat-thread-detail", args=[transaction_thread.pk]
                    ),
                    "item_conversation_label": _("View conversation"),
                }
            )
            return messaging_context

        if item.deleted_at is not None or item.status != ItemStatus.AVAILABLE:
            return messaging_context

        prerequest_thread = (
            ChatThread.objects.filter(
                item=item,
                borrower=user,
                transaction__isnull=True,
                archived_at__isnull=True,
            )
            .only("pk")
            .first()
        )
        eligible_groups = (
            ()
            if prerequest_thread is not None
            else tuple(MessagingService.eligible_conversation_groups(user, item))
        )
        request_group_choices = eligible_groups if len(eligible_groups) > 1 else ()
        messaging_context["request_conversation_group_choices"] = request_group_choices

        if not item.owner.profile.allow_pre_request_chat:
            return messaging_context

        if prerequest_thread is not None:
            messaging_context.update(
                {
                    "item_conversation_url": reverse(
                        "chat-thread-detail", args=[prerequest_thread.pk]
                    ),
                    "item_conversation_label": _("Message lender"),
                }
            )
            return messaging_context

        messaging_context.update(
            {
                "show_message_lender": True,
                "conversation_group_choices": request_group_choices,
            }
        )
        return messaging_context


class ItemConversationHistoryView(
    MessagingEnabledMixin,
    LoginOr404PermissionMixin,
    CachedObjectMixin[Item],
    DetailView[Item],
):
    """Show every Item conversation this participant may read."""

    model = Item
    permission_required = ItemOLP.VIEW
    template_name = "messaging/item_conversation_history.html"
    context_object_name = "item"

    def get_context_data(self, **kwargs: str) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        user = get_authenticated_user(self.request)
        paginator = Paginator(
            threads_for_item(self.object, user),
            _ITEM_CONVERSATION_HISTORY_PAGE_SIZE,
        )
        page_obj = paginator.get_page(self.request.GET.get("page"))
        context["page_obj"] = page_obj
        context["item_conversation_summaries"] = build_conversation_summaries(
            page_obj,
            user,
        )
        return context


# django-filter is untyped (see the django_filters note in mypy.ini), so
# subclassing FilterView trips strict mode's "subclass of Any" check.
class ItemListView(
    LoginRequiredMixin,
    BorrowdTemplateFinderMixin,
    FilterView,  # type: ignore[misc]
):
    model = Item
    template_name_suffix = "_list"  # Reusing template from ListView
    filterset_class = ItemFilter

    def get_paginate_by(self, queryset: object) -> int:
        ua = self.request.META.get("HTTP_USER_AGENT", "").lower()
        is_mobile = any(kw in ua for kw in _MOBILE_UA_KEYWORDS)
        default = PAGE_SIZE_MOBILE_DEFAULT if is_mobile else PAGE_SIZE_DESKTOP_DEFAULT
        raw = self.request.GET.get("page_size")
        if raw is None:
            return default
        try:
            return max(PAGE_SIZE_MIN, min(PAGE_SIZE_MAX, int(raw)))
        except ValueError:
            return default

    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        term = request.GET.get("search")
        if term is not None:
            SearchTerm.record_search(
                user=get_authenticated_user(request),
                target=SearchTarget.ITEMS,
                term=term,
            )
        # super() is FilterView.get, which is Any (see the django_filters note
        # in mypy.ini); annotating pins it to the real return type.
        response: HttpResponse = super().get(request, *args, **kwargs)
        return response

    def get_queryset(self) -> QuerySet[Item]:
        queryset: QuerySet[Item] = super().get_queryset()
        return with_card_relations(queryset)

    def get_context_data(self, **kwargs: str) -> dict[str, Any]:
        context: dict[str, Any] = super().get_context_data(**kwargs)
        user = get_authenticated_user(self.request)

        # Build card contexts for all items
        items = list(context["object_list"])
        item_cards = build_item_cards_for_items(items, user, "search")
        requestable_items = [
            card["item"]
            for card in item_cards
            if any(
                action in _TRANSACTION_REQUEST_ACTIONS
                for action in card["action_context"].actions
            )
        ]
        request_group_choices = (
            MessagingService.request_group_choices_for_items(user, requestable_items)
            if settings.MESSAGING_ENABLED
            else {}
        )
        for card in item_cards:
            card["request_conversation_group_choices"] = request_group_choices.get(
                card["pk"], ()
            )
        context["item_cards"] = item_cards
        context["user_has_items"] = Item.objects.filter(
            owner=user,
        ).exists()
        context["user_has_groups"] = Membership.objects.filter(
            user=user,
            status=MembershipStatus.ACTIVE,
        ).exists()

        search_term = self.request.GET.get("search", "").strip()
        context["search_term"] = search_term
        context["is_empty_search"] = bool(search_term) and not context["item_cards"]

        return context


class ItemUpdateView(
    LoginOr404PermissionMixin,
    BorrowdTemplateFinderMixin,
    UpdateView[Item, ItemForm],
):
    model = Item
    permission_required = ItemOLP.EDIT
    form_class = ItemForm

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["user"] = get_authenticated_user(self.request)
        return kwargs

    def get_context_data(self, **kwargs: str) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        context["page_title"] = _("Edit item")
        context["photo_accept"] = ALLOWED_IMAGE_ACCEPT
        fallback_url = (
            reverse("item-detail", args=[self.object.pk])
            if self.object is not None
            else reverse("profile-inventory")
        )
        context["back_url"] = resolve_back_url(
            self.request,
            fallback_url=fallback_url,
            allowed_url_names=BROWSABLE_BACK_TARGETS,
        )
        return context

    def form_valid(self, form: ItemForm) -> HttpResponse:
        user = get_authenticated_user(self.request)
        # Prepare save_m2m() without saving the old item instance.
        # https://docs.djangoproject.com/en/5.2/topics/forms/modelforms/#the-save-method
        form.save(commit=False)
        with atomic():
            item = Item.lock_for_update(form.instance.pk)
            if item.deleted_at is not None or not user.has_perm(ItemOLP.EDIT, item):
                raise Http404
            # Keep any status or owner changes made since the form was opened.
            # https://docs.djangoproject.com/en/5.2/ref/models/instances/#ref-models-update-fields
            construct_instance(form, item)
            item.updated_by = user
            form_fields = [
                field.name
                for field in item._meta.fields
                if field.name in form.cleaned_data
            ]
            item.save(update_fields=[*form_fields, "updated_by", "updated_at"])
            form.instance = item
            form.save_m2m()
            self.object = item
        self._process_uploaded_photos()
        _add_message_safe(self.request, messages.SUCCESS, _("Changes saved."))
        return redirect(self.get_success_url())

    def _process_uploaded_photos(self) -> None:
        """Save any new photos uploaded alongside the edit form."""
        uploaded_files = self.request.FILES.getlist("new_photos")
        if not uploaded_files:
            return

        item: Item = self.object
        user = get_authenticated_user(self.request)
        remaining_slots = 5 - item.photos.count()

        skipped = 0

        for upload in uploaded_files[:remaining_slots]:
            photo_files: MultiValueDict[str, UploadedFile] = MultiValueDict(
                {"image": [upload]}
            )
            photo_form = ItemPhotoForm(files=photo_files)
            if not photo_form.is_valid():
                skipped += 1
                continue
            photo = photo_form.save(commit=False)
            photo.item = item
            photo.created_by = user
            photo.updated_by = user
            photo.save()

        if skipped:
            _add_message_safe(
                self.request,
                messages.WARNING,
                ngettext(
                    "%(count)d photo was skipped -- invalid format or over %(size)s.",
                    "%(count)d photos were skipped -- invalid format or over %(size)s.",
                    skipped,
                )
                % {"count": skipped, "size": filesizeformat(MAX_PHOTO_SIZE_BYTES)},
            )
        over_limit = len(uploaded_files) - remaining_slots
        if over_limit > 0:
            _add_message_safe(
                self.request,
                messages.WARNING,
                ngettext(
                    "%(count)d photo was skipped -- photo limit (5) reached.",
                    "%(count)d photos were skipped -- photo limit (5) reached.",
                    over_limit,
                )
                % {"count": over_limit},
            )

    def get_success_url(self) -> str:
        if self.object is None:
            return reverse("item-list")
        # Land on the edited item's detail page so the user sees their
        # changes applied; `?next=` points its back button at inventory.
        detail_url = reverse("item-detail", args=[self.object.pk])
        next_query = urlencode({"next": reverse("profile-inventory")})
        return f"{detail_url}?{next_query}"


class ItemPhotoCreateView(
    LoginOr403PermissionMixin,
    BorrowdTemplateFinderMixin,
    CreateView[ItemPhoto, ItemPhotoForm],
):
    model = ItemPhoto
    permission_required = ItemOLP.EDIT
    form_class = ItemPhotoForm

    def get_permission_object(self) -> Item:
        return get_object_or_404(Item, pk=self.kwargs["item_pk"])

    def get_context_data(self, **kwargs: str) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        item_pk = self.kwargs["item_pk"]
        context["item_pk"] = item_pk
        context["next"] = self.request.GET.get("next")
        return context

    def form_valid(self, form: ItemPhotoForm) -> HttpResponse:
        context = self.get_context_data()
        user = get_authenticated_user(self.request)
        form.instance.item_id = context["item_pk"]
        form.instance.created_by = user
        form.instance.updated_by = user
        return super().form_valid(form)

    def get_success_url(self) -> str:
        instance: ItemPhoto | None = self.object
        if instance is None:
            return reverse("item-list")

        # Check if a 'next' parameter was provided
        next_url: str | None = self.request.GET.get("next")
        if next_url and is_safe_redirect_url(next_url, self.request):
            return next_url

        # Default to item edit page
        return reverse("item-edit", args=[instance.item_id])


class ItemPhotoDeleteView(
    LoginOr403PermissionMixin,
    BorrowdTemplateFinderMixin,
    DeleteView[ItemPhoto, ModelForm[ItemPhoto]],
):
    model = ItemPhoto
    permission_required = ItemOLP.EDIT
    http_method_names = ["post"]

    def get_permission_object(self) -> Item:
        return self.get_object().item

    def form_valid(self, form: ModelForm[ItemPhoto]) -> HttpResponse:
        _add_message_safe(self.request, messages.SUCCESS, _("Photo deleted."))
        return super().form_valid(form)

    def get_success_url(self) -> str:
        instance: ItemPhoto = self.object
        if instance is None:
            return reverse("item-list")
        return reverse("item-edit", args=[instance.item_id])
